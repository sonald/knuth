"""FastAPI app exposing a Knuth ``AgentRuntime`` over AG-UI SSE."""

from __future__ import annotations

import base64
import binascii
import json
import re
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, Literal
from uuid import uuid4

import anyio
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.responses import Response
from fastapi.responses import StreamingResponse
from knuth.core.commands import DEFAULT_BUILTIN_COMMAND_SPECS, build_command_catalog
from knuth.core.invocations import ToolInvocationStatus
from knuth.core.messages import IMAGE_EXT_BY_MEDIA_TYPE, UserImageInput
from knuth.core.types import RunStatus
from knuth_runtime import AgentRuntime, LedgerError
from knuth_runtime.session import RunSession

from knuth_agui.agent_stream import stream_agui_event_feed
from knuth_agui.client_tools import AGUIClientToolProvider
from knuth_agui.debug_routes import register_debug_routes
from knuth_agui.events import (
    AGUIEvent,
    content_type,
    messages_snapshot,
)
from knuth_agui.live import DuplicateActivePromptError, LiveRunManager

_CANONICAL_RUN_ID = re.compile(r"^run_[A-Za-z0-9_-]{1,80}$")
# RUNNING is deliberately excluded: a live RUNNING run is attached through the
# LiveRunManager, not re-entered via resume. A RUNNING run with no live session
# in this process is not auto-recovered.
_RESUMABLE_STATUSES = {
    RunStatus.WAITING_APPROVAL,
    RunStatus.WAITING_TOOL_RESULT,
    RunStatus.PAUSED,
}

# Multimodal input guardrails (application layer — runtime does not know about
# HTTP boundaries). A single image upload is bounded so a malicious or runaway
# client cannot pin memory; the per-message count keeps one request sane.
_MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB per image
_MAX_IMAGES_PER_MESSAGE = 10
# Starlette rejects bodies above this before JSON parsing. Comfortably above
# ``_MAX_IMAGES_PER_MESSAGE * _MAX_IMAGE_BYTES`` after base64 inflation
# (~1.33x) so a valid maxed-out request never trips the gate.
_MAX_REQUEST_BYTES = 150 * 1024 * 1024


def _event_payload(event: AGUIEvent) -> dict[str, Any]:
    return event.model_dump(mode="json", by_alias=True, exclude_none=True)


def _field(body: dict[str, Any], camel: str, snake: str) -> Any:
    return body.get(camel, body.get(snake))


def _forwarded_props(body: dict[str, Any]) -> dict[str, Any]:
    value = _field(body, "forwardedProps", "forwarded_props") or {}
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="forwardedProps must be an object")
    return value


def _optional_after_seq(props: dict[str, Any]) -> int | None:
    value = props.get("afterSeq", props.get("after_seq"))
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HTTPException(
            status_code=400, detail="forwardedProps.afterSeq must be non-negative"
        )
    return value


def _canonical_thread_id(body: dict[str, Any]) -> str:
    raw_thread_id = _field(body, "threadId", "thread_id")
    raw_run_id = _field(body, "runId", "run_id")
    if raw_thread_id and raw_run_id and raw_thread_id != raw_run_id:
        raise HTTPException(
            status_code=400,
            detail="threadId and runId must match; knuth-agui uses threadId == run_id",
        )
    raw = raw_thread_id or raw_run_id
    if raw in (None, ""):
        return f"run_{uuid4().hex}"
    if not isinstance(raw, str) or not _CANONICAL_RUN_ID.fullmatch(raw):
        raise HTTPException(
            status_code=400,
            detail="threadId must match run_[A-Za-z0-9_-]{1,80}",
        )
    return raw


def _text_content(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    pieces: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        text = item.get("text") or item.get("content")
        if isinstance(text, str):
            pieces.append(text)
    return "".join(pieces) or None


def _latest_user_prompt(messages: list[Any]) -> str | None:
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = _text_content(message.get("content"))
        if content is not None and content.strip():
            return content
    return None


def _extract_user_images(messages: list[Any]) -> list[UserImageInput]:
    """Pull image parts off the latest user message's multimodal content.

    Only the AG-UI ``data`` source is accepted — the server never fetches an
    arbitrary ``url`` source on the client's behalf (no outbound dependency,
    no SSRF surface). ``url``-source image parts are ignored, not an error:
    a client that wants URL images fetches and inlines them as ``data`` itself.
    Decoded bytes are size-checked here so a too-large image is rejected before
    it reaches the runtime or the artifact store.
    """
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            return []
        images: list[UserImageInput] = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image":
                continue
            source = part.get("source")
            if not isinstance(source, dict) or source.get("type") != "data":
                continue
            value = source.get("value")
            media_type = source.get("mimeType")
            if not isinstance(value, str) or media_type not in IMAGE_EXT_BY_MEDIA_TYPE:
                raise HTTPException(
                    status_code=400,
                    detail=f"unsupported image part: mimeType={media_type!r}",
                )
            try:
                data = base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(
                    status_code=400, detail="image part has invalid base64 data"
                ) from exc
            if len(data) > _MAX_IMAGE_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"image exceeds {_MAX_IMAGE_BYTES} bytes "
                        f"(got {len(data)})"
                    ),
                )
            images.append(UserImageInput(data=data, media_type=media_type))
            if len(images) >= _MAX_IMAGES_PER_MESSAGE:
                break
        return images
    return []


async def _existing_status(
    runtime: AgentRuntime, run_id: str
) -> RunStatus | None:
    try:
        return await runtime.status(run_id)
    except KeyError:
        return None


def _thread_payload(run: Any, children: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "threadId": run.id,
        "runId": run.id,
        "status": run.status.value,
        "query": run.query,
        "createdAt": run.created_at,
        "updatedAt": run.updated_at,
        "steps": run.steps,
        "lastSeq": run.last_seq,
        "parentRunId": run.parent_run_id,
        "parentToolCallId": run.parent_tool_call_id,
        "childKey": run.child_key,
        "children": children,
    }


async def _thread_tree(
    runtime: AgentRuntime,
    run: Any,
    *,
    seen: frozenset[str] = frozenset(),
    depth: int = 0,
) -> dict[str, Any]:
    if run.id in seen or depth >= 16:
        return _thread_payload(run, [])
    next_seen = seen | {run.id}
    children = await runtime.child_runs(run.id)
    return _thread_payload(
        run,
        [
            await _thread_tree(
                runtime,
                child,
                seen=next_seen,
                depth=depth + 1,
            )
            for child in children
        ],
    )


async def _session_factory(
    runtime: AgentRuntime,
    *,
    thread_id: str,
    prompt: str | None,
    images: list[UserImageInput] | None = None,
) -> Callable[[Any], RunSession]:
    status = await _existing_status(runtime, thread_id)
    if status is None:
        if prompt is None:
            raise HTTPException(status_code=400, detail="no user message in request")

        def start(listener: Any) -> RunSession:
            return runtime.start(
                prompt,
                run_id=thread_id,
                listeners=[listener],
                images=images or (),
            )

        return start

    if status in {RunStatus.SUCCEEDED, RunStatus.INTERRUPTED}:
        if prompt is None:
            raise HTTPException(
                status_code=400,
                detail="a finished thread needs a new user message to continue",
            )

        def continue_run(listener: Any) -> RunSession:
            return runtime.continue_run(
                thread_id,
                prompt,
                listeners=[listener],
                images=images or (),
            )

        return continue_run

    if status in _RESUMABLE_STATUSES:
        # Resume only once the blocking control point is resolved. Otherwise the
        # ledger would reject the resume and the failure would surface only as a
        # truncated stream; return a clear 409 pointing at the right endpoint so
        # re-opening a waiting thread still shows actionable guidance.
        await _require_resumable(runtime, thread_id, status)

        def resume(listener: Any) -> RunSession:
            return runtime.resume(
                thread_id,
                listeners=[listener],
            )

        return resume

    raise HTTPException(
        status_code=409,
        detail=f"run {thread_id} is {status.value} and cannot be attached or resumed",
    )


async def _require_resumable(
    runtime: AgentRuntime, thread_id: str, status: RunStatus
) -> None:
    if status == RunStatus.WAITING_APPROVAL:
        pending = await runtime.pending_approvals(thread_id)
        if pending:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"run {thread_id} is waiting for approval; resolve it via"
                    " /approve (see /threads/{thread_id}/approvals) before"
                    " resuming"
                ),
            )
        return
    if status == RunStatus.WAITING_TOOL_RESULT:
        state = await runtime.run_state(thread_id)
        waiting = (
            state.open_batch.by_status(ToolInvocationStatus.WAITING_TOOL_RESULT)
            if state.open_batch is not None
            else ()
        )
        if waiting:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"run {thread_id} is waiting for an external tool result;"
                    " submit it via /tool_result before resuming"
                ),
            )


def _run_id_from_control_body(body: dict[str, Any]) -> str:
    run_id = _field(body, "runId", "run_id")
    if not isinstance(run_id, str) or not _CANONICAL_RUN_ID.fullmatch(run_id):
        raise HTTPException(
            status_code=400,
            detail="runId must match run_[A-Za-z0-9_-]{1,80}",
        )
    return run_id


def _tool_call_id_from_body(body: dict[str, Any]) -> str:
    tool_call_id = _field(body, "toolCallId", "tool_call_id")
    if not isinstance(tool_call_id, str) or not tool_call_id.strip():
        raise HTTPException(status_code=400, detail="toolCallId is required")
    return tool_call_id


def _tool_result_outcome(body: dict[str, Any]) -> Literal["succeeded", "failed"]:
    outcome = body.get("outcome")
    if outcome in {"succeeded", "failed"}:
        return outcome
    return "failed" if body.get("error") is not None else "succeeded"


def _tool_result_observation(body: dict[str, Any]) -> str:
    if body.get("error") is not None:
        value = body.get("error")
    elif "result" in body:
        value = body.get("result")
    elif "content" in body:
        value = body.get("content")
    else:
        value = body.get("observation", "")

    if isinstance(value, str):
        return value
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _is_authorized(request: Request, auth_token: str) -> bool:
    authorization = request.headers.get("authorization", "")
    token = request.headers.get("x-knuth-auth-token", "")
    if authorization.startswith("Bearer "):
        token = authorization.removeprefix("Bearer ")
    return secrets.compare_digest(token, auth_token)


def _approval_actor(
    request: Request,
    native_approval_token: str | None,
) -> str:
    token = request.headers.get("x-knuth-native-approval-token", "")
    if not token:
        return "web:user"
    if native_approval_token is None or not secrets.compare_digest(
        token, native_approval_token
    ):
        raise HTTPException(status_code=403, detail="invalid native approval token")
    return "native:user"


def create_app(
    runtime: AgentRuntime,
    *,
    auth_token: str | None = None,
    native_approval_token: str | None = None,
    client_tool_provider: AGUIClientToolProvider | None = None,
    delegate_supervisor: Any | None = None,
    workflow_supervisor: Any | None = None,
    interrupt_deadline_s: float = 30.0,
) -> FastAPI:
    manager = LiveRunManager(runtime, deadline_s=interrupt_deadline_s)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # A host task group owns live sessions for the app's lifetime, so an SSE
        # disconnect only unsubscribes — the run keeps going here.
        async with runtime.host_lifespan():
            async with anyio.create_task_group() as tg:
                manager.bind(tg)
                if workflow_supervisor is not None:
                    bind_workflows = getattr(workflow_supervisor, "bind", None)
                    if bind_workflows is not None:
                        bind_workflows(tg)
                try:
                    yield
                finally:
                    await manager.shutdown()
                    tg.cancel_scope.cancel()

    app = FastAPI(title="knuth-agui", version="0.2.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "knuth://app",
        ],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    auth_token = auth_token or None
    native_approval_token = native_approval_token or None

    @app.middleware("http")
    async def require_auth(request: Request, call_next):
        if (
            auth_token is not None
            and request.method != "OPTIONS"
            and request.url.path != "/healthz"
            and not _is_authorized(request, auth_token)
        ):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        return await call_next(request)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/commands")
    async def commands() -> dict[str, list[dict[str, Any]]]:
        skills_fn = getattr(runtime, "skills", None)
        skills = await skills_fn() if skills_fn is not None else []
        catalog = build_command_catalog(DEFAULT_BUILTIN_COMMAND_SPECS, skills)
        return {
            "commands": [
                {
                    "name": command.name,
                    "source": command.source,
                    "description": command.description,
                    "canonical": command.canonical or command.name,
                }
                for command in catalog.commands
            ]
        }

    @app.post("/agent")
    async def agent(request: Request) -> StreamingResponse:
        # Bound the request before JSON-parsing an arbitrarily large body. A
        # too-large request is rejected with 413 rather than reading it all
        # into memory; the limit comfortably admits a maxed-out multimodal
        # request (10 images × 10 MiB × ~1.33 base64 inflation).
        content_length = request.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > _MAX_REQUEST_BYTES:
            raise HTTPException(
                status_code=413, detail="request body too large"
            )
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="request body must be an object")
        thread_id = _canonical_thread_id(body)
        messages = body.get("messages") or []
        if not isinstance(messages, list):
            raise HTTPException(status_code=400, detail="messages must be a list")
        prompt = _latest_user_prompt(messages)
        images = _extract_user_images(messages)  # may raise 400/413
        tools = body.get("tools") or []
        forwarded_props = _forwarded_props(body)
        stream_mode = forwarded_props.get("knuthMode", "invoke")
        if stream_mode not in {"invoke", "attach"}:
            raise HTTPException(
                status_code=400,
                detail="forwardedProps.knuthMode must be invoke or attach",
            )
        requested_after_seq = _optional_after_seq(forwarded_props)

        if stream_mode == "attach":
            if prompt is not None or images:
                raise HTTPException(
                    status_code=400,
                    detail="attach mode does not accept a user message",
                )
            status = await _existing_status(runtime, thread_id)
            if status is None:
                raise HTTPException(status_code=404, detail="thread not found")
            attached = manager.attach_if_live(thread_id)
            if status == RunStatus.RUNNING and attached is None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"run {thread_id} is running but has no live session in"
                        " this process"
                    ),
                )
            live = subscriber = None
            if attached is not None:
                live, subscriber = attached
            return StreamingResponse(
                stream_agui_event_feed(
                    runtime,
                    thread_id,
                    live=live,
                    subscriber=subscriber,
                    observe_only=True,
                    after_seq=requested_after_seq or 0,
                ),
                media_type=content_type(),
            )

        if requested_after_seq is None:
            try:
                state = await runtime.run_state(thread_id)
            except KeyError:
                after_seq = 0
            else:
                after_seq = state.run.last_seq
        else:
            after_seq = requested_after_seq

        async def build_factory() -> Callable[[Any], RunSession]:
            # This callback only runs while LiveRunManager holds its creation
            # lock and has established that no invocation is live. A passive
            # attach therefore cannot mutate the active turn's catalog.
            if client_tool_provider is None:
                if tools:
                    raise HTTPException(
                        status_code=500,
                        detail="AG-UI client tool provider is not configured",
                    )
            else:
                try:
                    client_tool_provider.replace_agui_tools(thread_id, tools)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            return await _session_factory(
                runtime, thread_id=thread_id, prompt=prompt, images=images
            )

        try:
            live, subscriber = await manager.start_or_attach(
                thread_id, prompt=prompt, build_factory=build_factory
            )
        except DuplicateActivePromptError as exc:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"run {thread_id} already has an active invocation; attach"
                    " without a prompt or stop it first"
                ),
            ) from exc

        return StreamingResponse(
            stream_agui_event_feed(
                runtime,
                thread_id,
                live=live,
                subscriber=subscriber,
                observe_only=False,
                after_seq=after_seq,
            ),
            media_type=content_type(),
        )

    @app.get("/threads")
    async def threads(limit: int = 20) -> dict[str, list[dict[str, Any]]]:
        runs = await runtime.root_runs(limit=limit)
        return {
            "threads": [
                await _thread_tree(runtime, run)
                for run in runs
            ]
        }

    @app.get("/threads/{thread_id}/history")
    async def history(thread_id: str) -> dict[str, Any]:
        _canonical_thread_id({"threadId": thread_id})
        try:
            state = await runtime.run_state(thread_id)
            messages = await runtime.messages(
                thread_id, through_seq=state.run.last_seq
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="thread not found") from exc
        payload = _event_payload(messages_snapshot(messages, thread_id))
        payload["lastSeq"] = state.run.last_seq
        return payload

    @app.get("/threads/{thread_id}/messages")
    async def messages(thread_id: str) -> dict[str, Any]:
        return await history(thread_id)

    @app.get("/threads/{thread_id}/approvals")
    async def approvals(thread_id: str) -> dict[str, Any]:
        _canonical_thread_id({"threadId": thread_id})
        try:
            await runtime.status(thread_id)
            pending = await runtime.pending_approvals(thread_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="thread not found") from exc
        return {
            "threadId": thread_id,
            "approvals": [
                {
                    "approvalId": approval.id,
                    "runId": approval.run_id,
                    "toolCallId": approval.tool_call_id,
                    "status": approval.status.value,
                    "title": approval.title,
                    "reason": approval.reason,
                    "risk": approval.risk,
                    "preview": approval.approval_preview,
                    "createdAt": approval.created_at,
                }
                for approval in pending
            ],
        }

    @app.get("/threads/{thread_id}/tool-requests")
    async def tool_requests(thread_id: str) -> dict[str, Any]:
        _canonical_thread_id({"threadId": thread_id})
        try:
            state = await runtime.run_state(thread_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="thread not found") from exc
        waiting = (
            state.open_batch.by_status(ToolInvocationStatus.WAITING_TOOL_RESULT)
            if state.open_batch is not None
            else ()
        )
        return {
            "threadId": thread_id,
            "requests": [
                {
                    "runId": invocation.run_id,
                    "toolCallId": invocation.tool_call_id,
                    "toolName": invocation.tool_name,
                    "args": invocation.args,
                }
                for invocation in waiting
            ],
        }

    @app.post("/pause")
    async def pause(request: Request) -> dict[str, str]:
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="request body must be an object")
        run_id = _run_id_from_control_body(body)
        if manager.request_pause(run_id):
            return {"runId": run_id, "status": "pause_requested"}
        if delegate_supervisor is not None:
            pause_delegate = getattr(delegate_supervisor, "request_pause", None)
            if pause_delegate is not None and pause_delegate(run_id, manager):
                return {"runId": run_id, "status": "delegate_pause_requested"}
        if workflow_supervisor is not None:
            pause_workflow = getattr(workflow_supervisor, "request_pause", None)
            if pause_workflow is not None and await pause_workflow(run_id, manager):
                return {"runId": run_id, "status": "workflow_pause_requested"}
        status = await _existing_status(runtime, run_id)
        if status is None:
            raise HTTPException(status_code=404, detail="run not found")
        if status == RunStatus.PAUSED:
            return {"runId": run_id, "status": status.value}
        raise HTTPException(
            status_code=409,
            detail=f"run {run_id} has no live invocation to pause",
        )

    @app.post("/stop")
    async def stop(request: Request) -> dict[str, Any]:
        """UI stop: route a graceful interrupt to the live session.

        Unlike ``/pause`` (a runtime resumable-pause control), this is the UI
        stop semantics — it interrupts active work. With no live session it is
        an idempotent no-op that reports the current durable status.
        """
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="request body must be an object")
        run_id = _run_id_from_control_body(body)
        interrupted = await manager.interrupt(run_id)
        if not interrupted and delegate_supervisor is not None:
            interrupt_delegate = getattr(delegate_supervisor, "interrupt", None)
            if interrupt_delegate is not None:
                interrupted = await interrupt_delegate(run_id, manager)
        if not interrupted and workflow_supervisor is not None:
            interrupt_workflow = getattr(workflow_supervisor, "interrupt", None)
            if interrupt_workflow is not None:
                interrupted = await interrupt_workflow(run_id, manager)
        if interrupted:
            return {"runId": run_id, "interrupted": True}
        status = await _existing_status(runtime, run_id)
        if status is None:
            raise HTTPException(status_code=404, detail="run not found")
        return {"runId": run_id, "interrupted": False, "status": status.value}

    @app.post("/tool_result")
    async def tool_result(request: Request) -> dict[str, Any]:
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="request body must be an object")
        run_id = _run_id_from_control_body(body)
        tool_call_id = _tool_call_id_from_body(body)
        outcome = _tool_result_outcome(body)
        observation = _tool_result_observation(body)
        try:
            invocation = await runtime.submit_tool_result(
                run_id,
                tool_call_id,
                outcome,
                observation,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LedgerError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return invocation.model_dump(mode="json", by_alias=True)

    @app.post("/delegate")
    async def delegate(request: Request) -> dict[str, Any]:
        if delegate_supervisor is None:
            raise HTTPException(
                status_code=404,
                detail="foreground delegate supervisor is not configured",
            )
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="request body must be an object")
        run_id = _run_id_from_control_body(body)
        tool_call_id = _tool_call_id_from_body(body)
        try:
            return await delegate_supervisor.resolve(
                run_id,
                tool_call_id,
                manager,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LedgerError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/workflow")
    async def workflow(request: Request) -> dict[str, Any]:
        if workflow_supervisor is None:
            raise HTTPException(
                status_code=404,
                detail="workflow supervisor is not configured",
            )
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(
                status_code=400,
                detail="request body must be an object",
            )
        run_id = _run_id_from_control_body(body)
        tool_call_id = _tool_call_id_from_body(body)
        try:
            return await workflow_supervisor.resolve(
                run_id,
                tool_call_id,
                manager,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LedgerError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/approve")
    async def approve(request: Request) -> dict[str, Any]:
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="request body must be an object")
        approval_id = _field(body, "approvalId", "approval_id")
        decision = body.get("decision")
        if not isinstance(approval_id, str) or decision not in {"approved", "denied"}:
            raise HTTPException(
                status_code=400,
                detail="approvalId and decision=approved|denied are required",
            )
        if "actor" in body:
            raise HTTPException(
                status_code=400,
                detail="approval actor is authenticated by the host, not request data",
            )
        actor = _approval_actor(request, native_approval_token)
        try:
            approval = await runtime.resolve_approval(
                approval_id,
                decision,
                actor=actor,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="approval not found") from exc
        except LedgerError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return approval.model_dump(mode="json", by_alias=True)

    @app.get("/threads/{thread_id}/artifacts/{artifact_id}")
    async def artifact(thread_id: str, artifact_id: str) -> Response:
        """Serve a stored artifact's raw bytes (user-uploaded images today).

        History snapshots reference images by this URL (a relative path the
        frontend resolves against its base url), so a long thread never bloats
        the history JSON with inline base64 — the browser loads each image on
        demand. Auth is the same ``require_auth`` middleware as every other
        endpoint; ``artifact_id`` is validated inside the artifact store.
        """
        _canonical_thread_id({"threadId": thread_id})
        if not re.fullmatch(r"art_[A-Za-z0-9_-]{1,80}", artifact_id):
            raise HTTPException(
                status_code=400, detail="artifactId must match art_[A-Za-z0-9_-]{1,80}"
            )
        try:
            data, media_type = await runtime.read_artifact(thread_id, artifact_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="artifact not found") from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="artifact not found") from exc
        if media_type is None:
            # Only ``put_bytes`` (image) artifacts are served; a missing media
            # type means a text artifact slipped through, which we refuse rather
            # than guess a content type.
            raise HTTPException(
                status_code=415, detail="artifact has no recorded media type"
            )
        return Response(content=data, media_type=media_type)

    # Raw, untranslated event channel for the debug viewer. Kept separate from
    # the translated /agent stream: this one is full-fidelity observation only.
    register_debug_routes(
        app, runtime, manager, canonical_thread_id=_canonical_thread_id
    )

    return app

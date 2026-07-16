from __future__ import annotations

from collections.abc import Iterable
from contextlib import AsyncExitStack
from typing import Self
from uuid import uuid4

import anyio

from knuth.core.events import (
    DurableRuntimeEventDraft,
    RunInvocationEndedDraft,
    RunInvocationStartedDraft,
    RunCreatedDraft,
    RunResumedDraft,
    UserMessageDraft,
    ledger_message_id,
)
from knuth.core.messages import ImageRef, UserImageInput, ext_for_image_media_type
from knuth.core.types import ErrorInfo, RunStatus
from knuth_llmd import InferenceConfig, InferenceRuntimeOptions

from knuth_runtime.interrupts import InterruptController, PauseController
from knuth_runtime.invocation import RunInvocationMode, RuntimeInvocation
from knuth_runtime.ledger import RESUMABLE_STATUSES, LedgerError
from knuth_runtime.loop import run_agent_loop
from knuth_runtime.middleware import MessageMiddlewareCheckpoint
from knuth_runtime.observation import (
    ListenerHandle,
    LiveRuntimeObservation,
    RuntimeEventListener,
    RuntimeObservationError,
)
from knuth_runtime.result import RunResult, answer_from_events
from knuth_runtime.services import RuntimeServices


class RunSession:
    def __init__(
        self,
        *,
        mode: RunInvocationMode,
        services: RuntimeServices,
        inference_config: InferenceConfig,
        prompt: str | None = None,
        run_id: str | None = None,
        parent_run_id: str | None = None,
        parent_tool_call_id: str | None = None,
        child_key: str | None = None,
        max_turns: int = 32,
        agent_definition_digest: str | None = None,
        policy_cap_digest: str | None = None,
        listeners: Iterable[RuntimeEventListener] = (),
        runtime_options: InferenceRuntimeOptions | None = None,
        images: Iterable[UserImageInput] = (),
    ) -> None:
        self._mode = mode
        self._services = services
        self._inference_config = inference_config
        self._prompt = prompt
        self._images = tuple(images)
        self._run_id = run_id
        self._parent_run_id = parent_run_id
        self._parent_tool_call_id = parent_tool_call_id
        self._child_key = child_key
        self._max_turns = max_turns
        self._agent_definition_digest = agent_definition_digest
        self._policy_cap_digest = policy_cap_digest
        self._initial_listeners = tuple(listeners)
        self._runtime_options = runtime_options
        self._exit_stack: AsyncExitStack | None = None
        self._task_group: anyio.abc.TaskGroup | None = None
        self._observation: LiveRuntimeObservation | None = None
        self._interrupts = InterruptController(run_id=run_id)
        self._pauses = PauseController()
        self._done = anyio.Event()
        self._entered = False
        self._final_result: RunResult | None = None
        self._error: BaseException | None = None

    @property
    def run_id(self) -> str:
        if self._run_id is None:
            raise RuntimeError("run_id is available after entering the session")
        return self._run_id

    @property
    def final_result(self) -> RunResult | None:
        return self._final_result

    async def __aenter__(self) -> Self:
        if self._entered:
            raise RuntimeError("RunSession cannot be entered more than once")
        self._entered = True
        self._exit_stack = AsyncExitStack()
        try:
            self._task_group = await self._exit_stack.enter_async_context(
                anyio.create_task_group()
            )
            self._observation = LiveRuntimeObservation(self._task_group)
            for listener in self._initial_listeners:
                await self._observation.add_listener(listener)
            await self._prepare_run_id()
            # The controller is created once in __init__ so an interrupt that
            # races __aenter__ is not lost; never recreate it here.
            invocation = RuntimeInvocation(
                run_id=self.run_id,
                mode=self._mode,
                services=self._services,
                observation=self._observation,
                interrupts=self._interrupts,
                pauses=self._pauses,
            )
            await invocation.emit(RunInvocationStartedDraft(mode=self._mode))
            await self._prepare_run(invocation)
            self._task_group.start_soon(self._drive, invocation)
        except BaseException:
            # A failed enter must still unwind the task group, or its
            # listener drain tasks would leak.
            if self._task_group is not None:
                self._task_group.cancel_scope.cancel()
            await self._exit_stack.aclose()
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._task_group is None or self._exit_stack is None:
            return
        if not self._done.is_set():
            self._task_group.cancel_scope.cancel()
        if self._observation is not None:
            with anyio.CancelScope(shield=True):
                await self._observation.aclose()
        if self._done.is_set():
            self._task_group.cancel_scope.cancel()
        await self._exit_stack.__aexit__(exc_type, exc, tb)

    def interrupt(self, reason: str = "user_stop") -> bool:
        """Trigger this invocation's interrupt signal and wake blocking awaits.

        Returns whether this call first flipped the sticky signal. It does not
        guarantee active work was running, nor that durable state has reached
        ``INTERRUPTED`` — the agent loop's safe point owns that. Plain context
        exit (``__aexit__``) never forges an interrupt; only this call does.
        """
        return self._interrupts.interrupt(reason)

    def request_pause(self, reason: str = "paused_by_user") -> bool:
        """Stop scheduling at the next safe point without cancelling work."""
        if self._done.is_set():
            return False
        return self._pauses.request(reason)

    async def add_listener(self, listener: RuntimeEventListener) -> ListenerHandle:
        if not self._entered or self._observation is None:
            raise RuntimeError("RunSession.add_listener() requires an active session")
        return await self._observation.add_listener(listener)

    async def result(self) -> RunResult:
        if not self._entered:
            raise RuntimeError("RunSession.result() requires an active session")
        await self._done.wait()
        if self._error is not None:
            raise self._error
        result = self._final_result
        failures = (
            self._observation.required_failures
            if self._observation is not None
            else ()
        )
        if failures:
            raise RuntimeObservationError(
                "required runtime event listener failed",
                run_id=self.run_id,
                result=result,
                failures=failures,
            )
        if result is None:
            raise RuntimeError("RunSession completed without a result")
        return result

    async def _prepare_run_id(self) -> None:
        if self._mode == "start":
            if self._prompt is None:
                raise ValueError("prompt is required to start a new run")
            self._run_id = self._run_id or f"run_{uuid4().hex}"
            return
        if self._run_id is None:
            raise ValueError("run_id is required")

    async def _prepare_run(self, invocation: RuntimeInvocation) -> None:
        if self._mode == "start":
            if self._prompt is None:
                raise RuntimeError("start session missing prompt")
            images = await self._store_images(invocation.run_id)
            events = await invocation.emit_many(
                [
                    RunCreatedDraft(
                        query=self._prompt,
                        parent_run_id=self._parent_run_id,
                        parent_tool_call_id=self._parent_tool_call_id,
                        child_key=self._child_key,
                        max_turns=self._max_turns,
                        agent_definition_digest=self._agent_definition_digest,
                        policy_cap_digest=self._policy_cap_digest,
                    ),
                    UserMessageDraft(content=self._prompt, images=images),
                ]
            )
            await self._run_after_user_message_committed(invocation, events[-1].seq)
            return
        run = await self._services.ledger.get_run(invocation.run_id)
        if self._mode == "continue":
            if self._prompt is None:
                raise ValueError("prompt is required to continue a run")
            images = await self._store_images(invocation.run_id)
            # A finished or interrupted run continues by opening a fresh turn:
            # the new user input flips it back to RUNNING. The abandoned work of
            # an INTERRUPTED run is never replayed; the loop starts from durable
            # context.
            drafts: list[DurableRuntimeEventDraft] = [
                UserMessageDraft(content=self._prompt, images=images)
            ]
            if run.status in {RunStatus.SUCCEEDED, RunStatus.INTERRUPTED}:
                drafts.append(RunResumedDraft(cause="user_message"))
            events = await invocation.emit_many(drafts)
            await self._run_after_user_message_committed(invocation, events[0].seq)
            return
        # resume: unlock through the ledger; pending approvals make this fail
        # loudly instead of silently re-entering the loop. INTERRUPTED and
        # RUNNING are not resumable — the former abandoned its work (continue
        # with new input), the latter is for live attach or explicit recovery.
        if run.status not in RESUMABLE_STATUSES:
            raise LedgerError(
                f"run {invocation.run_id} is {run.status.value} and cannot be resumed"
            )
        await invocation.emit(RunResumedDraft(cause="user_resume"))

    async def _store_images(self, run_id: str) -> list[ImageRef]:
        """Persist raw user image bytes to the artifact store and return the
        durable references (artifact_id only — no base64 in the ledger)."""
        if not self._images:
            return []
        store = self._services.artifact_store
        refs: list[ImageRef] = []
        for image in self._images:
            ext = ext_for_image_media_type(image.media_type)
            stored = await store.put_bytes(
                run_id,
                image.data,
                kind="user_image",
                ext=ext,
                media_type=image.media_type,
            )
            refs.append(
                ImageRef(
                    artifact_id=stored.id,
                    media_type=image.media_type,
                    filename=image.filename,
                )
            )
        return refs

    async def _run_after_user_message_committed(
        self, invocation: RuntimeInvocation, user_message_seq: int
    ) -> None:
        runner = invocation.services.message_middleware_runner
        if runner is None:
            return
        try:
            await runner.run_checkpoint(
                invocation.run_id,
                MessageMiddlewareCheckpoint.AFTER_USER_MESSAGE_COMMITTED,
                turn_start_id=ledger_message_id(user_message_seq),
            )
        except Exception:
            # Turn-level reminders are a best-effort optimization; the blocking
            # model boundary remains BEFORE_MODEL_REQUEST.
            return

    async def _drive(self, invocation: RuntimeInvocation) -> None:
        status: RunStatus | None = None
        error: ErrorInfo | None = None
        try:
            status = await run_agent_loop(
                invocation,
                self._inference_config,
                runtime_options=self._runtime_options,
            )
            events = await self._services.ledger.list_events(invocation.run_id)
            self._final_result = RunResult(
                answer=answer_from_events(events),
                run_id=invocation.run_id,
                status=status,
            )
        except Exception as exc:
            self._error = exc
            error = ErrorInfo(code=exc.__class__.__name__, message=str(exc))
        finally:
            await invocation.emit(
                RunInvocationEndedDraft(
                    mode=self._mode,
                    status=status,
                    error=error,
                )
            )
            if status in {
                RunStatus.SUCCEEDED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
                RunStatus.INTERRUPTED,
            }:
                self._services.tool_broker.release_run_bindings(invocation.run_id)
            if self._observation is not None:
                await self._observation.aclose()
            self._done.set()

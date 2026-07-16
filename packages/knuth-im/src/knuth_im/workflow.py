"""Knuth IM host-side JavaScript workflows.

The workflow script runs in a separate QuickJS process with no filesystem,
network, environment, subprocess, or module-loading capability.  Its only host
bridge is ``agent(call_key, prompt, options)``.  Every agent call becomes an
ordinary bounded ``AgentRun`` and therefore keeps the existing tool policy,
approval, event, and recovery semantics.
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import secrets
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from multiprocessing.connection import Connection
from typing import Any

import anyio
import quickjs

from knuth.core.invocations import ToolInvocation, ToolInvocationStatus
from knuth.core.runs import child_run_id_for
from knuth.core.tools import ToolResult
from knuth.core.types import RunStatus
from knuth_runtime import AgentRuntime, LedgerError
from knuth_toold import ToolEffect, ToolManifest, ToolRisk, ToolRuntimeContext


_TERMINAL_RUN_STATUSES = frozenset(
    {
        RunStatus.SUCCEEDED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
        RunStatus.INTERRUPTED,
    }
)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _utf8_size(value: str) -> int:
    return len(value.encode("utf-8"))


@dataclass(frozen=True, slots=True)
class WorkflowConfig:
    """Host-owned workflow and child-agent resource limits."""

    max_concurrency: int = 8
    max_calls: int = 64
    max_agent_turns: int = 8
    deadline_s: float = 300.0
    max_script_bytes: int = 64 * 1024
    max_args_bytes: int = 64 * 1024
    max_result_bytes: int = 64 * 1024
    max_prompt_bytes: int = 20 * 1024
    max_options_bytes: int = 4 * 1024
    vm_memory_bytes: int = 64 * 1024 * 1024
    vm_stack_bytes: int = 512 * 1024

    def __post_init__(self) -> None:
        positive_ints = {
            "max_concurrency": self.max_concurrency,
            "max_calls": self.max_calls,
            "max_agent_turns": self.max_agent_turns,
            "max_script_bytes": self.max_script_bytes,
            "max_args_bytes": self.max_args_bytes,
            "max_result_bytes": self.max_result_bytes,
            "max_prompt_bytes": self.max_prompt_bytes,
            "max_options_bytes": self.max_options_bytes,
            "vm_memory_bytes": self.vm_memory_bytes,
            "vm_stack_bytes": self.vm_stack_bytes,
        }
        for name, value in positive_ints.items():
            if value < 1:
                raise ValueError(f"workflow {name} must be positive")
        if self.deadline_s <= 0:
            raise ValueError("workflow deadline_s must be positive")
        if self.max_concurrency > self.max_calls:
            raise ValueError("workflow max_concurrency cannot exceed max_calls")

    @property
    def policy_cap_digest(self) -> str:
        return _digest(
            {
                "cap": "knuth-im-workflow-agent:v1",
                "nested_workflow": False,
            }
        )

    def agent_definition_digest(
        self,
        *,
        input_hash: str,
        max_turns: int,
    ) -> str:
        return _digest(
            {
                "profile": "knuth-im-workflow-agent:v1",
                "input_hash": input_hash,
                "max_turns": max_turns,
            }
        )


class WorkflowSandboxError(RuntimeError):
    """A bounded, user-visible workflow sandbox failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


AgentCall = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]


def _sandbox_bootstrap(
    *,
    bridge_name: str,
    source_name: str,
    args_name: str,
    resolve_name: str,
    poll_name: str,
) -> str:
    return f"""
(() => {{
  "use strict";
  const bridge = globalThis[{json.dumps(bridge_name)}];
  const source = globalThis[{json.dumps(source_name)}];
  const args = JSON.parse(globalThis[{json.dumps(args_name)}]);
  delete globalThis[{json.dumps(bridge_name)}];
  delete globalThis[{json.dumps(source_name)}];
  delete globalThis[{json.dumps(args_name)}];

  const NativePromise = Promise;
  const NativeJSON = JSON;
  const pending = new Map();
  let done = false;
  let result = null;
  let error = null;

  const agent = Object.freeze(function agent(callKey, prompt, options = {{}}) {{
    return new NativePromise((resolve, reject) => {{
      const requestId = bridge(
        callKey,
        prompt,
        NativeJSON.stringify(options),
      );
      pending.set(requestId, {{ resolve, reject }});
    }});
  }});

  const pipeline = Object.freeze(async function pipeline(items, mapper) {{
    if (!Array.isArray(items)) {{
      throw new TypeError("pipeline items must be an array");
    }}
    if (typeof mapper !== "function") {{
      throw new TypeError("pipeline mapper must be a function");
    }}
    return await NativePromise.all(items.map(mapper));
  }});

  const AsyncFunction = Object.getPrototypeOf(async function() {{}}).constructor;
  let runner;
  try {{
    runner = new AsyncFunction(
      "args",
      "agent",
      "pipeline",
      '"use strict";\\n' + source + '\\n//# sourceURL=knuth-workflow.js',
    );
  }} catch (caught) {{
    done = true;
    error = "workflow_compile_error: " + String(caught);
  }}

  globalThis[{json.dumps(resolve_name)}] = function resolveRequest(
    requestId,
    ok,
    payloadJson,
  ) {{
    const request = pending.get(requestId);
    if (!request) {{
      throw new Error("unknown workflow request id");
    }}
    pending.delete(requestId);
    const payload = NativeJSON.parse(payloadJson);
    if (ok) {{
      request.resolve(payload);
    }} else {{
      request.reject(new Error(String(payload)));
    }}
  }};

  globalThis[{json.dumps(poll_name)}] = function pollWorkflow() {{
    return NativeJSON.stringify({{
      done,
      pending: pending.size,
      result,
      error,
    }});
  }};

  if (runner) {{
    NativePromise.resolve(runner(args, agent, pipeline)).then(
      value => {{
        try {{
          result = NativeJSON.stringify(value);
        }} catch (caught) {{
          error = "workflow_result_not_json: " + String(caught);
        }}
        done = true;
      }},
      caught => {{
        error = "workflow_execution_error: " + String(caught);
        done = true;
      }},
    );
  }}
}})();
"""


def _quickjs_worker(
    connection: Connection,
    script: str,
    args_json: str,
    max_calls: int,
    vm_memory_bytes: int,
    vm_stack_bytes: int,
) -> None:
    """Child-process entrypoint.  It intentionally exposes one RPC only."""
    try:
        os.environ.clear()
        with tempfile.TemporaryDirectory(prefix="knuth-workflow-") as workdir:
            os.chdir(workdir)
            context = quickjs.Context()
            context.set_memory_limit(vm_memory_bytes)
            context.set_max_stack_size(vm_stack_bytes)

            token = secrets.token_hex(12)
            bridge_name = f"__knuth_bridge_{token}"
            source_name = f"__knuth_source_{token}"
            args_name = f"__knuth_args_{token}"
            resolve_name = f"__knuth_resolve_{token}"
            poll_name = f"__knuth_poll_{token}"
            next_request_id = 0

            def request_agent(
                call_key: object,
                prompt: object,
                options_json: object,
            ) -> int:
                nonlocal next_request_id
                next_request_id += 1
                if next_request_id > max_calls:
                    raise WorkflowSandboxError(
                        "call_limit_exceeded",
                        (
                            "workflow exceeded the"
                            f" {max_calls} agent-request limit"
                        ),
                    )
                connection.send(
                    {
                        "type": "agent",
                        "request_id": next_request_id,
                        "call_key": call_key,
                        "prompt": prompt,
                        "options_json": options_json,
                    }
                )
                return next_request_id

            context.add_callable(bridge_name, request_agent)
            context.set(source_name, script)
            context.set(args_name, args_json)
            context.eval(
                _sandbox_bootstrap(
                    bridge_name=bridge_name,
                    source_name=source_name,
                    args_name=args_name,
                    resolve_name=resolve_name,
                    poll_name=poll_name,
                )
            )
            resolve_request = context.get(resolve_name)
            poll_workflow = context.get(poll_name)
            context.eval(
                f"delete globalThis[{json.dumps(resolve_name)}];"
                f"delete globalThis[{json.dumps(poll_name)}];"
            )

            while True:
                while context.execute_pending_job():
                    pass
                state = json.loads(poll_workflow())
                if state["done"]:
                    if state["pending"]:
                        raise WorkflowSandboxError(
                            "unawaited_agent_calls",
                            "workflow returned before all agent calls were awaited",
                        )
                    if state["error"] is not None:
                        raise WorkflowSandboxError(
                            "script_failed",
                            str(state["error"]),
                        )
                    result_json = state["result"]
                    if not isinstance(result_json, str):
                        raise WorkflowSandboxError(
                            "result_not_json",
                            "workflow result is not JSON serializable",
                        )
                    connection.send(
                        {
                            "type": "result",
                            "result_json": result_json,
                        }
                    )
                    return

                if not connection.poll(0.1):
                    continue
                response = connection.recv()
                if not isinstance(response, dict) or response.get("type") != "agent_result":
                    raise WorkflowSandboxError(
                        "protocol_error",
                        "workflow host returned an invalid response",
                    )
                resolve_request(
                    response.get("request_id"),
                    bool(response.get("ok")),
                    _canonical_json(response.get("payload")),
                )
    except BaseException as exc:
        try:
            code = (
                exc.code
                if isinstance(exc, WorkflowSandboxError)
                else "sandbox_crashed"
            )
            connection.send(
                {
                    "type": "error",
                    "code": code,
                    "message": str(exc),
                }
            )
        except BaseException:
            pass
    finally:
        connection.close()


class QuickJSWorkflowSandbox:
    """Run one frozen script snapshot in a killable capability-free process."""

    def __init__(self, config: WorkflowConfig | None = None) -> None:
        self._config = config or WorkflowConfig()

    async def run(
        self,
        script: str,
        args: Any,
        agent_call: AgentCall,
    ) -> Any:
        config = self._config
        if not isinstance(script, str) or not script.strip():
            raise WorkflowSandboxError(
                "invalid_script",
                "workflow script must be a non-empty string",
            )
        if _utf8_size(script) > config.max_script_bytes:
            raise WorkflowSandboxError(
                "script_too_large",
                f"workflow script exceeds {config.max_script_bytes} bytes",
            )
        try:
            args_json = _canonical_json(args)
        except (TypeError, ValueError) as exc:
            raise WorkflowSandboxError(
                "invalid_args",
                "workflow args must be JSON serializable",
            ) from exc
        if _utf8_size(args_json) > config.max_args_bytes:
            raise WorkflowSandboxError(
                "args_too_large",
                f"workflow args exceed {config.max_args_bytes} bytes",
            )

        process_context = multiprocessing.get_context("spawn")
        parent_connection, child_connection = process_context.Pipe(duplex=True)
        process = process_context.Process(
            target=_quickjs_worker,
            args=(
                child_connection,
                script,
                args_json,
                config.max_calls,
                config.vm_memory_bytes,
                config.vm_stack_bytes,
            ),
            name="knuth-workflow-sandbox",
            daemon=True,
        )
        process.start()
        child_connection.close()
        send_lock = anyio.Lock()
        result_send, result_receive = anyio.create_memory_object_stream[
            tuple[str, Any]
        ](1)

        async def send_agent_result(
            request_id: int,
            *,
            ok: bool,
            payload: Any,
        ) -> None:
            message = {
                "type": "agent_result",
                "request_id": request_id,
                "ok": ok,
                "payload": payload,
            }
            async with send_lock:
                await anyio.to_thread.run_sync(
                    parent_connection.send,
                    message,
                    abandon_on_cancel=True,
                )

        async def handle_agent(message: dict[str, Any]) -> None:
            request_id = message.get("request_id")
            if not isinstance(request_id, int):
                return
            try:
                call_key, prompt, options = self._agent_request(message)
                result = await agent_call(call_key, prompt, options)
            except BaseException as exc:
                if isinstance(exc, anyio.get_cancelled_exc_class()):
                    raise
                await send_agent_result(
                    request_id,
                    ok=False,
                    payload=f"{type(exc).__name__}: {exc}",
                )
            else:
                await send_agent_result(request_id, ok=True, payload=result)

        async def receive_messages(task_group: anyio.abc.TaskGroup) -> None:
            while True:
                try:
                    message = await anyio.to_thread.run_sync(
                        parent_connection.recv,
                        abandon_on_cancel=True,
                    )
                except EOFError:
                    await result_send.send(
                        (
                            "error",
                            WorkflowSandboxError(
                                "sandbox_exited",
                                "workflow sandbox exited without a result",
                            ),
                        )
                    )
                    return
                if not isinstance(message, dict):
                    await result_send.send(
                        (
                            "error",
                            WorkflowSandboxError(
                                "protocol_error",
                                "workflow sandbox returned an invalid message",
                            ),
                        )
                    )
                    return
                message_type = message.get("type")
                if message_type == "agent":
                    task_group.start_soon(handle_agent, message)
                    continue
                if message_type == "result":
                    result_json = message.get("result_json")
                    if not isinstance(result_json, str):
                        await result_send.send(
                            (
                                "error",
                                WorkflowSandboxError(
                                    "protocol_error",
                                    "workflow result payload is invalid",
                                ),
                            )
                        )
                        return
                    if _utf8_size(result_json) > config.max_result_bytes:
                        await result_send.send(
                            (
                                "error",
                                WorkflowSandboxError(
                                    "result_too_large",
                                    (
                                        "workflow result exceeds"
                                        f" {config.max_result_bytes} bytes"
                                    ),
                                ),
                            )
                        )
                        return
                    await result_send.send(("result", json.loads(result_json)))
                    return
                if message_type == "error":
                    await result_send.send(
                        (
                            "error",
                            WorkflowSandboxError(
                                str(message.get("code") or "sandbox_failed"),
                                str(message.get("message") or "workflow sandbox failed"),
                            ),
                        )
                    )
                    return
                await result_send.send(
                    (
                        "error",
                        WorkflowSandboxError(
                            "protocol_error",
                            f"unknown workflow message type: {message_type}",
                        ),
                    )
                )
                return

        try:
            with anyio.fail_after(config.deadline_s):
                async with anyio.create_task_group() as task_group:
                    task_group.start_soon(receive_messages, task_group)
                    kind, payload = await result_receive.receive()
                    task_group.cancel_scope.cancel()
                if kind == "error":
                    raise payload
                return payload
        except TimeoutError as exc:
            raise WorkflowSandboxError(
                "deadline_exceeded",
                f"workflow exceeded the {config.deadline_s:g}s deadline",
            ) from exc
        finally:
            with anyio.CancelScope(shield=True):
                result_send.close()
                result_receive.close()
                parent_connection.close()
                if process.is_alive():
                    process.terminate()
                await anyio.to_thread.run_sync(process.join, 2)
                if process.is_alive():
                    process.kill()
                    await anyio.to_thread.run_sync(process.join, 2)
                process.close()

    def _agent_request(
        self,
        message: dict[str, Any],
    ) -> tuple[str, str, dict[str, Any]]:
        config = self._config
        call_key = message.get("call_key")
        prompt = message.get("prompt")
        options_json = message.get("options_json")
        if not isinstance(call_key, str) or not call_key.strip():
            raise WorkflowSandboxError(
                "invalid_call_key",
                "agent call_key must be a non-empty string",
            )
        if _utf8_size(call_key) > 256:
            raise WorkflowSandboxError(
                "invalid_call_key",
                "agent call_key exceeds 256 bytes",
            )
        if not isinstance(prompt, str) or not prompt.strip():
            raise WorkflowSandboxError(
                "invalid_prompt",
                "agent prompt must be a non-empty string",
            )
        if _utf8_size(prompt) > config.max_prompt_bytes:
            raise WorkflowSandboxError(
                "invalid_prompt",
                f"agent prompt exceeds {config.max_prompt_bytes} bytes",
            )
        if not isinstance(options_json, str):
            raise WorkflowSandboxError(
                "invalid_options",
                "agent options must be a JSON object",
            )
        if _utf8_size(options_json) > config.max_options_bytes:
            raise WorkflowSandboxError(
                "invalid_options",
                f"agent options exceed {config.max_options_bytes} bytes",
            )
        try:
            options = json.loads(options_json)
        except json.JSONDecodeError as exc:
            raise WorkflowSandboxError(
                "invalid_options",
                "agent options are not valid JSON",
            ) from exc
        if not isinstance(options, dict):
            raise WorkflowSandboxError(
                "invalid_options",
                "agent options must be an object",
            )
        unknown = set(options) - {"label", "maxTurns"}
        if unknown:
            raise WorkflowSandboxError(
                "invalid_options",
                f"unknown agent options: {', '.join(sorted(unknown))}",
            )
        label = options.get("label")
        if label is not None and (
            not isinstance(label, str) or not label.strip() or _utf8_size(label) > 200
        ):
            raise WorkflowSandboxError(
                "invalid_options",
                "agent label must be a non-empty string of at most 200 bytes",
            )
        max_turns = options.get("maxTurns")
        if max_turns is not None and (
            not isinstance(max_turns, int)
            or isinstance(max_turns, bool)
            or max_turns < 1
            or max_turns > config.max_agent_turns
        ):
            raise WorkflowSandboxError(
                "invalid_options",
                (
                    "agent maxTurns must be an integer between 1 and"
                    f" {config.max_agent_turns}"
                ),
            )
        return call_key, prompt, options


class WorkflowToolProvider:
    """Model-visible workflow launch request executed by the host supervisor."""

    name = "knuth-workflow"
    _BINDING_REVISION = "knuth-workflow:v1"

    def __init__(self, config: WorkflowConfig | None = None) -> None:
        self._config = config or WorkflowConfig()
        self._runtime: AgentRuntime | None = None
        self._agent_run_ids: set[str] = set()

    def bind(self, runtime: AgentRuntime) -> None:
        if self._runtime is not None and self._runtime is not runtime:
            raise RuntimeError("workflow provider is already bound")
        self._runtime = runtime

    def register_agent_run(self, run_id: str) -> None:
        self._agent_run_ids.add(run_id)

    async def list_tools_for_run(self, run_id: str) -> list[ToolManifest]:
        if await self._is_workflow_agent(run_id):
            return []
        return await self.list_tools()

    async def _is_workflow_agent(self, run_id: str) -> bool:
        if run_id in self._agent_run_ids:
            return True
        runtime = self._runtime
        if runtime is None:
            return False
        try:
            run = (await runtime.run_state(run_id)).run
        except KeyError:
            return False
        return run.policy_cap_digest == self._config.policy_cap_digest

    async def list_tools(self) -> list[ToolManifest]:
        config = self._config
        return [
            ToolManifest(
                name="workflow",
                description=(
                    "Run an approved, bounded JavaScript workflow. The script"
                    " body may use await agent(callKey, prompt, options),"
                    " pipeline(items, mapper), pure JSON computation, and return"
                    " a JSON result. It has no direct filesystem, shell,"
                    " network, environment, or module access."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 120,
                        },
                        "script": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": config.max_script_bytes,
                        },
                        "args": {},
                    },
                    "required": ["script"],
                    "additionalProperties": False,
                },
                effect=ToolEffect.DANGEROUS,
                risk=ToolRisk.HIGH,
                max_arguments_bytes=(
                    config.max_script_bytes + config.max_args_bytes + 4096
                ),
            )
        ]

    def binding_revision(self, _run_id: str, _tool_name: str) -> str:
        return self._BINDING_REVISION

    async def call_tool(
        self,
        invocation: ToolInvocation,
        _ctx: ToolRuntimeContext,
    ) -> ToolResult:
        return ToolResult.from_error(
            "workflow_not_executable_in_tool_provider",
            (
                f"Workflow call {invocation.tool_call_id} must be driven by the"
                " host workflow supervisor."
            ),
            retryable=False,
        )

    async def awaits_external_result(self, _invocation: ToolInvocation) -> bool:
        return True


@dataclass(slots=True)
class _AgentCallState:
    input_hash: str
    done: anyio.Event = field(default_factory=anyio.Event)
    result: dict[str, Any] | None = None
    error: BaseException | None = None


@dataclass(slots=True)
class _WorkflowExecution:
    key: str
    workflow_id: str
    parent_run_id: str
    parent_tool_call_id: str
    script_hash: str
    args_hash: str
    live_manager: Any
    done: anyio.Event = field(default_factory=anyio.Event)
    resumed: anyio.Event = field(default_factory=anyio.Event)
    call_lock: anyio.Lock = field(default_factory=anyio.Lock)
    calls: dict[str, _AgentCallState] = field(default_factory=dict)
    active_children: set[str] = field(default_factory=set)
    started_children: set[str] = field(default_factory=set)
    response: dict[str, Any] | None = None
    scope: anyio.CancelScope | None = None
    paused: bool = False
    stop_reason: str | None = None

    def __post_init__(self) -> None:
        self.resumed.set()


class WorkflowSupervisor:
    """Own background workflow execution and deterministic child Run replay."""

    def __init__(
        self,
        runtime: AgentRuntime,
        provider: WorkflowToolProvider,
        *,
        config: WorkflowConfig | None = None,
        sandbox: QuickJSWorkflowSandbox | None = None,
        delegate_supervisor: Any | None = None,
    ) -> None:
        self._runtime = runtime
        self._provider = provider
        self._config = config or WorkflowConfig()
        self._sandbox = sandbox or QuickJSWorkflowSandbox(self._config)
        self._delegate_supervisor = delegate_supervisor
        self._task_group: anyio.abc.TaskGroup | None = None
        self._lock = anyio.Lock()
        self._creation_lock = anyio.Lock()
        self._executions: dict[str, _WorkflowExecution] = {}

    def bind(self, task_group: anyio.abc.TaskGroup) -> None:
        self._task_group = task_group

    async def resolve(
        self,
        parent_run_id: str,
        parent_tool_call_id: str,
        live_manager: Any,
    ) -> dict[str, Any]:
        invocation = await self._workflow_invocation(
            parent_run_id,
            parent_tool_call_id,
        )
        workflow_id = self._workflow_id(parent_run_id, parent_tool_call_id)
        if invocation.status in {
            ToolInvocationStatus.SUCCEEDED,
            ToolInvocationStatus.FAILED,
        }:
            return {
                "status": "resolved",
                "workflowId": workflow_id,
                "outcome": (
                    "succeeded"
                    if invocation.status == ToolInvocationStatus.SUCCEEDED
                    else "failed"
                ),
            }

        script, args = self._snapshot(invocation)
        key = f"{parent_run_id}:{parent_tool_call_id}"
        async with self._lock:
            execution = self._executions.get(key)
            if execution is None:
                execution = _WorkflowExecution(
                    key=key,
                    workflow_id=workflow_id,
                    parent_run_id=parent_run_id,
                    parent_tool_call_id=parent_tool_call_id,
                    script_hash=hashlib.sha256(script.encode("utf-8")).hexdigest(),
                    args_hash=_digest(args),
                    live_manager=live_manager,
                )
                self._executions[key] = execution
                task_group = self._task_group
                if task_group is None:
                    raise RuntimeError(
                        "workflow supervisor used before bind()"
                    )
                task_group.start_soon(
                    self._drive,
                    execution,
                    script,
                    args,
                )
            else:
                if (
                    execution.script_hash
                    != hashlib.sha256(script.encode("utf-8")).hexdigest()
                    or execution.args_hash != _digest(args)
                ):
                    raise LedgerError(
                        "active workflow conflicts with the frozen tool request"
                    )
                if execution.paused:
                    execution.paused = False
                    execution.resumed.set()

        await execution.done.wait()
        assert execution.response is not None
        return execution.response

    async def request_pause(self, run_id: str, live_manager: Any) -> bool:
        execution = self._execution_for_parent(run_id)
        if execution is None or execution.done.is_set():
            return False
        execution.paused = True
        execution.resumed = anyio.Event()
        for child_run_id in list(execution.active_children):
            self._pause_child(child_run_id, live_manager)
        return True

    async def interrupt(self, run_id: str, live_manager: Any) -> bool:
        execution = self._execution_for_parent(run_id)
        if execution is None or execution.done.is_set():
            return False
        execution.stop_reason = "workflow_stopped_by_user"
        for child_run_id in list(execution.started_children):
            await self._interrupt_child(
                child_run_id,
                live_manager,
                reason="workflow_stopped_by_user",
            )
        if execution.scope is not None:
            execution.scope.cancel()
        return True

    def _execution_for_parent(
        self,
        parent_run_id: str,
    ) -> _WorkflowExecution | None:
        return next(
            (
                execution
                for execution in self._executions.values()
                if execution.parent_run_id == parent_run_id
            ),
            None,
        )

    async def _drive(
        self,
        execution: _WorkflowExecution,
        script: str,
        args: Any,
    ) -> None:
        outcome = "failed"
        tool_status = "workflow_failed"
        payload: dict[str, Any]
        try:
            with anyio.CancelScope() as scope:
                execution.scope = scope
                if execution.stop_reason is not None:
                    scope.cancel()
                try:
                    if scope.cancel_called:
                        raise WorkflowSandboxError(
                            "workflow_interrupted",
                            execution.stop_reason,
                        )
                    semaphore = anyio.Semaphore(self._config.max_concurrency)

                    async def call_agent(
                        call_key: str,
                        prompt: str,
                        options: dict[str, Any],
                    ) -> dict[str, Any]:
                        return await self._call_agent_once(
                            execution,
                            semaphore,
                            call_key,
                            prompt,
                            options,
                        )

                    result = await self._sandbox.run(script, args, call_agent)
                except Exception as exc:
                    code = (
                        exc.code
                        if isinstance(exc, WorkflowSandboxError)
                        else "workflow_failed"
                    )
                    await self._interrupt_started_children(
                        execution,
                        reason="workflow_failed",
                    )
                    payload = {
                        "workflow_id": execution.workflow_id,
                        "status": "failed",
                        "script_hash": execution.script_hash,
                        "args_hash": execution.args_hash,
                        "error": {
                            "code": code,
                            "message": str(exc),
                        },
                    }
                else:
                    outcome = "succeeded"
                    tool_status = "workflow_succeeded"
                    payload = {
                        "workflow_id": execution.workflow_id,
                        "status": "succeeded",
                        "script_hash": execution.script_hash,
                        "args_hash": execution.args_hash,
                        "result": result,
                    }
            if scope.cancel_called:
                await self._interrupt_started_children(
                    execution,
                    reason=(
                        execution.stop_reason
                        or "workflow_execution_cancelled"
                    ),
                )
                payload = {
                    "workflow_id": execution.workflow_id,
                    "status": "interrupted",
                    "script_hash": execution.script_hash,
                    "args_hash": execution.args_hash,
                    "reason": (
                        execution.stop_reason or "workflow_execution_cancelled"
                    ),
                }
                tool_status = "workflow_interrupted"
        except BaseException as exc:
            payload = {
                "workflow_id": execution.workflow_id,
                "status": "failed",
                "script_hash": execution.script_hash,
                "args_hash": execution.args_hash,
                "error": {
                    "code": "workflow_supervisor_failed",
                    "message": f"{type(exc).__name__}: {exc}",
                },
            }

        observation = _canonical_json(payload)
        try:
            with anyio.CancelScope(shield=True):
                await self._runtime.submit_tool_result(
                    execution.parent_run_id,
                    execution.parent_tool_call_id,
                    outcome,
                    observation,
                    tool_status=tool_status,
                )
        except BaseException as exc:
            execution.response = {
                "status": "failed",
                "workflowId": execution.workflow_id,
                "error": f"{type(exc).__name__}: {exc}",
            }
        else:
            execution.response = {
                "status": "resolved",
                "workflowId": execution.workflow_id,
                "outcome": outcome,
            }
        finally:
            execution.done.set()
            async with self._lock:
                self._executions.pop(execution.key, None)

    async def _call_agent_once(
        self,
        execution: _WorkflowExecution,
        semaphore: anyio.Semaphore,
        call_key: str,
        prompt: str,
        options: dict[str, Any],
    ) -> dict[str, Any]:
        max_turns = options.get("maxTurns", self._config.max_agent_turns)
        frozen_input = {
            "call_key": call_key,
            "prompt": prompt,
            "options": options,
        }
        input_hash = _digest(frozen_input)
        owner = False
        async with execution.call_lock:
            state = execution.calls.get(call_key)
            if state is None:
                if len(execution.calls) >= self._config.max_calls:
                    raise WorkflowSandboxError(
                        "call_limit_exceeded",
                        (
                            "workflow exceeded the"
                            f" {self._config.max_calls} unique agent-call limit"
                        ),
                    )
                state = _AgentCallState(input_hash=input_hash)
                execution.calls[call_key] = state
                owner = True
            elif state.input_hash != input_hash:
                raise WorkflowSandboxError(
                    "call_key_conflict",
                    (
                        f"agent call_key {call_key!r} was reused with different"
                        " prompt or options"
                    ),
                )

        if not owner:
            await state.done.wait()
            if state.error is not None:
                raise state.error
            assert state.result is not None
            return state.result

        try:
            while execution.paused:
                await execution.resumed.wait()
            async with semaphore:
                while execution.paused:
                    await execution.resumed.wait()
                result = await self._run_agent(
                    execution,
                    call_key=call_key,
                    prompt=prompt,
                    max_turns=max_turns,
                    input_hash=input_hash,
                )
        except BaseException as exc:
            state.error = exc
            raise
        else:
            state.result = result
            return result
        finally:
            state.done.set()

    async def _run_agent(
        self,
        execution: _WorkflowExecution,
        *,
        call_key: str,
        prompt: str,
        max_turns: int,
        input_hash: str,
    ) -> dict[str, Any]:
        run_id = self._agent_run_id(
            execution.parent_run_id,
            execution.parent_tool_call_id,
            call_key,
        )
        agent_digest = self._config.agent_definition_digest(
            input_hash=input_hash,
            max_turns=max_turns,
        )
        policy_digest = self._config.policy_cap_digest
        self._provider.register_agent_run(run_id)
        execution.active_children.add(run_id)
        execution.started_children.add(run_id)
        try:
            async with self._creation_lock:
                attached = execution.live_manager.attach_if_live(run_id)
                if attached is not None:
                    live, subscriber = attached
                    live.fanout.remove(subscriber)
                    await subscriber.aclose()
                else:
                    try:
                        existing = await self._runtime.run_state(run_id)
                    except KeyError:
                        existing = None
                    if existing is not None:
                        self._require_same_agent(
                            existing.run,
                            parent_run_id=execution.parent_run_id,
                            parent_tool_call_id=(
                                execution.parent_tool_call_id
                            ),
                            child_key=call_key,
                            prompt=prompt,
                            max_turns=max_turns,
                            agent_digest=agent_digest,
                            policy_digest=policy_digest,
                        )
                        if existing.run.status in {
                            RunStatus.CREATED,
                            RunStatus.RUNNING,
                        }:
                            raise LedgerError(
                                f"workflow agent {run_id} is"
                                f" {existing.run.status.value} without a local"
                                " live session; explicit crash recovery is required"
                            )
                        live = None
                    else:

                        async def build_factory():
                            def make(listener):
                                return self._runtime.start(
                                    prompt,
                                    run_id=run_id,
                                    parent_run_id=execution.parent_run_id,
                                    parent_tool_call_id=(
                                        execution.parent_tool_call_id
                                    ),
                                    child_key=call_key,
                                    max_turns=max_turns,
                                    agent_definition_digest=agent_digest,
                                    policy_cap_digest=policy_digest,
                                    listeners=[listener],
                                )

                            return make

                        live, subscriber = (
                            await execution.live_manager.start_or_attach(
                                run_id,
                                prompt=prompt,
                                build_factory=build_factory,
                            )
                        )
                        live.fanout.remove(subscriber)
                        await subscriber.aclose()
            if live is not None:
                await live.finished.wait()
            return await self._drive_agent_to_terminal(
                execution,
                run_id,
                call_key=call_key,
                prompt=prompt,
                max_turns=max_turns,
                agent_digest=agent_digest,
                policy_digest=policy_digest,
            )
        finally:
            execution.active_children.discard(run_id)

    async def _interrupt_started_children(
        self,
        execution: _WorkflowExecution,
        *,
        reason: str,
    ) -> None:
        with anyio.CancelScope(shield=True):
            for run_id in list(execution.started_children):
                try:
                    await self._interrupt_child(
                        run_id,
                        execution.live_manager,
                        reason=reason,
                    )
                except Exception:
                    pass

    def _pause_child(self, run_id: str, live_manager: Any) -> bool:
        if live_manager.request_pause(
            run_id,
            reason="workflow_paused_by_user",
        ):
            return True
        if self._delegate_supervisor is None:
            return False
        pause_delegate = getattr(
            self._delegate_supervisor,
            "request_pause",
            None,
        )
        return bool(
            pause_delegate is not None
            and pause_delegate(run_id, live_manager)
        )

    async def _interrupt_child(
        self,
        run_id: str,
        live_manager: Any,
        *,
        reason: str,
    ) -> bool:
        if await live_manager.interrupt(run_id, reason=reason):
            return True
        if self._delegate_supervisor is None:
            return False
        interrupt_delegate = getattr(
            self._delegate_supervisor,
            "interrupt",
            None,
        )
        return bool(
            interrupt_delegate is not None
            and await interrupt_delegate(run_id, live_manager)
        )

    async def _drive_agent_to_terminal(
        self,
        execution: _WorkflowExecution,
        run_id: str,
        *,
        call_key: str,
        prompt: str,
        max_turns: int,
        agent_digest: str,
        policy_digest: str,
    ) -> dict[str, Any]:
        while True:
            state = await self._runtime.run_state(run_id)
            self._require_same_agent(
                state.run,
                parent_run_id=execution.parent_run_id,
                parent_tool_call_id=execution.parent_tool_call_id,
                child_key=call_key,
                prompt=prompt,
                max_turns=max_turns,
                agent_digest=agent_digest,
                policy_digest=policy_digest,
            )
            if state.run.status in _TERMINAL_RUN_STATUSES:
                return await self._terminal_agent_result(state.run)
            if execution.paused:
                await execution.resumed.wait()
                continue
            if state.run.status == RunStatus.PAUSED:
                await self._resume_agent(execution, run_id)
                continue
            if state.run.status == RunStatus.WAITING_APPROVAL:
                if state.pending_approvals:
                    await anyio.sleep(0.2)
                    continue
                await self._resume_agent(execution, run_id)
                continue
            if state.run.status == RunStatus.WAITING_TOOL_RESULT:
                waiting = (
                    state.open_batch.by_status(
                        ToolInvocationStatus.WAITING_TOOL_RESULT
                    )
                    if state.open_batch is not None
                    else ()
                )
                if not waiting:
                    await self._resume_agent(execution, run_id)
                    continue
                if (
                    self._delegate_supervisor is not None
                    and all(item.tool_name == "delegate" for item in waiting)
                ):
                    for invocation in waiting:
                        resolution = await self._delegate_supervisor.resolve(
                            run_id,
                            invocation.tool_call_id,
                            execution.live_manager,
                        )
                        if resolution.get("status") != "resolved":
                            break
                    else:
                        await self._resume_agent(execution, run_id)
                        continue
                await anyio.sleep(0.2)
                continue
            attached = execution.live_manager.attach_if_live(run_id)
            if attached is None:
                raise LedgerError(
                    f"workflow agent {run_id} is {state.run.status.value}"
                    " without a local live session"
                )
            live, subscriber = attached
            live.fanout.remove(subscriber)
            await subscriber.aclose()
            await live.finished.wait()

    async def _resume_agent(
        self,
        execution: _WorkflowExecution,
        run_id: str,
    ) -> None:
        async def build_factory():
            def make(listener):
                return self._runtime.resume(run_id, listeners=[listener])

            return make

        live, subscriber = await execution.live_manager.start_or_attach(
            run_id,
            prompt=None,
            build_factory=build_factory,
        )
        live.fanout.remove(subscriber)
        await subscriber.aclose()
        await live.finished.wait()

    def _require_same_agent(
        self,
        run: Any,
        *,
        parent_run_id: str,
        parent_tool_call_id: str,
        child_key: str,
        prompt: str,
        max_turns: int,
        agent_digest: str,
        policy_digest: str,
    ) -> None:
        if (
            run.parent_run_id != parent_run_id
            or run.parent_tool_call_id != parent_tool_call_id
            or run.child_key != child_key
            or run.query != prompt
            or run.max_turns != max_turns
            or run.agent_definition_digest != agent_digest
            or run.policy_cap_digest != policy_digest
        ):
            raise LedgerError(
                f"workflow agent {run.id} conflicts with its frozen call_key input"
            )

    async def _terminal_agent_result(self, run: Any) -> dict[str, Any]:
        page = await self._runtime.events(
            run.id,
            after_seq=max(0, run.last_seq - 100),
            through_seq=run.last_seq,
            limit=100,
        )
        terminal = next(
            (
                event
                for event in reversed(page.events)
                if event.type
                in {
                    "run.succeeded",
                    "run.failed",
                    "run.cancelled",
                    "run.interrupted",
                }
            ),
            None,
        )
        payload: dict[str, Any] = {
            "runId": run.id,
            "status": run.status.value,
        }
        if terminal is not None and terminal.type == "run.succeeded":
            payload["answer"] = terminal.answer
        elif terminal is not None and terminal.type == "run.failed":
            payload["error"] = terminal.error.model_dump(mode="json")
        elif terminal is not None and terminal.type in {
            "run.cancelled",
            "run.interrupted",
        }:
            payload["reason"] = terminal.reason
        return payload

    async def _workflow_invocation(
        self,
        parent_run_id: str,
        parent_tool_call_id: str,
    ) -> ToolInvocation:
        state = await self._runtime.run_state(parent_run_id)
        batch = state.open_batch
        if batch is None:
            raise LedgerError(f"run {parent_run_id} has no open workflow batch")
        invocation = next(
            (
                item
                for item in batch.invocations
                if item.tool_call_id == parent_tool_call_id
            ),
            None,
        )
        if invocation is None:
            raise LedgerError(
                f"unknown workflow tool call {parent_tool_call_id}"
                f" in {parent_run_id}"
            )
        if invocation.tool_name != "workflow":
            raise LedgerError(
                f"tool call {parent_tool_call_id} is"
                f" {invocation.tool_name}, not workflow"
            )
        if invocation.status not in {
            ToolInvocationStatus.WAITING_TOOL_RESULT,
            ToolInvocationStatus.SUCCEEDED,
            ToolInvocationStatus.FAILED,
        }:
            raise LedgerError(
                f"workflow tool call {parent_tool_call_id} is"
                f" {invocation.status.value}, not waiting or resolved"
            )
        return invocation

    def _snapshot(self, invocation: ToolInvocation) -> tuple[str, Any]:
        script = invocation.args.get("script")
        if not isinstance(script, str) or not script.strip():
            raise LedgerError("workflow script must be a non-empty string")
        if _utf8_size(script) > self._config.max_script_bytes:
            raise LedgerError("workflow script exceeds the host limit")
        args = invocation.args.get("args")
        args_json = _canonical_json(args)
        if _utf8_size(args_json) > self._config.max_args_bytes:
            raise LedgerError("workflow args exceed the host limit")
        return script, args

    @staticmethod
    def _workflow_id(parent_run_id: str, parent_tool_call_id: str) -> str:
        digest = hashlib.sha256(
            f"{parent_run_id}\0{parent_tool_call_id}".encode()
        ).hexdigest()
        return f"workflow_{digest[:32]}"

    @staticmethod
    def _agent_run_id(
        parent_run_id: str,
        parent_tool_call_id: str,
        call_key: str,
    ) -> str:
        return child_run_id_for(
            parent_run_id,
            parent_tool_call_id,
            call_key,
        )


__all__ = [
    "QuickJSWorkflowSandbox",
    "WorkflowConfig",
    "WorkflowSandboxError",
    "WorkflowSupervisor",
    "WorkflowToolProvider",
]

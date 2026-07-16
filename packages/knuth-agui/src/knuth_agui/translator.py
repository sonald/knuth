"""Translate Knuth ``RuntimeEvent`` values into AG-UI events.

The two event models line up almost one-to-one (see docs/decisions for the
mapping rationale), but AG-UI needs explicit lifecycle bracketing that Knuth's
stream leaves implicit: a streamed assistant message must be wrapped in
START/END, and a thinking region in THINKING_START/END. This translator is the
small state machine that adds those brackets.

Design choices:

* Live tool arguments are forwarded from transient ``model.tool_call.*``
  events. The durable ``tool.batch_planned`` event remains the canonical
  fallback for replay and providers that do not stream arguments.
* Exactly one terminal event is emitted, at ``run.invocation.ended``. Mid-run
  ``model.failed`` only closes open regions; the loop may still recover.
* Knuth's ``approval.requested`` is surfaced as an AG-UI CUSTOM event so a
  frontend can render a human-in-the-loop prompt. Approval resolution and
  resume stay separate control operations.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from uuid import uuid4

from knuth.core.events import (
    ApprovalRequested,
    ModelContentDelta,
    ModelCompleted,
    ModelReasoningCompleted,
    ModelReasoningDelta,
    ModelToolCallCompleted,
    ModelToolCallDelta,
    ModelToolCallStarted,
    RuntimeEvent,
    RunInvocationEnded,
    RunInvocationStarted,
    ToolBatchPlanned,
    ToolInvocationAwaitingExternalResult,
    ToolInvocationCompleted,
)
from knuth.core.types import RunStatus

from knuth_agui import events as ag

_AGUIHandler = Callable[..., list[ag.AGUIEvent]]


@dataclass
class _ToolCallProgress:
    tool_call_id: str | None = None
    name: str = ""
    arguments_json: str = ""
    emitted_arguments_chars: int = 0
    started: bool = False
    ended: bool = False


class AGUITranslator:
    def __init__(self, thread_id: str, run_id: str) -> None:
        self.thread_id = thread_id
        self.run_id = run_id
        self._text_message_id: str | None = None
        self._thinking_open = False
        self._tool_calls: dict[int, _ToolCallProgress] = {}
        self._streamed_tool_call_ids: set[str] = set()
        self._dispatch: dict[str, _AGUIHandler] = {
            "run.invocation.started": self._on_run_started,
            "run.invocation.ended": self._on_run_ended,
            "model.content.delta": self._on_content_delta,
            "model.completed": self._on_model_completed,
            "model.reasoning.delta": self._on_reasoning_delta,
            "model.reasoning.completed": self._on_reasoning_completed,
            "model.tool_call.started": self._on_tool_call_started,
            "model.tool_call.delta": self._on_tool_call_delta,
            "model.tool_call.completed": self._on_tool_call_completed,
            "tool.batch_planned": self._on_batch_planned,
            "tool.invocation_awaiting_external_result": (
                self._on_tool_awaiting_external_result
            ),
            "tool.invocation_completed": self._on_tool_completed,
            "approval.requested": self._on_approval_requested,
        }

    def translate(self, event: RuntimeEvent) -> list[ag.AGUIEvent]:
        handler = self._dispatch.get(event.type)
        return handler(event) if handler is not None else []

    # -- region bracketing -------------------------------------------------

    def _open_text(self) -> list[ag.AGUIEvent]:
        if self._text_message_id is not None:
            return []
        self._text_message_id = f"msg_{uuid4().hex}"
        return [ag.text_message_start(self._text_message_id)]

    def _close_text(self) -> list[ag.AGUIEvent]:
        if self._text_message_id is None:
            return []
        out = [ag.text_message_end(self._text_message_id)]
        self._text_message_id = None
        return out

    def _close_thinking(self) -> list[ag.AGUIEvent]:
        if not self._thinking_open:
            return []
        self._thinking_open = False
        return [ag.thinking_text_end(), ag.thinking_end()]

    def _close_open(self) -> list[ag.AGUIEvent]:
        return self._close_thinking() + self._close_text()

    def _tool_call(
        self, index: int, tool_call_id: str | None = None
    ) -> _ToolCallProgress:
        state = self._tool_calls.get(index)
        if state is None or state.ended:
            state = _ToolCallProgress()
            self._tool_calls[index] = state
        if tool_call_id is not None:
            state.tool_call_id = tool_call_id
        return state

    def _emit_tool_call(
        self, state: _ToolCallProgress, *, finish: bool = False
    ) -> list[ag.AGUIEvent]:
        if state.ended:
            return []
        out: list[ag.AGUIEvent] = []
        if (
            not state.started
            and state.tool_call_id is not None
            and state.name
            and (state.arguments_json or finish)
        ):
            out += self._close_open()
            out.append(ag.tool_call_start(state.tool_call_id, state.name))
            state.started = True
        if (
            state.started
            and state.emitted_arguments_chars < len(state.arguments_json)
        ):
            assert state.tool_call_id is not None
            out.append(
                ag.tool_call_args(
                    state.tool_call_id,
                    state.arguments_json[state.emitted_arguments_chars :],
                )
            )
            state.emitted_arguments_chars = len(state.arguments_json)
        if finish and state.started:
            assert state.tool_call_id is not None
            out.append(ag.tool_call_end(state.tool_call_id))
            state.ended = True
            self._streamed_tool_call_ids.add(state.tool_call_id)
        return out

    # -- handlers ----------------------------------------------------------

    def _on_run_started(self, _event: RunInvocationStarted) -> list[ag.AGUIEvent]:
        return [ag.run_started(self.thread_id, self.run_id)]

    def _on_content_delta(self, event: ModelContentDelta) -> list[ag.AGUIEvent]:
        out = self._close_thinking()
        out += self._open_text()
        assert self._text_message_id is not None
        out.append(ag.text_message_content(self._text_message_id, event.delta))
        return out

    def _on_reasoning_delta(self, event: ModelReasoningDelta) -> list[ag.AGUIEvent]:
        out = self._close_text()
        if not self._thinking_open:
            self._thinking_open = True
            out += [ag.thinking_start(), ag.thinking_text_start()]
        out.append(ag.thinking_text_content(event.delta))
        return out

    def _on_reasoning_completed(
        self, _event: ModelReasoningCompleted
    ) -> list[ag.AGUIEvent]:
        return self._close_thinking()

    def _on_model_completed(self, event: ModelCompleted) -> list[ag.AGUIEvent]:
        """Close streamed text, or synthesize it from the canonical outcome.

        Most providers emit content deltas first. A provider that only returns
        a final message — or a cursor reconnect that intentionally discarded
        stale deltas — still converges from the durable ``model.completed``.
        """
        out = self._close_thinking()
        if self._text_message_id is None and event.content:
            out += self._open_text()
            assert self._text_message_id is not None
            out.append(ag.text_message_content(self._text_message_id, event.content))
        out += self._close_text()
        return out

    def _on_tool_call_started(
        self, event: ModelToolCallStarted
    ) -> list[ag.AGUIEvent]:
        self._tool_call(event.index, event.tool_call_id)
        return []

    def _on_tool_call_delta(self, event: ModelToolCallDelta) -> list[ag.AGUIEvent]:
        state = self._tool_call(event.index, event.tool_call_id)
        if event.name_delta:
            state.name += event.name_delta
        if event.arguments_json_delta:
            state.arguments_json += event.arguments_json_delta
        return self._emit_tool_call(state)

    def _on_tool_call_completed(
        self, event: ModelToolCallCompleted
    ) -> list[ag.AGUIEvent]:
        call = event.tool_call
        state = self._tool_call(call.index, call.effective_id)
        state.name = call.name
        if not state.arguments_json:
            state.arguments_json = call.arguments_as_json()
        return self._emit_tool_call(state, finish=True)

    def _on_batch_planned(self, event: ToolBatchPlanned) -> list[ag.AGUIEvent]:
        out = self._close_open()
        for call in event.calls:
            if call.tool_call_id in self._streamed_tool_call_ids:
                continue
            state = self._tool_calls.get(call.index)
            if state is not None and state.started and not state.ended:
                state.tool_call_id = call.tool_call_id
                state.name = call.name
                canonical_args = json.dumps(call.args, ensure_ascii=False)
                if canonical_args.startswith(state.arguments_json):
                    state.arguments_json = canonical_args
                out += self._emit_tool_call(state, finish=True)
                continue
            out.append(ag.tool_call_start(call.tool_call_id, call.name))
            out.append(
                ag.tool_call_args(call.tool_call_id, json.dumps(call.args, ensure_ascii=False))
            )
            out.append(ag.tool_call_end(call.tool_call_id))
        return out

    def _on_tool_completed(self, event: ToolInvocationCompleted) -> list[ag.AGUIEvent]:
        content = event.observation
        if event.outcome == "denied":
            content = content or "Tool call denied."
        return [
            ag.tool_call_result(
                message_id=f"msg_{uuid4().hex}",
                tool_call_id=event.tool_call_id,
                content=str(content),
            )
        ]

    def _on_tool_awaiting_external_result(
        self, event: ToolInvocationAwaitingExternalResult
    ) -> list[ag.AGUIEvent]:
        return [
            ag.custom(
                "knuth.tool_result_required",
                {
                    "runId": self.run_id,
                    "threadId": self.thread_id,
                    "toolCallId": event.tool_call_id,
                    "toolName": event.tool_name,
                    "args": event.args,
                },
            )
        ]

    def _on_approval_requested(self, event: ApprovalRequested) -> list[ag.AGUIEvent]:
        return [
            ag.custom(
                "knuth.approval_requested",
                {
                    "approvalId": event.approval_id,
                    "toolCallId": event.tool_call_id,
                    "title": event.title,
                    "reason": event.reason,
                    "risk": event.risk,
                    "preview": event.approval_preview,
                },
            )
        ]

    def _on_run_ended(self, event: RunInvocationEnded) -> list[ag.AGUIEvent]:
        out = self._close_open()
        status = event.status
        if event.error is not None or status == RunStatus.FAILED:
            message = event.error.message if event.error is not None else "run failed"
            code = event.error.code if event.error is not None else None
            out.append(ag.run_error(message, code))
        else:
            out.append(ag.run_finished(self.thread_id, self.run_id))
        return out

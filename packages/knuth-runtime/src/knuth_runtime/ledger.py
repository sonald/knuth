from __future__ import annotations

import functools
import sqlite3
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

import anyio
from pydantic import BaseModel

from knuth.core.events import (
    DurableRuntimeEventDraft,
    StoredRuntimeEvent,
    ledger_message_id,
    parse_stored_runtime_event_json,
    rewrite_id_for_begin_seq,
    rewrite_message_id,
    store_runtime_event,
)
from knuth.core.invocations import (
    Approval,
    ApprovalStatus,
    ToolCallDecision,
    ToolInvocation,
    ToolInvocationStatus,
    args_hash_for,
)
from knuth.core.runs import AgentRun, child_run_id_for
from knuth.core.runtime_events import (
    ApprovalRequestedDraft,
    ApprovalResolvedDraft,
    CheckpointTapeMessage,
    ConversationNoticeDraft,
    MessageProjectionCheckpointDraft,
    MessageRewriteAnchor,
    MessageRewriteAnchorDraft,
    MessageRewriteMessageDraft,
    ModelAbortedDraft,
    ModelCompletedDraft,
    ModelFailedDraft,
    RunCancelledDraft,
    RunCreatedDraft,
    RunFailedDraft,
    RunInterruptedDraft,
    RunPausedDraft,
    RunResumedDraft,
    RunSucceededDraft,
    StepStartedDraft,
    InsertPosition,
    ToolBatchClosedDraft,
    ToolBatchPlannedDraft,
    ToolInvocationAwaitingExternalResultDraft,
    ToolInvocationCompletedDraft,
    ToolInvocationMarkedUnknownDraft,
    ToolInvocationStartedDraft,
    ToolProposedDraft,
    UserMessageDraft,
    VerificationFailedDraft,
)
from knuth.core.messages import InferenceMessage, InferenceRole
from knuth.core.types import RunStatus

type SQLiteParam = str | int | float | bytes | None


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


class LedgerError(RuntimeError):
    """An event append violated an aggregate invariant."""


class EventRedactor(Protocol):
    """Redaction seam applied before append; the log is append-only, so
    plaintext that reaches it can never be unwritten."""

    def redact_event(self, draft: DurableRuntimeEventDraft) -> DurableRuntimeEventDraft:
        ...


@dataclass(frozen=True)
class OpenToolBatch:
    batch_id: str
    step_id: str
    invocations: tuple[ToolInvocation, ...]

    def by_status(self, *statuses: ToolInvocationStatus) -> tuple[ToolInvocation, ...]:
        wanted = set(statuses)
        return tuple(inv for inv in self.invocations if inv.status in wanted)


@dataclass(frozen=True)
class RunLedgerState:
    run: AgentRun
    open_batch: OpenToolBatch | None
    pending_approvals: tuple[Approval, ...]


@dataclass(frozen=True)
class RefoldStats:
    runs: int
    events: int


@dataclass(frozen=True)
class EventPage:
    """A stable page over one run's durable event stream.

    ``through_seq`` is the watermark captured by the first page. Callers must
    pass it back unchanged while paging so a live run cannot make history
    replay chase a moving tail. The sequence methods preserve the existing
    ergonomic ``for event in await runtime.events(...)`` read path while the
    cursor metadata remains explicit.
    """

    events: tuple[StoredRuntimeEvent, ...]
    last_seq: int
    has_more: bool
    through_seq: int

    def __iter__(self):
        return iter(self.events)

    def __len__(self) -> int:
        return len(self.events)

    def __getitem__(
        self, index: int | slice
    ) -> StoredRuntimeEvent | tuple[StoredRuntimeEvent, ...]:
        return self.events[index]


@dataclass(frozen=True)
class MessageProjectionCheckpointRecord:
    """Narrow read view returned by the projection-checkpoint query.

    Exposes only the bits the loader needs to build an initial tape — seq for
    audit/log, through_seq to compute the tail event window, and the captured
    model-visible messages. The full envelope (run_id, id, created_at) stays
    inside the ledger; consumers should not depend on durable event identity.
    """

    seq: int
    through_seq: int
    messages: tuple[CheckpointTapeMessage, ...]


class RunLedger(Protocol):
    async def create_run(
        self,
        query: str,
        run_id: str | None = None,
        *,
        parent_run_id: str | None = None,
        parent_tool_call_id: str | None = None,
        child_key: str | None = None,
        max_turns: int = 32,
        agent_definition_digest: str | None = None,
        policy_cap_digest: str | None = None,
    ) -> AgentRun:
        ...

    async def apply(
        self, run_id: str, draft: DurableRuntimeEventDraft
    ) -> StoredRuntimeEvent:
        ...

    async def apply_many(
        self, run_id: str, drafts: Iterable[DurableRuntimeEventDraft]
    ) -> list[StoredRuntimeEvent]:
        ...

    async def get_run(self, run_id: str) -> AgentRun:
        ...

    async def list_runs(
        self, limit: int = 20, status: RunStatus | None = None
    ) -> list[AgentRun]:
        ...

    async def list_root_runs(self, limit: int = 20) -> list[AgentRun]:
        ...

    async def list_child_runs(
        self,
        parent_run_id: str,
        *,
        limit: int = 100,
    ) -> list[AgentRun]:
        ...

    async def list_events(
        self,
        run_id: str,
        after_seq: int | None = None,
        *,
        through_seq: int | None = None,
        limit: int | None = None,
    ) -> list[StoredRuntimeEvent]:
        ...

    async def event_page(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        through_seq: int | None = None,
        limit: int = 200,
    ) -> EventPage:
        ...

    async def list_message_projection_events(
        self,
        run_id: str,
        *,
        after_seq: int | None = None,
        through_seq: int | None = None,
    ) -> list[StoredRuntimeEvent]:
        """Tail-fold window for ``MessageTape`` reconstruction.

        Always excludes ``message.projection_checkpoint`` events: the tape fold
        ignores them by contract, and the loader uses
        :meth:`latest_message_projection_checkpoint` for the baseline instead.
        """
        ...

    async def latest_message_projection_checkpoint(
        self,
        run_id: str,
        *,
        before_seq: int | None = None,
    ) -> MessageProjectionCheckpointRecord | None:
        """Return the newest usable checkpoint, or ``None``.

        ``before_seq`` lets the loader walk older candidates if the newest one
        was rejected by validation. Implementations may scan in any order so
        long as they honor the ``seq < before_seq`` filter when set.
        """
        ...

    async def run_state(self, run_id: str) -> RunLedgerState:
        ...

    async def pending_approvals(self, run_id: str | None = None) -> list[Approval]:
        ...

    async def get_approval(self, approval_id: str) -> Approval:
        ...

    async def get_invocation(self, tool_call_id: str) -> ToolInvocation:
        ...

    async def refold(self) -> RefoldStats:
        ...


_ACTIVE_STATUSES = frozenset({RunStatus.CREATED, RunStatus.RUNNING})
_FINISHED_STATUSES = frozenset(
    {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}
)

# The single definition of which durable statuses ``RuntimeControl.resume()``
# may re-enter. ``RUNNING`` is deliberately excluded: a live RUNNING run is the
# target of live attach or explicit recovery, not of ``resume`` (a fresh
# process cannot prove no other process is still driving it). ``INTERRUPTED`` is
# excluded because its active work was abandoned and must not replay; it
# continues only through new user input via ``continue_run``.
RESUMABLE_STATUSES = frozenset(
    {
        RunStatus.WAITING_APPROVAL,
        RunStatus.WAITING_TOOL_RESULT,
        RunStatus.PAUSED,
    }
)

SQLITE_LEDGER_SCHEMA_VERSION = 3
_BREAKING_SCHEMA_MESSAGE = (
    "breaking ledger schema: remove the legacy database or use a new one"
)


@dataclass
class _RewriteRecord:
    rewrite_id: str
    operation: str
    suppresses: tuple[str, ...]
    message_ids: tuple[str, ...] = ()
    position: InsertPosition | None = None


@dataclass
class _RewriteValidationState:
    rewrites: dict[str, _RewriteRecord] = field(default_factory=dict)
    open_rewrites: dict[str, MessageRewriteAnchor] = field(default_factory=dict)
    open_message_ids: dict[str, tuple[str, ...]] = field(default_factory=dict)
    message_ids: set[str] = field(default_factory=set)
    projected_messages: dict[str, InferenceMessage] = field(default_factory=dict)
    projected_order: tuple[str, ...] = ()
    suppressed_ids: set[str] = field(default_factory=set)


@dataclass
class _AggregateView:
    """Everything the reducer needs to validate one append, loaded in-transaction."""

    run: AgentRun | None
    invocations: dict[str, ToolInvocation] = field(default_factory=dict)
    approvals: dict[str, Approval] = field(default_factory=dict)
    last_model_tool_call_ids: tuple[str, ...] = ()
    message_rewrites: _RewriteValidationState = field(
        default_factory=_RewriteValidationState
    )


@dataclass
class _Mutations:
    run: AgentRun
    invocations: list[ToolInvocation] = field(default_factory=list)
    approvals: list[Approval] = field(default_factory=list)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise LedgerError(message)


def _event_message_id(event: StoredRuntimeEvent) -> str | None:
    if event.type in {
        "user.message",
        "model.completed",
        "tool.invocation_completed",
        "conversation.notice",
        "verification.failed",
    }:
        return ledger_message_id(event.seq)
    return None


def _event_message(event: StoredRuntimeEvent) -> InferenceMessage | None:
    if event.type == "user.message":
        return InferenceMessage(role=InferenceRole.USER, content=event.content)
    if event.type == "model.completed":
        return InferenceMessage(
            role=InferenceRole.ASSISTANT,
            content=event.content,
            tool_calls=list(event.tool_calls),
        )
    if event.type == "tool.invocation_completed":
        return InferenceMessage(
            role=InferenceRole.TOOL_RESULT,
            tool_call_id=event.tool_call_id,
            tool_name=event.tool_name,
            content=event.observation or "",
        )
    if event.type == "conversation.notice":
        return InferenceMessage(role=InferenceRole.USER, content=event.content)
    if event.type == "verification.failed":
        return InferenceMessage(role=InferenceRole.USER, content=event.feedback)
    return None


def _projected_ids_after_rewrites(
    base_order: list[str],
    records: list[_RewriteRecord],
) -> tuple[str, ...]:
    order = list(base_order)
    suppressed: set[str] = set()
    for record in records:
        if record.operation == "replace":
            indexes = [order.index(message_id) for message_id in record.suppresses]
            insert_at = min(indexes)
            suppressed.update(record.suppresses)
            order[insert_at:insert_at] = list(record.message_ids)
        else:
            insert_at = _rewrite_insert_index(order, record.position)
            order[insert_at:insert_at] = list(record.message_ids)
    return tuple(message_id for message_id in order if message_id not in suppressed)


def _rewrite_insert_index(order: list[str], position: InsertPosition | None) -> int:
    if position is None:
        return len(order)
    if position.target_id in order:
        index = order.index(position.target_id)
        return index if position.kind == "before" else index + 1
    return len(order)


def _fold_message_rewrite_state(
    events: Iterable[StoredRuntimeEvent],
) -> _RewriteValidationState:
    state = _RewriteValidationState()
    base_order: list[str] = []
    records: list[_RewriteRecord] = []
    pending_messages: dict[str, list[str]] = {}
    for event in events:
        message_id = _event_message_id(event)
        if message_id is not None:
            state.message_ids.add(message_id)
            base_order.append(message_id)
            message = _event_message(event)
            if message is not None:
                state.projected_messages[message_id] = message
        elif event.type == "message.rewrite_anchor":
            if event.kind == "begin":
                state.open_rewrites[event.rewrite_id] = event
                pending_messages[event.rewrite_id] = []
            else:
                begin = state.open_rewrites.pop(event.rewrite_id, None)
                if begin is None:
                    continue
                message_ids = tuple(pending_messages.pop(event.rewrite_id, []))
                record = _RewriteRecord(
                    rewrite_id=event.rewrite_id,
                    operation=begin.operation,
                    suppresses=tuple(begin.suppresses),
                    message_ids=message_ids,
                    position=begin.position,
                )
                state.rewrites[event.rewrite_id] = record
                state.suppressed_ids.update(record.suppresses)
                records.append(record)
                state.open_message_ids.pop(event.rewrite_id, None)
        elif event.type == "message.rewrite_message":
            state.message_ids.add(event.message_id)
            state.projected_messages[event.message_id] = event.message
            pending_messages.setdefault(event.rewrite_id, []).append(event.message_id)
            state.open_message_ids[event.rewrite_id] = tuple(
                pending_messages[event.rewrite_id]
            )
    state.projected_order = _projected_ids_after_rewrites(base_order, records)
    return state


def _validate_rewrite_draft_batch(drafts: list[DurableRuntimeEventDraft]) -> None:
    index = 0
    while index < len(drafts):
        draft = drafts[index]
        if not isinstance(draft, MessageRewriteAnchorDraft | MessageRewriteMessageDraft):
            index += 1
            continue
        _require(
            isinstance(draft, MessageRewriteAnchorDraft) and draft.kind == "begin",
            "message rewrite block must start with a begin anchor",
        )
        begin = draft
        cursor = index + 1
        while cursor < len(drafts) and isinstance(
            drafts[cursor], MessageRewriteMessageDraft
        ):
            cursor += 1
        _require(
            cursor < len(drafts)
            and isinstance(drafts[cursor], MessageRewriteAnchorDraft)
            and drafts[cursor].kind == "end",
            "message rewrite block requires a closing end anchor",
        )
        end = drafts[cursor]
        _require(
            begin.middleware == end.middleware,
            "message rewrite block middleware mismatch",
        )
        _require(
            begin.operation == end.operation,
            "message rewrite block operation mismatch",
        )
        index = cursor + 1


def _validate_rewrite_targets_against_start_projection(
    drafts: list[DurableRuntimeEventDraft],
    rewrites: _RewriteValidationState,
) -> None:
    projected_ids = set(rewrites.projected_order)
    replace_targets: set[str] = set()
    index = 0
    while index < len(drafts):
        draft = drafts[index]
        if not isinstance(draft, MessageRewriteAnchorDraft | MessageRewriteMessageDraft):
            index += 1
            continue
        begin = draft
        _require(
            isinstance(begin, MessageRewriteAnchorDraft) and begin.kind == "begin",
            "message rewrite block must start with a begin anchor",
        )
        cursor = index + 1
        while cursor < len(drafts) and isinstance(
            drafts[cursor], MessageRewriteMessageDraft
        ):
            cursor += 1

        if begin.operation == "replace":
            _require(bool(begin.suppresses), "replace rewrite requires suppresses")
            _require(
                len(set(begin.suppresses)) == len(begin.suppresses),
                "replace rewrite target ids must be unique",
            )
            missing = [
                target_id
                for target_id in begin.suppresses
                if target_id not in projected_ids
            ]
            _require(
                not missing,
                "replace target must be present in transaction-start projection: "
                + ", ".join(missing),
            )
            overlap = replace_targets & set(begin.suppresses)
            _require(
                not overlap,
                "replace rewrite target overlaps another rewrite in batch: "
                + ", ".join(sorted(overlap)),
            )
            replace_targets.update(begin.suppresses)
        elif begin.position is not None:
            target_id = begin.position.target_id
            _require(
                target_id in projected_ids,
                "insert target must be present in transaction-start projection: "
                + target_id,
            )
        index = cursor + 1


@dataclass
class _ReduceContext:
    """One append being validated: the aggregate view plus the mutations the
    reducer folds its changes into (``mutations.run`` is the run copy)."""

    view: _AggregateView
    mutations: _Mutations
    run_id: str
    seq: int
    now: str

    @property
    def run(self) -> AgentRun:
        return self.mutations.run

    def invocation(self, tool_call_id: str) -> ToolInvocation:
        invocation = self.view.invocations.get(tool_call_id)
        if invocation is None:
            raise LedgerError(f"unknown tool invocation: {tool_call_id}")
        return invocation


_Reducer = Callable[[_ReduceContext, Any], _Mutations]
_REDUCERS: dict[type[DurableRuntimeEventDraft], _Reducer] = {}


def _reduces(
    *draft_classes: type[DurableRuntimeEventDraft],
) -> Callable[[_Reducer], _Reducer]:
    def register(fn: _Reducer) -> _Reducer:
        for draft_cls in draft_classes:
            _REDUCERS[draft_cls] = fn
        return fn

    return register


def reduce_run_event(
    view: _AggregateView,
    draft: DurableRuntimeEventDraft,
    *,
    run_id: str,
    seq: int,
    now: str,
) -> _Mutations:
    """The aggregate: validates invariants and folds the event into projections.

    Each event type has its own reducer registered in ``_REDUCERS``. A raised
    ``LedgerError`` means the caller must not persist anything.
    """
    if isinstance(draft, RunCreatedDraft):
        _require(view.run is None, f"run already exists: {run_id}")
        has_parent_run = draft.parent_run_id is not None
        has_parent_call = draft.parent_tool_call_id is not None
        _require(
            has_parent_run == has_parent_call,
            "child run provenance requires both parent_run_id and parent_tool_call_id",
        )
        _require(
            draft.child_key is None or has_parent_run,
            "child_key requires parent run provenance",
        )
        _require(
            draft.child_key is None or bool(draft.child_key),
            "child_key must be non-empty when provided",
        )
        _require(
            (draft.agent_definition_digest is None)
            == (draft.policy_cap_digest is None),
            "run definition and policy cap digests must be provided together",
        )
        if has_parent_run:
            assert draft.parent_run_id is not None
            assert draft.parent_tool_call_id is not None
            _require(
                run_id
                == child_run_id_for(
                    draft.parent_run_id,
                    draft.parent_tool_call_id,
                    draft.child_key,
                ),
                "run id does not match the deterministic child run id",
            )
        return _Mutations(
            run=AgentRun(
                id=run_id,
                query=draft.query,
                status=RunStatus.CREATED,
                created_at=now,
                updated_at=now,
                max_turns=draft.max_turns,
                parent_run_id=draft.parent_run_id,
                parent_tool_call_id=draft.parent_tool_call_id,
                child_key=draft.child_key,
                agent_definition_digest=draft.agent_definition_digest,
                policy_cap_digest=draft.policy_cap_digest,
                last_seq=seq,
            )
        )

    if view.run is None:
        raise LedgerError(f"unknown run: {run_id}")
    # MRO lookup so stored events (draft subclasses) replay through the same
    # reducers during refold.
    reducer = next(
        (_REDUCERS[cls] for cls in type(draft).__mro__ if cls in _REDUCERS), None
    )
    if reducer is None:
        raise LedgerError(f"unsupported event type: {draft.type}")
    ctx = _ReduceContext(
        view=view,
        mutations=_Mutations(
            run=view.run.model_copy(update={"updated_at": now, "last_seq": seq})
        ),
        run_id=run_id,
        seq=seq,
        now=now,
    )
    return reducer(ctx, draft)


@_reduces(UserMessageDraft)
def _reduce_user_message(ctx: _ReduceContext, draft: UserMessageDraft) -> _Mutations:
    _require(
        ctx.run.status
        in {RunStatus.CREATED, RunStatus.SUCCEEDED, RunStatus.INTERRUPTED},
        "user.message requires a created, succeeded, or interrupted run, "
        f"got {ctx.run.status}",
    )
    return ctx.mutations


@_reduces(RunResumedDraft)
def _reduce_run_resumed(ctx: _ReduceContext, draft: RunResumedDraft) -> _Mutations:
    _require(
        ctx.run.status
        in {
            RunStatus.RUNNING,
            RunStatus.WAITING_APPROVAL,
            RunStatus.WAITING_TOOL_RESULT,
            RunStatus.PAUSED,
            RunStatus.SUCCEEDED,
            RunStatus.INTERRUPTED,
        },
        f"run.resumed not allowed from status {ctx.run.status}",
    )
    pending = [
        approval
        for approval in ctx.view.approvals.values()
        if approval.status == ApprovalStatus.PENDING
    ]
    _require(
        not pending,
        "pending approvals must be resolved before resuming: "
        + ", ".join(approval.id for approval in pending),
    )
    waiting_results = [
        invocation
        for invocation in ctx.view.invocations.values()
        if invocation.status == ToolInvocationStatus.WAITING_TOOL_RESULT
    ]
    _require(
        not waiting_results,
        "waiting tool results must be submitted before resuming: "
        + ", ".join(invocation.tool_call_id for invocation in waiting_results),
    )
    ctx.run.status = RunStatus.RUNNING
    return ctx.mutations


@_reduces(RunPausedDraft)
def _reduce_run_paused(ctx: _ReduceContext, draft: RunPausedDraft) -> _Mutations:
    _require(
        ctx.run.status in _ACTIVE_STATUSES,
        f"run.paused requires an active run, got {ctx.run.status}",
    )
    ctx.run.status = RunStatus.PAUSED
    return ctx.mutations


@_reduces(RunInterruptedDraft)
def _reduce_run_interrupted(
    ctx: _ReduceContext, draft: RunInterruptedDraft
) -> _Mutations:
    # An interrupt only abandons *active* work. Waiting and terminal statuses
    # are handled by their own local exit (approval/result wait) or are already
    # done; folding an interrupt onto them would forge an abandonment.
    _require(
        ctx.run.status in _ACTIVE_STATUSES,
        f"run.interrupted requires an active run, got {ctx.run.status}",
    )
    # The tool-batch interrupt collapse must close the batch (every invocation
    # observed) before this fact lands, so the durable conversation never holds
    # an assistant tool_use with no matching observation.
    _require(
        ctx.run.open_batch_id is None,
        "run.interrupted requires no open tool batch; close it first",
    )
    ctx.run.status = RunStatus.INTERRUPTED
    return ctx.mutations


@_reduces(ConversationNoticeDraft)
def _reduce_conversation_notice(
    ctx: _ReduceContext, draft: ConversationNoticeDraft
) -> _Mutations:
    # The notice projects as a user-role message, so it may only sit at a valid
    # conversation boundary: never between an assistant tool_use and its missing
    # tool_result. An open batch means observations are still pending.
    _require(
        ctx.run.open_batch_id is None,
        "conversation.notice requires no open tool batch",
    )
    # A synthetic notice records a runtime fact for the next model call; it does
    # not move run status.
    return ctx.mutations


@_reduces(RunCancelledDraft)
def _reduce_run_cancelled(ctx: _ReduceContext, draft: RunCancelledDraft) -> _Mutations:
    _require(
        ctx.run.status not in _FINISHED_STATUSES,
        f"run.cancelled not allowed from status {ctx.run.status}",
    )
    ctx.run.status = RunStatus.CANCELLED
    return ctx.mutations


@_reduces(RunFailedDraft)
def _reduce_run_failed(ctx: _ReduceContext, draft: RunFailedDraft) -> _Mutations:
    _require(
        ctx.run.status not in _FINISHED_STATUSES,
        f"run.failed not allowed from status {ctx.run.status}",
    )
    ctx.run.status = RunStatus.FAILED
    return ctx.mutations


@_reduces(RunSucceededDraft)
def _reduce_run_succeeded(ctx: _ReduceContext, draft: RunSucceededDraft) -> _Mutations:
    _require(
        ctx.run.status == RunStatus.RUNNING,
        f"run.succeeded requires a running run, got {ctx.run.status}",
    )
    _require(ctx.run.open_batch_id is None, "run.succeeded requires no open tool batch")
    ctx.run.status = RunStatus.SUCCEEDED
    return ctx.mutations


@_reduces(StepStartedDraft)
def _reduce_step_started(ctx: _ReduceContext, draft: StepStartedDraft) -> _Mutations:
    _require(
        ctx.run.status in _ACTIVE_STATUSES,
        f"step.started requires an active run, got {ctx.run.status}",
    )
    _require(ctx.run.open_batch_id is None, "step.started requires no open tool batch")
    _require(
        draft.index == ctx.run.steps + 1,
        f"step index {draft.index} does not follow step count {ctx.run.steps}",
    )
    ctx.run.status = RunStatus.RUNNING
    ctx.run.steps += 1
    ctx.run.current_step_id = draft.step_id
    return ctx.mutations


@_reduces(ModelCompletedDraft)
def _reduce_model_completed(
    ctx: _ReduceContext, draft: ModelCompletedDraft
) -> _Mutations:
    _require(
        ctx.run.status == RunStatus.RUNNING, "model.completed requires a running run"
    )
    _require(
        draft.step_id == ctx.run.current_step_id,
        f"model.completed step {draft.step_id} is not the current step",
    )
    # A model turn that reached completion is the unit ``max_turns`` budgets;
    # attempts abandoned by an interrupt never get here, so they cost nothing.
    ctx.run.committed_turns += 1
    return ctx.mutations


@_reduces(ModelFailedDraft, ModelAbortedDraft)
def _reduce_model_outcome_noted(
    ctx: _ReduceContext, draft: ModelFailedDraft | ModelAbortedDraft
) -> _Mutations:
    return ctx.mutations

@_reduces(ToolBatchPlannedDraft)
def _reduce_tool_batch_planned(
    ctx: _ReduceContext, draft: ToolBatchPlannedDraft
) -> _Mutations:
    _require(
        ctx.run.status == RunStatus.RUNNING,
        "tool.batch_planned requires a running run",
    )
    _require(ctx.run.open_batch_id is None, "another tool batch is already open")
    _require(
        draft.step_id == ctx.run.current_step_id,
        f"tool.batch_planned step {draft.step_id} is not the current step",
    )
    _require(bool(draft.calls), "tool.batch_planned requires at least one call")
    planned_ids = {call.tool_call_id for call in draft.calls}
    _require(
        planned_ids == set(ctx.view.last_model_tool_call_ids),
        "planned calls do not match the latest model.completed tool calls",
    )
    for call in draft.calls:
        _require(
            call.args_hash == args_hash_for(call.args),
            f"args_hash mismatch for planned call {call.tool_call_id}",
        )
        ctx.mutations.invocations.append(
            ToolInvocation(
                tool_call_id=call.tool_call_id,
                run_id=ctx.run_id,
                batch_id=draft.batch_id,
                step_id=draft.step_id,
                index=call.index,
                tool_name=call.name,
                args=call.args,
                args_hash=call.args_hash,
                binding_digest=call.binding_digest,
                status=ToolInvocationStatus.PROPOSED,
                last_event_seq=ctx.seq,
            )
        )
    ctx.run.open_batch_id = draft.batch_id
    return ctx.mutations


@_reduces(ToolProposedDraft)
def _reduce_tool_proposed(ctx: _ReduceContext, draft: ToolProposedDraft) -> _Mutations:
    invocation = ctx.invocation(draft.tool_call_id)
    _require(
        invocation.batch_id == ctx.run.open_batch_id,
        "tool.proposed must target the open batch",
    )
    _require(
        invocation.status == ToolInvocationStatus.PROPOSED,
        f"tool.proposed requires status proposed, got {invocation.status}",
    )
    if draft.binding_digest is not None:
        _require(
            draft.binding_digest == invocation.binding_digest,
            "tool.proposed binding_digest does not match the frozen invocation",
        )
    status_by_decision = {
        ToolCallDecision.ALLOWED: ToolInvocationStatus.APPROVED,
        ToolCallDecision.REQUIRES_APPROVAL: ToolInvocationStatus.AWAITING_APPROVAL,
        ToolCallDecision.DENIED: ToolInvocationStatus.DENIED,
    }
    updates: dict[str, Any] = {
        "status": status_by_decision[draft.decision],
        "effect": draft.effect,
        "risk": draft.risk,
        "policy_digest": draft.policy_digest,
        "last_event_seq": ctx.seq,
    }
    if draft.decision == ToolCallDecision.DENIED:
        updates["denied_observation"] = (
            draft.error.message if draft.error else draft.decision_reason
        )
    ctx.mutations.invocations.append(invocation.model_copy(update=updates))
    return ctx.mutations


@_reduces(ApprovalRequestedDraft)
def _reduce_approval_requested(
    ctx: _ReduceContext, draft: ApprovalRequestedDraft
) -> _Mutations:
    invocation = ctx.invocation(draft.tool_call_id)
    _require(
        invocation.status == ToolInvocationStatus.AWAITING_APPROVAL,
        f"approval.requested requires awaiting_approval, got {invocation.status}",
    )
    _require(
        draft.args_hash == invocation.args_hash,
        "approval args_hash does not match the frozen invocation args",
    )
    existing = ctx.view.approvals.get(draft.approval_id)
    _require(
        existing is None or existing.status != ApprovalStatus.PENDING,
        f"approval already pending: {draft.approval_id}",
    )
    ctx.mutations.approvals.append(
        Approval(
            id=draft.approval_id,
            run_id=ctx.run_id,
            tool_call_id=draft.tool_call_id,
            args_hash=draft.args_hash,
            status=ApprovalStatus.PENDING,
            title=draft.title,
            reason=draft.reason,
            risk=draft.risk,
            approval_preview=draft.approval_preview,
            created_at=ctx.now,
        )
    )
    ctx.mutations.invocations.append(
        invocation.model_copy(
            update={"approval_id": draft.approval_id, "last_event_seq": ctx.seq}
        )
    )
    ctx.run.status = RunStatus.WAITING_APPROVAL
    return ctx.mutations


@_reduces(ApprovalResolvedDraft)
def _reduce_approval_resolved(
    ctx: _ReduceContext, draft: ApprovalResolvedDraft
) -> _Mutations:
    approval = ctx.view.approvals.get(draft.approval_id)
    if approval is None:
        raise LedgerError(f"unknown approval: {draft.approval_id}")
    _require(
        approval.status == ApprovalStatus.PENDING,
        f"approval already resolved: {draft.approval_id}",
    )
    approved = draft.resolution == "approved"
    ctx.mutations.approvals.append(
        approval.model_copy(
            update={
                "status": ApprovalStatus.APPROVED if approved else ApprovalStatus.DENIED,
                "resolved_at": ctx.now,
                "resolved_by": draft.resolved_by,
            }
        )
    )
    invocation = ctx.invocation(approval.tool_call_id)
    _require(
        invocation.status == ToolInvocationStatus.AWAITING_APPROVAL,
        f"approval target is not awaiting approval: {invocation.status}",
    )
    updates: dict[str, Any] = {"last_event_seq": ctx.seq}
    if approved:
        updates["status"] = ToolInvocationStatus.APPROVED
    else:
        updates["status"] = ToolInvocationStatus.DENIED
        updates["denied_observation"] = "denied by user"
    ctx.mutations.invocations.append(invocation.model_copy(update=updates))
    return ctx.mutations


@_reduces(ToolInvocationStartedDraft)
def _reduce_tool_invocation_started(
    ctx: _ReduceContext, draft: ToolInvocationStartedDraft
) -> _Mutations:
    _require(
        ctx.run.status == RunStatus.RUNNING,
        "tool.invocation_started requires a running run",
    )
    invocation = ctx.invocation(draft.tool_call_id)
    _require(
        invocation.status == ToolInvocationStatus.APPROVED,
        f"tool.invocation_started requires approved, got {invocation.status}",
    )
    _require(
        draft.attempt == invocation.attempt + 1,
        f"attempt {draft.attempt} does not follow attempt {invocation.attempt}",
    )
    ctx.mutations.invocations.append(
        invocation.model_copy(
            update={
                "status": ToolInvocationStatus.RUNNING,
                "attempt": invocation.attempt + 1,
                "last_event_seq": ctx.seq,
            }
        )
    )
    return ctx.mutations


@_reduces(ToolInvocationAwaitingExternalResultDraft)
def _reduce_tool_invocation_awaiting_external_result(
    ctx: _ReduceContext, draft: ToolInvocationAwaitingExternalResultDraft
) -> _Mutations:
    _require(
        ctx.run.status in {RunStatus.RUNNING, RunStatus.WAITING_TOOL_RESULT},
        "tool.invocation_awaiting_external_result requires a running or waiting run",
    )
    invocation = ctx.invocation(draft.tool_call_id)
    _require(
        invocation.status == ToolInvocationStatus.APPROVED,
        "tool.invocation_awaiting_external_result requires an approved invocation",
    )
    _require(
        invocation.tool_name == draft.tool_name,
        "tool.invocation_awaiting_external_result tool_name mismatch",
    )
    _require(
        invocation.args == draft.args,
        "tool.invocation_awaiting_external_result args mismatch",
    )
    ctx.mutations.invocations.append(
        invocation.model_copy(
            update={
                "status": ToolInvocationStatus.WAITING_TOOL_RESULT,
                "last_event_seq": ctx.seq,
            }
        )
    )
    ctx.run.status = RunStatus.WAITING_TOOL_RESULT
    return ctx.mutations


@_reduces(ToolInvocationCompletedDraft)
def _reduce_tool_invocation_completed(
    ctx: _ReduceContext, draft: ToolInvocationCompletedDraft
) -> _Mutations:
    invocation = ctx.invocation(draft.tool_call_id)
    if draft.outcome == "denied":
        policy_changed = (
            invocation.status == ToolInvocationStatus.APPROVED
            and draft.tool_status == "policy_changed"
        )
        if policy_changed:
            _require(
                bool(
                    draft.policy_decision_source
                    and draft.policy_reason
                    and draft.policy_digest
                ),
                "policy_changed denial requires current policy audit facts",
            )
        _require(
            (
                invocation.status == ToolInvocationStatus.DENIED
                or policy_changed
            )
            and not invocation.observation_recorded,
            "denied completion requires an unobserved denied invocation or an"
            " approved invocation blocked by a changed policy",
        )
        new_status = ToolInvocationStatus.DENIED
    elif draft.outcome == "interrupted":
        # An interrupted observation closes either the active invocation that
        # cooperatively stopped or an unstarted one abandoned because the user
        # stopped the whole turn. Either way it must still lack an observation.
        _require(
            invocation.status
            in {
                ToolInvocationStatus.PROPOSED,
                ToolInvocationStatus.AWAITING_APPROVAL,
                ToolInvocationStatus.APPROVED,
                ToolInvocationStatus.RUNNING,
            }
            and not invocation.observation_recorded,
            "tool.invocation_completed(interrupted) requires an unobserved "
            f"proposed/approved/running invocation, got {invocation.status}",
        )
        _require(
            bool(draft.observation),
            "interrupted tool completion requires a model-visible observation",
        )
        new_status = ToolInvocationStatus.INTERRUPTED
    else:
        _require(
            invocation.status
            in {
                ToolInvocationStatus.RUNNING,
                ToolInvocationStatus.UNKNOWN,
                ToolInvocationStatus.WAITING_TOOL_RESULT,
            },
            "tool.invocation_completed requires a running, unknown, or waiting "
            "invocation, "
            f"got {invocation.status}",
        )
        new_status = (
            ToolInvocationStatus.SUCCEEDED
            if draft.outcome == "succeeded"
            else ToolInvocationStatus.FAILED
        )
    ctx.mutations.invocations.append(
        invocation.model_copy(
            update={
                "status": new_status,
                "observation_recorded": True,
                "last_event_seq": ctx.seq,
            }
        )
    )
    return ctx.mutations


@_reduces(ToolInvocationMarkedUnknownDraft)
def _reduce_tool_invocation_marked_unknown(
    ctx: _ReduceContext, draft: ToolInvocationMarkedUnknownDraft
) -> _Mutations:
    invocation = ctx.invocation(draft.tool_call_id)
    _require(
        invocation.status == ToolInvocationStatus.RUNNING,
        "only a running invocation can be marked unknown",
    )
    ctx.mutations.invocations.append(
        invocation.model_copy(
            update={"status": ToolInvocationStatus.UNKNOWN, "last_event_seq": ctx.seq}
        )
    )
    return ctx.mutations


@_reduces(ToolBatchClosedDraft)
def _reduce_tool_batch_closed(
    ctx: _ReduceContext, draft: ToolBatchClosedDraft
) -> _Mutations:
    _require(
        ctx.run.open_batch_id == draft.batch_id,
        f"tool.batch_closed batch {draft.batch_id} is not the open batch",
    )
    unobserved = [
        invocation.tool_call_id
        for invocation in ctx.view.invocations.values()
        if invocation.batch_id == draft.batch_id
        and not invocation.observation_recorded
    ]
    _require(
        not unobserved,
        "tool.batch_closed requires every call to have an observation; missing: "
        + ", ".join(unobserved),
    )
    ctx.run.open_batch_id = None
    return ctx.mutations


@_reduces(VerificationFailedDraft)
def _reduce_verification_failed(
    ctx: _ReduceContext, draft: VerificationFailedDraft
) -> _Mutations:
    _require(
        ctx.run.status == RunStatus.RUNNING,
        "verification.failed requires a running run",
    )
    _require(
        bool(draft.feedback.strip()),
        "verification.failed requires feedback; retrying without feedback is banned",
    )
    return ctx.mutations


@_reduces(MessageProjectionCheckpointDraft)
def _reduce_message_projection_checkpoint(
    ctx: _ReduceContext, draft: MessageProjectionCheckpointDraft
) -> _Mutations:
    # Cache facts only land on closed conversation boundaries: open tool
    # batches mean observations are still missing, and waiting/recovery states
    # leave the run mid-decision. ``through_seq`` must mark the last durable
    # event the writer folded — i.e. the event immediately before this one
    # (``view.run.last_seq``); ``ctx.run.last_seq`` already advanced.
    assert ctx.view.run is not None
    pre_append_last_seq = ctx.view.run.last_seq
    _require(
        ctx.run.open_batch_id is None,
        "message.projection_checkpoint requires no open tool batch",
    )
    _require(
        ctx.run.status
        not in {RunStatus.WAITING_APPROVAL, RunStatus.WAITING_TOOL_RESULT},
        "message.projection_checkpoint cannot land while waiting for approval"
        " or tool result",
    )
    _require(
        draft.through_seq == pre_append_last_seq,
        f"message.projection_checkpoint through_seq {draft.through_seq} does"
        f" not match run.last_seq {pre_append_last_seq}",
    )
    _require(
        bool(draft.messages),
        "message.projection_checkpoint requires at least one message; a buggy"
        " writer must not persist an empty cache fact that the loader would"
        " treat as 'this run has no projection'",
    )
    # Run/tool/approval projections do not change; only run.updated_at and
    # last_seq advance via the default ``mutations.run`` copy.
    return ctx.mutations


@_reduces(MessageRewriteAnchorDraft)
def _reduce_message_rewrite_anchor(
    ctx: _ReduceContext, draft: MessageRewriteAnchorDraft
) -> _Mutations:
    _require(
        ctx.run.status not in {RunStatus.FAILED, RunStatus.CANCELLED},
        f"message rewrite not allowed from status {ctx.run.status}",
    )
    rewrites = ctx.view.message_rewrites
    if draft.kind == "begin":
        _require(
            draft.rewrite_id not in rewrites.rewrites
            and draft.rewrite_id not in rewrites.open_rewrites,
            f"duplicate rewrite_id: {draft.rewrite_id}",
        )
        _require(bool(draft.middleware), "message rewrite requires middleware")
        if draft.operation == "replace":
            _require(
                bool(draft.suppresses),
                "replace rewrite requires suppresses target ids",
            )
            _require(
                len(set(draft.suppresses)) == len(draft.suppresses),
                "replace rewrite target ids must be unique",
            )
            for target_id in draft.suppresses:
                _require(
                    target_id in rewrites.projected_order,
                    f"replace target must be present in current projection: {target_id}",
                )
        else:
            if draft.position is not None:
                _require(
                    draft.position.target_id in rewrites.projected_order,
                    "insert target must be present in current projection: "
                    + draft.position.target_id,
                )
        return ctx.mutations

    begin = rewrites.open_rewrites.get(draft.rewrite_id)
    _require(begin is not None, f"rewrite end without begin: {draft.rewrite_id}")
    _require(
        begin.middleware == draft.middleware,
        f"rewrite {draft.rewrite_id} middleware mismatch",
    )
    _require(
        begin.operation == draft.operation,
        f"rewrite {draft.rewrite_id} operation mismatch",
    )
    if begin.operation == "replace":
        replacement_ids = rewrites.open_message_ids.get(draft.rewrite_id, ())
        _require(
            bool(replacement_ids),
            f"replace rewrite {draft.rewrite_id} requires replacement messages",
        )
    return ctx.mutations


@_reduces(MessageRewriteMessageDraft)
def _reduce_message_rewrite_message(
    ctx: _ReduceContext, draft: MessageRewriteMessageDraft
) -> _Mutations:
    rewrites = ctx.view.message_rewrites
    begin = rewrites.open_rewrites.get(draft.rewrite_id)
    _require(begin is not None, f"rewrite message without begin: {draft.rewrite_id}")
    _require(draft.message_id, "rewrite message requires message_id")
    _require(
        draft.message_id not in rewrites.message_ids,
        f"duplicate message id: {draft.message_id}",
    )
    if begin.operation == "replace" and len(begin.suppresses) == 1:
        target = rewrites.projected_messages.get(begin.suppresses[0])
        if target is not None and target.role == InferenceRole.TOOL_RESULT:
            _require(
                draft.message.role == InferenceRole.TOOL_RESULT,
                "tool result replacement must remain a tool_result message",
            )
            _require(
                draft.message.tool_call_id == target.tool_call_id,
                "tool result replacement must preserve tool_call_id",
            )
            _require(
                draft.message.tool_name == target.tool_name,
                "tool result replacement must preserve tool_name",
            )
    return ctx.mutations


def fold_stored_events(
    run_id: str, events: Iterable[StoredRuntimeEvent]
) -> _AggregateView:
    """Replay one run's durable events through the aggregate reducers.

    Projections are derived caches (design rule three): this fold is the
    canonical way to rebuild them, and doubles as a consistency check — a
    ``LedgerError`` here means the stored stream violates its own invariants.
    """
    view = _AggregateView(run=None)
    seen_events: list[StoredRuntimeEvent] = []
    for event in events:
        view.message_rewrites = _fold_message_rewrite_state(seen_events)
        mutations = reduce_run_event(
            view, event, run_id=run_id, seq=event.seq, now=event.created_at
        )
        view.run = mutations.run
        for invocation in mutations.invocations:
            view.invocations[invocation.tool_call_id] = invocation
        for approval in mutations.approvals:
            view.approvals[approval.id] = approval
        if event.type == "model.completed":
            view.last_model_tool_call_ids = tuple(
                call.effective_id for call in event.tool_calls
            )
        seen_events.append(event)
    view.message_rewrites = _fold_message_rewrite_state(seen_events)
    return view


def _open_batch_for(
    run: AgentRun, invocations: Iterable[ToolInvocation]
) -> OpenToolBatch | None:
    """Project the open ToolBatch from a run and its invocations."""
    if run.open_batch_id is None:
        return None
    batch_invocations = tuple(
        sorted(
            (inv for inv in invocations if inv.batch_id == run.open_batch_id),
            key=lambda inv: inv.index,
        )
    )
    return OpenToolBatch(
        batch_id=run.open_batch_id,
        step_id=batch_invocations[0].step_id if batch_invocations else "",
        invocations=batch_invocations,
    )


class _LedgerMixin[TxnT]:
    """Template for :class:`RunLedger` implementations.

    Owns the apply orchestration — redact, load the aggregate view, reduce,
    persist — so the event-sourcing flow exists exactly once. Subclasses
    supply storage and concurrency through ``_transact``, ``_load_view`` and
    ``_persist``.
    """

    _redactor: EventRedactor | None

    def __init__(self, redactor: EventRedactor | None = None) -> None:
        self._redactor = redactor

    async def apply(
        self, run_id: str, draft: DurableRuntimeEventDraft
    ) -> StoredRuntimeEvent:
        if isinstance(draft, MessageRewriteAnchorDraft | MessageRewriteMessageDraft):
            raise LedgerError("message rewrite events must be written with apply_many")
        draft = self._redact(draft)
        return await self._transact(run_id, draft)

    async def apply_many(
        self, run_id: str, drafts: Iterable[DurableRuntimeEventDraft]
    ) -> list[StoredRuntimeEvent]:
        """Append several drafts in one transaction.

        Semantic collapses that need multiple decision events — the tool-batch
        interrupt collapse most of all — must commit atomically, so a crash or
        force-stop can never observe ``tool.batch_closed`` without the matching
        notice and ``run.interrupted`` facts. Each draft is reduced against the
        running view so ordering invariants still hold within the batch.
        """
        redacted = [self._redact(draft) for draft in drafts]
        _validate_rewrite_draft_batch(redacted)
        return await self._transact_many(run_id, redacted)

    async def create_run(
        self,
        query: str,
        run_id: str | None = None,
        *,
        parent_run_id: str | None = None,
        parent_tool_call_id: str | None = None,
        child_key: str | None = None,
        max_turns: int = 32,
        agent_definition_digest: str | None = None,
        policy_cap_digest: str | None = None,
    ) -> AgentRun:
        run_id = run_id or f"run_{uuid4().hex}"
        await self.apply(
            run_id,
            RunCreatedDraft(
                query=query,
                parent_run_id=parent_run_id,
                parent_tool_call_id=parent_tool_call_id,
                child_key=child_key,
                max_turns=max_turns,
                agent_definition_digest=agent_definition_digest,
                policy_cap_digest=policy_cap_digest,
            ),
        )
        return await self.get_run(run_id)

    async def event_page(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        through_seq: int | None = None,
        limit: int = 200,
    ) -> EventPage:
        """Read one bounded page from a fixed durable-event watermark."""
        if after_seq < 0:
            raise ValueError("after_seq must be non-negative")
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")

        run = await self.get_run(run_id)
        watermark = run.last_seq if through_seq is None else through_seq
        if watermark < 0:
            raise ValueError("through_seq must be non-negative")
        if watermark > run.last_seq:
            raise ValueError(
                f"through_seq {watermark} is beyond current last_seq {run.last_seq}"
            )
        if after_seq > watermark:
            raise ValueError("after_seq must not exceed through_seq")

        window = await self.list_events(
            run_id,
            after_seq=after_seq,
            through_seq=watermark,
            limit=limit + 1,
        )
        has_more = len(window) > limit
        page_events = tuple(window[:limit])
        last_seq = page_events[-1].seq if page_events else after_seq
        return EventPage(
            events=page_events,
            last_seq=last_seq,
            has_more=has_more,
            through_seq=watermark,
        )

    def _redact(self, draft: DurableRuntimeEventDraft) -> DurableRuntimeEventDraft:
        if self._redactor is None:
            return draft
        return self._redactor.redact_event(draft)

    def _apply_in_txn(
        self,
        txn: TxnT,
        run_id: str,
        draft: DurableRuntimeEventDraft,
        *,
        generated_fields: dict[str, Any] | None = None,
    ) -> StoredRuntimeEvent:
        view = self._load_view(
            txn,
            run_id,
            # The reducer only consults the latest model tool-call ids when
            # validating a planned batch; skip the load otherwise.
            with_last_tool_call_ids=isinstance(draft, ToolBatchPlannedDraft),
        )
        seq = (view.run.last_seq if view.run else 0) + 1
        now = utc_now()
        event = store_runtime_event(
            run_id,
            seq,
            draft,
            event_id=f"evt_{uuid4().hex}",
            created_at=now,
            generated_fields=generated_fields,
        )
        mutations = reduce_run_event(view, event, run_id=run_id, seq=seq, now=now)
        self._persist(txn, run_id, event, mutations)
        return event

    def _apply_many_in_txn(
        self,
        txn: TxnT,
        run_id: str,
        drafts: list[DurableRuntimeEventDraft],
    ) -> list[StoredRuntimeEvent]:
        if any(
            isinstance(draft, MessageRewriteAnchorDraft | MessageRewriteMessageDraft)
            for draft in drafts
        ):
            start_view = self._load_view(
                txn,
                run_id,
                with_last_tool_call_ids=False,
            )
            _validate_rewrite_targets_against_start_projection(
                drafts,
                start_view.message_rewrites,
            )
        # Within one transaction each apply persists into ``txn``; the next
        # ``_load_view`` reads those uncommitted writes, so per-draft invariants
        # (seq, batch state) fold in order.
        events: list[StoredRuntimeEvent] = []
        index = 0
        while index < len(drafts):
            draft = drafts[index]
            if not isinstance(
                draft, MessageRewriteAnchorDraft | MessageRewriteMessageDraft
            ):
                events.append(self._apply_in_txn(txn, run_id, draft))
                index += 1
                continue
            _require(
                isinstance(draft, MessageRewriteAnchorDraft) and draft.kind == "begin",
                "message rewrite block must start with a begin anchor",
            )
            end_index = index + 1
            while end_index < len(drafts) and isinstance(
                drafts[end_index], MessageRewriteMessageDraft
            ):
                end_index += 1
            block = drafts[index : end_index + 1]
            events.extend(self._apply_rewrite_block_in_txn(txn, run_id, block))
            index = end_index + 1
        return events

    def _apply_rewrite_block_in_txn(
        self,
        txn: TxnT,
        run_id: str,
        drafts: list[DurableRuntimeEventDraft],
    ) -> list[StoredRuntimeEvent]:
        view = self._load_view(txn, run_id, with_last_tool_call_ids=False)
        begin_seq = (view.run.last_seq if view.run else 0) + 1
        rewrite_id = rewrite_id_for_begin_seq(begin_seq)
        events: list[StoredRuntimeEvent] = []
        message_ordinal = 0
        for draft in drafts:
            generated_fields: dict[str, Any] = {"rewrite_id": rewrite_id}
            if isinstance(draft, MessageRewriteMessageDraft):
                generated_fields["message_id"] = rewrite_message_id(
                    rewrite_id, message_ordinal
                )
                message_ordinal += 1
            events.append(
                self._apply_in_txn(
                    txn,
                    run_id,
                    draft,
                    generated_fields=generated_fields,
                )
            )
        return events

    async def _transact(
        self, run_id: str, draft: DurableRuntimeEventDraft
    ) -> StoredRuntimeEvent:
        raise NotImplementedError

    async def _transact_many(
        self, run_id: str, drafts: list[DurableRuntimeEventDraft]
    ) -> list[StoredRuntimeEvent]:
        raise NotImplementedError

    def _load_view(
        self, txn: TxnT, run_id: str, *, with_last_tool_call_ids: bool
    ) -> _AggregateView:
        raise NotImplementedError

    def _persist(
        self, txn: TxnT, run_id: str, event: StoredRuntimeEvent, mutations: _Mutations
    ) -> None:
        raise NotImplementedError

    async def get_run(self, run_id: str) -> AgentRun:
        raise NotImplementedError


class MemoryRunLedger(_LedgerMixin[None]):
    def __init__(self, redactor: EventRedactor | None = None) -> None:
        super().__init__(redactor)
        self._lock = anyio.Lock()
        self._events: dict[str, list[StoredRuntimeEvent]] = {}
        self._runs: dict[str, AgentRun] = {}
        self._invocations: dict[str, dict[str, ToolInvocation]] = {}
        self._approvals: dict[str, Approval] = {}

    async def _transact(
        self, run_id: str, draft: DurableRuntimeEventDraft
    ) -> StoredRuntimeEvent:
        async with self._lock:
            return self._apply_in_txn(None, run_id, draft)

    async def _transact_many(
        self, run_id: str, drafts: list[DurableRuntimeEventDraft]
    ) -> list[StoredRuntimeEvent]:
        async with self._lock:
            # In-memory persist mutates in place, so emulate transaction
            # rollback: snapshot the per-run containers and restore on any
            # reducer failure, keeping the batch all-or-nothing.
            events = list(self._events.get(run_id, []))
            run = self._runs.get(run_id)
            invocations = dict(self._invocations.get(run_id, {}))
            approvals = dict(self._approvals)
            try:
                return self._apply_many_in_txn(None, run_id, drafts)
            except BaseException:
                self._events[run_id] = events
                if run is None:
                    self._runs.pop(run_id, None)
                else:
                    self._runs[run_id] = run
                self._invocations[run_id] = invocations
                self._approvals = approvals
                raise

    def _load_view(
        self, txn: None, run_id: str, *, with_last_tool_call_ids: bool
    ) -> _AggregateView:
        return _AggregateView(
            run=self._runs.get(run_id),
            invocations=dict(self._invocations.get(run_id, {})),
            approvals={
                approval_id: approval
                for approval_id, approval in self._approvals.items()
                if approval.run_id == run_id
            },
            last_model_tool_call_ids=self._last_model_tool_call_ids(run_id)
            if with_last_tool_call_ids
            else (),
            message_rewrites=_fold_message_rewrite_state(
                self._events.get(run_id, [])
            ),
        )

    def _persist(
        self, txn: None, run_id: str, event: StoredRuntimeEvent, mutations: _Mutations
    ) -> None:
        self._events.setdefault(run_id, []).append(event)
        self._runs[run_id] = mutations.run
        run_invocations = self._invocations.setdefault(run_id, {})
        for invocation in mutations.invocations:
            run_invocations[invocation.tool_call_id] = invocation
        for approval in mutations.approvals:
            self._approvals[approval.id] = approval

    def _last_model_tool_call_ids(self, run_id: str) -> tuple[str, ...]:
        for event in reversed(self._events.get(run_id, [])):
            if event.type == "model.completed":
                return tuple(
                    call.effective_id for call in event.tool_calls
                )
        return ()

    async def get_run(self, run_id: str) -> AgentRun:
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        return run

    async def list_runs(
        self, limit: int = 20, status: RunStatus | None = None
    ) -> list[AgentRun]:
        runs = sorted(self._runs.values(), key=lambda run: run.created_at, reverse=True)
        if status is not None:
            runs = [run for run in runs if run.status == status]
        return runs[:limit]

    async def list_root_runs(self, limit: int = 20) -> list[AgentRun]:
        roots = [run for run in self._runs.values() if run.parent_run_id is None]
        roots.sort(key=lambda run: run.created_at, reverse=True)
        return roots[:limit]

    async def list_child_runs(
        self,
        parent_run_id: str,
        *,
        limit: int = 100,
    ) -> list[AgentRun]:
        children = [
            run
            for run in self._runs.values()
            if run.parent_run_id == parent_run_id
        ]
        children.sort(key=lambda run: run.created_at)
        return children[:limit]

    async def list_events(
        self,
        run_id: str,
        after_seq: int | None = None,
        *,
        through_seq: int | None = None,
        limit: int | None = None,
    ) -> list[StoredRuntimeEvent]:
        events = self._events.get(run_id, [])
        out: list[StoredRuntimeEvent] = []
        for event in events:
            if after_seq is not None and event.seq <= after_seq:
                continue
            if through_seq is not None and event.seq > through_seq:
                break
            out.append(event)
            if limit is not None and len(out) >= limit:
                break
        return out

    async def list_message_projection_events(
        self,
        run_id: str,
        *,
        after_seq: int | None = None,
        through_seq: int | None = None,
    ) -> list[StoredRuntimeEvent]:
        # Mirror the SQL window: exclude checkpoint events, then bound by seq.
        out: list[StoredRuntimeEvent] = []
        for event in self._events.get(run_id, []):
            if event.type == "message.projection_checkpoint":
                continue
            if after_seq is not None and event.seq <= after_seq:
                continue
            if through_seq is not None and event.seq > through_seq:
                continue
            out.append(event)
        return out

    async def latest_message_projection_checkpoint(
        self,
        run_id: str,
        *,
        before_seq: int | None = None,
    ) -> MessageProjectionCheckpointRecord | None:
        for event in reversed(self._events.get(run_id, [])):
            if event.type != "message.projection_checkpoint":
                continue
            if before_seq is not None and event.seq >= before_seq:
                continue
            return MessageProjectionCheckpointRecord(
                seq=event.seq,
                through_seq=event.through_seq,
                messages=tuple(event.messages),
            )
        return None

    async def run_state(self, run_id: str) -> RunLedgerState:
        run = await self.get_run(run_id)
        pending = tuple(
            approval
            for approval in self._approvals.values()
            if approval.run_id == run_id and approval.status == ApprovalStatus.PENDING
        )
        return RunLedgerState(
            run=run,
            open_batch=_open_batch_for(run, self._invocations.get(run_id, {}).values()),
            pending_approvals=pending,
        )

    async def pending_approvals(self, run_id: str | None = None) -> list[Approval]:
        return [
            approval
            for approval in self._approvals.values()
            if approval.status == ApprovalStatus.PENDING
            and (run_id is None or approval.run_id == run_id)
        ]

    async def get_approval(self, approval_id: str) -> Approval:
        approval = self._approvals.get(approval_id)
        if approval is None:
            raise KeyError(approval_id)
        return approval

    async def get_invocation(self, tool_call_id: str) -> ToolInvocation:
        for invocations in self._invocations.values():
            if tool_call_id in invocations:
                return invocations[tool_call_id]
        raise KeyError(tool_call_id)

    async def refold(self) -> RefoldStats:
        async with self._lock:
            runs: dict[str, AgentRun] = {}
            invocations: dict[str, dict[str, ToolInvocation]] = {}
            approvals: dict[str, Approval] = {}
            total_events = 0
            for run_id, events in self._events.items():
                view = fold_stored_events(run_id, events)
                total_events += len(events)
                if view.run is None:
                    continue
                runs[run_id] = view.run
                invocations[run_id] = dict(view.invocations)
                approvals.update(view.approvals)
            self._runs = runs
            self._invocations = invocations
            self._approvals = approvals
            return RefoldStats(runs=len(runs), events=total_events)


def _threaded[T, **P](fn: Callable[P, T]) -> Callable[P, Awaitable[T]]:
    """Lift a blocking method onto a worker thread, keeping the async API."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))

    return wrapper


class SQLiteRunLedger(_LedgerMixin[sqlite3.Connection]):
    def __init__(
        self, db_path: Path | str, redactor: EventRedactor | None = None
    ) -> None:
        super().__init__(redactor)
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.execute("pragma busy_timeout = 5000")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                create table if not exists runs (
                  id text primary key,
                  status text not null,
                  query text not null,
                  steps integer not null default 0,
                  open_batch_id text,
                  current_step_id text,
                  last_seq integer not null default 0,
                  created_at text not null,
                  updated_at text not null,
                  data_json text not null
                );
                create table if not exists events (
                  id text primary key,
                  run_id text not null,
                  seq integer not null,
                  type text not null,
                  step_id text,
                  event_json text not null,
                  created_at text not null,
                  unique(run_id, seq)
                );
                create table if not exists tool_invocations (
                  tool_call_id text primary key,
                  run_id text not null,
                  batch_id text not null,
                  step_id text not null,
                  idx integer not null,
                  tool_name text not null,
                  status text not null,
                  observation_recorded integer not null default 0,
                  data_json text not null,
                  last_event_seq integer not null
                );
                create table if not exists approvals (
                  id text primary key,
                  run_id text not null,
                  tool_call_id text not null,
                  status text not null,
                  data_json text not null,
                  created_at text not null,
                  resolved_at text
                );
                """
            )
            self._guard_schema(conn)

    def _guard_schema(self, conn) -> None:
        run_columns = {row[1] for row in conn.execute("pragma table_info(runs)")}
        event_columns = {row[1] for row in conn.execute("pragma table_info(events)")}
        invocation_columns = {
            row[1] for row in conn.execute("pragma table_info(tool_invocations)")
        }
        approval_columns = {
            row[1] for row in conn.execute("pragma table_info(approvals)")
        }
        if (
            "last_seq" not in run_columns
            or "step_id" not in event_columns
            or "observation_recorded" not in invocation_columns
            or "last_event_seq" not in invocation_columns
            or "tool_call_id" not in approval_columns
        ):
            raise RuntimeError(_BREAKING_SCHEMA_MESSAGE)
        version = conn.execute("pragma user_version").fetchone()[0]
        if version == 0:
            has_rows = any(
                conn.execute(f"select exists(select 1 from {table} limit 1)").fetchone()[
                    0
                ]
                for table in ("runs", "events")
            )
            if not has_rows:
                conn.execute(f"pragma user_version = {SQLITE_LEDGER_SCHEMA_VERSION}")
                version = SQLITE_LEDGER_SCHEMA_VERSION
        if version != SQLITE_LEDGER_SCHEMA_VERSION:
            raise RuntimeError(_BREAKING_SCHEMA_MESSAGE)

    @_threaded
    def _transact(
        self, run_id: str, draft: DurableRuntimeEventDraft
    ) -> StoredRuntimeEvent:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._apply_in_txn(conn, run_id, draft)

    @_threaded
    def _transact_many(
        self, run_id: str, drafts: list[DurableRuntimeEventDraft]
    ) -> list[StoredRuntimeEvent]:
        # The connection context manager commits on success and rolls back on
        # any exception, so the whole draft sequence is one atomic durable fact.
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._apply_many_in_txn(conn, run_id, drafts)

    def _load_view(
        self, txn: sqlite3.Connection, run_id: str, *, with_last_tool_call_ids: bool
    ) -> _AggregateView:
        invocations = self._select(
            txn,
            ToolInvocation,
            "select data_json from tool_invocations where run_id = ?",
            (run_id,),
        )
        approvals = self._select(
            txn,
            Approval,
            "select data_json from approvals where run_id = ?",
            (run_id,),
        )
        return _AggregateView(
            run=self._load_run(txn, run_id),
            invocations={inv.tool_call_id: inv for inv in invocations},
            approvals={approval.id: approval for approval in approvals},
            last_model_tool_call_ids=self._load_last_model_tool_call_ids(txn, run_id)
            if with_last_tool_call_ids
            else (),
            message_rewrites=_fold_message_rewrite_state(
                self._load_events(txn, run_id)
            ),
        )

    def _persist(
        self,
        txn: sqlite3.Connection,
        run_id: str,
        event: StoredRuntimeEvent,
        mutations: _Mutations,
    ) -> None:
        txn.execute(
            "insert into events (id, run_id, seq, type, step_id, event_json, created_at)"
            " values (?, ?, ?, ?, ?, ?, ?)",
            (
                event.id,
                run_id,
                event.seq,
                event.type,
                getattr(event, "step_id", None),
                event.model_dump_json(),
                event.created_at,
            ),
        )
        self._upsert_run(txn, mutations.run)
        for invocation in mutations.invocations:
            self._upsert_invocation(txn, invocation)
        for approval in mutations.approvals:
            self._upsert_approval(txn, approval)

    @staticmethod
    def _select[M: BaseModel](
        conn: sqlite3.Connection,
        model_cls: type[M],
        sql: str,
        params: tuple[SQLiteParam, ...] = (),
    ) -> list[M]:
        return [
            model_cls.model_validate_json(row[0]) for row in conn.execute(sql, params)
        ]

    def _load_run(self, conn: sqlite3.Connection, run_id: str) -> AgentRun | None:
        row = conn.execute(
            "select data_json from runs where id = ?", (run_id,)
        ).fetchone()
        return AgentRun.model_validate_json(row[0]) if row else None

    def _load_last_model_tool_call_ids(self, conn, run_id: str) -> tuple[str, ...]:
        row = conn.execute(
            "select event_json from events where run_id = ? and type = 'model.completed'"
            " order by seq desc limit 1",
            (run_id,),
        ).fetchone()
        if row is None:
            return ()
        event = parse_stored_runtime_event_json(row[0])
        return tuple(call.effective_id for call in event.tool_calls)

    def _upsert_run(self, conn, run: AgentRun) -> None:
        conn.execute(
            "insert into runs"
            " (id, status, query, steps, open_batch_id, current_step_id, last_seq,"
            "  created_at, updated_at, data_json)"
            " values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " on conflict(id) do update set"
            " status=excluded.status, steps=excluded.steps,"
            " open_batch_id=excluded.open_batch_id,"
            " current_step_id=excluded.current_step_id, last_seq=excluded.last_seq,"
            " updated_at=excluded.updated_at, data_json=excluded.data_json",
            (
                run.id,
                run.status.value,
                run.query,
                run.steps,
                run.open_batch_id,
                run.current_step_id,
                run.last_seq,
                run.created_at,
                run.updated_at,
                run.model_dump_json(),
            ),
        )

    def _upsert_invocation(self, conn, invocation: ToolInvocation) -> None:
        conn.execute(
            "insert into tool_invocations"
            " (tool_call_id, run_id, batch_id, step_id, idx, tool_name, status,"
            "  observation_recorded, data_json, last_event_seq)"
            " values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " on conflict(tool_call_id) do update set"
            " status=excluded.status,"
            " observation_recorded=excluded.observation_recorded,"
            " data_json=excluded.data_json, last_event_seq=excluded.last_event_seq",
            (
                invocation.tool_call_id,
                invocation.run_id,
                invocation.batch_id,
                invocation.step_id,
                invocation.index,
                invocation.tool_name,
                invocation.status.value,
                1 if invocation.observation_recorded else 0,
                invocation.model_dump_json(),
                invocation.last_event_seq,
            ),
        )

    def _upsert_approval(self, conn, approval: Approval) -> None:
        conn.execute(
            "insert into approvals"
            " (id, run_id, tool_call_id, status, data_json, created_at, resolved_at)"
            " values (?, ?, ?, ?, ?, ?, ?)"
            " on conflict(id) do update set"
            " status=excluded.status, data_json=excluded.data_json,"
            " resolved_at=excluded.resolved_at",
            (
                approval.id,
                approval.run_id,
                approval.tool_call_id,
                approval.status.value,
                approval.model_dump_json(),
                approval.created_at,
                approval.resolved_at,
            ),
        )

    @_threaded
    def get_run(self, run_id: str) -> AgentRun:
        with self._connect() as conn:
            run = self._load_run(conn, run_id)
        if run is None:
            raise KeyError(run_id)
        return run

    @_threaded
    def list_runs(
        self, limit: int = 20, status: RunStatus | None = None
    ) -> list[AgentRun]:
        sql = "select data_json from runs"
        params: tuple[SQLiteParam, ...] = ()
        if status is not None:
            sql += " where status = ?"
            params += (status.value,)
        sql += " order by created_at desc limit ?"
        params += (limit,)
        with self._connect() as conn:
            return self._select(conn, AgentRun, sql, params)

    @_threaded
    def list_root_runs(self, limit: int = 20) -> list[AgentRun]:
        with self._connect() as conn:
            runs = self._select(
                conn,
                AgentRun,
                "select data_json from runs order by created_at desc",
            )
        return [run for run in runs if run.parent_run_id is None][:limit]

    @_threaded
    def list_child_runs(
        self,
        parent_run_id: str,
        *,
        limit: int = 100,
    ) -> list[AgentRun]:
        with self._connect() as conn:
            runs = self._select(
                conn,
                AgentRun,
                "select data_json from runs order by created_at",
            )
        return [
            run
            for run in runs
            if run.parent_run_id == parent_run_id
        ][:limit]

    @_threaded
    def list_events(
        self,
        run_id: str,
        after_seq: int | None = None,
        *,
        through_seq: int | None = None,
        limit: int | None = None,
    ) -> list[StoredRuntimeEvent]:
        sql = "select event_json from events where run_id = ?"
        params: tuple[SQLiteParam, ...] = (run_id,)
        if after_seq is not None:
            sql += " and seq > ?"
            params += (after_seq,)
        if through_seq is not None:
            sql += " and seq <= ?"
            params += (through_seq,)
        sql += " order by seq"
        if limit is not None:
            sql += " limit ?"
            params += (limit,)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [parse_stored_runtime_event_json(row[0]) for row in rows]

    @_threaded
    def list_message_projection_events(
        self,
        run_id: str,
        *,
        after_seq: int | None = None,
        through_seq: int | None = None,
    ) -> list[StoredRuntimeEvent]:
        # Filter checkpoint events at the SQL layer so the tail fold cost is
        # linear in actual projection events, not in stored cache writes.
        sql = (
            "select event_json from events"
            " where run_id = ? and type != 'message.projection_checkpoint'"
        )
        params: tuple[SQLiteParam, ...] = (run_id,)
        if after_seq is not None:
            sql += " and seq > ?"
            params += (after_seq,)
        if through_seq is not None:
            sql += " and seq <= ?"
            params += (through_seq,)
        sql += " order by seq"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [parse_stored_runtime_event_json(row[0]) for row in rows]

    @_threaded
    def latest_message_projection_checkpoint(
        self,
        run_id: str,
        *,
        before_seq: int | None = None,
    ) -> MessageProjectionCheckpointRecord | None:
        # First version leans on the existing ``(run_id, seq)`` ordering: the
        # type filter then a descending seq scan picks up the newest matching
        # row. A partial index can be introduced later if this becomes a hot
        # path on long runs.
        sql = (
            "select event_json, seq from events"
            " where run_id = ? and type = 'message.projection_checkpoint'"
        )
        params: tuple[SQLiteParam, ...] = (run_id,)
        if before_seq is not None:
            sql += " and seq < ?"
            params += (before_seq,)
        sql += " order by seq desc"
        with self._connect() as conn:
            cursor = conn.execute(sql, params)
            # Walk descending rows until one parses cleanly. ADR-011 makes
            # corrupt-checkpoint fallback the loader's job, but returning
            # ``None`` on the first unparseable row would hide every older
            # candidate from ``before_seq`` walks. We iterate here so the
            # caller's ``before_seq`` cursor advances by seq, not by 'first
            # parseable seq'.
            for row in cursor:
                event_json, row_seq = row
                try:
                    event = parse_stored_runtime_event_json(event_json)
                except Exception:
                    continue
                if event.type != "message.projection_checkpoint":
                    continue
                return MessageProjectionCheckpointRecord(
                    seq=event.seq,
                    through_seq=event.through_seq,
                    messages=tuple(event.messages),
                )
        return None

    @_threaded
    def run_state(self, run_id: str) -> RunLedgerState:
        with self._connect() as conn:
            run = self._load_run(conn, run_id)
            if run is None:
                raise KeyError(run_id)
            invocations: list[ToolInvocation] = []
            if run.open_batch_id is not None:
                invocations = self._select(
                    conn,
                    ToolInvocation,
                    "select data_json from tool_invocations"
                    " where run_id = ? and batch_id = ?",
                    (run_id, run.open_batch_id),
                )
            pending = tuple(
                self._select(
                    conn,
                    Approval,
                    "select data_json from approvals where run_id = ? and status = ?",
                    (run_id, ApprovalStatus.PENDING.value),
                )
            )
        return RunLedgerState(
            run=run,
            open_batch=_open_batch_for(run, invocations),
            pending_approvals=pending,
        )

    @_threaded
    def pending_approvals(self, run_id: str | None = None) -> list[Approval]:
        sql = "select data_json from approvals where status = ?"
        params: tuple[SQLiteParam, ...] = (ApprovalStatus.PENDING.value,)
        if run_id is not None:
            sql += " and run_id = ?"
            params += (run_id,)
        with self._connect() as conn:
            return self._select(conn, Approval, sql, params)

    @_threaded
    def get_approval(self, approval_id: str) -> Approval:
        with self._connect() as conn:
            row = conn.execute(
                "select data_json from approvals where id = ?", (approval_id,)
            ).fetchone()
        if row is None:
            raise KeyError(approval_id)
        return Approval.model_validate_json(row[0])

    @_threaded
    def get_invocation(self, tool_call_id: str) -> ToolInvocation:
        with self._connect() as conn:
            row = conn.execute(
                "select data_json from tool_invocations where tool_call_id = ?",
                (tool_call_id,),
            ).fetchone()
        if row is None:
            raise KeyError(tool_call_id)
        return ToolInvocation.model_validate_json(row[0])

    @_threaded
    def refold(self) -> RefoldStats:
        # One transaction: a failed replay rolls back and leaves the existing
        # projections untouched.
        with self._connect() as conn:
            run_ids = [
                row[0]
                for row in conn.execute("select distinct run_id from events")
            ]
            conn.execute("delete from runs")
            conn.execute("delete from tool_invocations")
            conn.execute("delete from approvals")
            total_events = 0
            for run_id in run_ids:
                events = self._load_events(conn, run_id)
                view = fold_stored_events(run_id, events)
                total_events += len(events)
                if view.run is None:
                    continue
                self._upsert_run(conn, view.run)
                for invocation in view.invocations.values():
                    self._upsert_invocation(conn, invocation)
                for approval in view.approvals.values():
                    self._upsert_approval(conn, approval)
        return RefoldStats(runs=len(run_ids), events=total_events)

    def _load_events(
        self, conn: sqlite3.Connection, run_id: str
    ) -> list[StoredRuntimeEvent]:
        rows = conn.execute(
            "select event_json from events where run_id = ? order by seq",
            (run_id,),
        ).fetchall()
        return [parse_stored_runtime_event_json(row[0]) for row in rows]

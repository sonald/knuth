from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
import tempfile
from typing import Literal

import anyio

from knuth.core.events import (
    InferenceGenerationCompleted,
)
from knuth.core.invocations import (
    Approval,
    ApprovalStatus,
    ToolInvocation,
    ToolInvocationStatus,
    canonical_json,
)
from knuth.core.messages import InferenceMessage, InferenceRole, UserImageInput
from knuth.core.runs import AgentRun
from knuth.core.skills import SkillInfo
from knuth.core.runtime_events import (
    ApprovalResolvedDraft,
    RunCancelledDraft,
    RunPausedDraft,
    ToolBatchClosedDraft,
    ToolInvocationCompletedDraft,
)
from knuth.core.types import RunStatus
from knuth_llmd import InferenceConfig
from knuth_toold import (
    MemoryToolResultCache,
    ToolBroker,
    ToolProvider,
    ToolRegistry,
    create_default_registry,
)
from knuth_toold.broker import (
    PolicyEngine as ToolPolicyEngine,
    ToolNamesForRun,
)
from knuth_toold.skills import SkillHotReloadService, SkillManager, SkillToolProvider

from knuth_runtime.context import (
    ContextBuilder,
    ContextRedactor,
    SystemSectionProvider,
    project_messages_from_events,
    raw_ledger_messages_from_events,
)
from knuth_runtime.cache import SQLiteToolResultCache
from knuth_runtime.artifacts import FilesystemArtifactStore
from knuth_runtime.ledger import (
    EventPage,
    EventRedactor,
    LedgerError,
    MemoryRunLedger,
    RefoldStats,
    RunLedger,
    SQLiteRunLedger,
)
from knuth_runtime.middleware import (
    ContextCompactionMiddleware,
    MessageMiddleware,
    MessageMiddlewareCheckpoint,
    MessageMiddlewareRunner,
    ObservationCondensationMiddleware,
)
from knuth_runtime.projection_checkpoint import (
    ProjectionCheckpointWriter,
)
from knuth_runtime.skills import (
    SkillReminderMiddleware,
    SkillRuntimeConfig,
    SkillSystemSectionProvider,
    builtin_skill_root,
)
from knuth_runtime.debug import DebugEventSink
from knuth_runtime.loop import crashed_invocation_settlement_drafts
from knuth_runtime.observation import RuntimeEventListener
from knuth_runtime.policy import PolicyEngine
from knuth_runtime.redaction import RegexSecretRedactor
from knuth_runtime.rlm import RLMToolProvider
from knuth_runtime.result import RunResult
from knuth_runtime.services import RuntimeServices
from knuth_runtime.session import RunSession


def _approval_resolution_conflict(
    approval: Approval, requested: Literal["approved", "denied"]
) -> LedgerError:
    return LedgerError(
        f"approval resolution conflict for {approval.id}: "
        f"already {approval.status.value}, requested {requested}"
    )


def _external_result_payload_hash(
    *, outcome: str, observation: str, tool_status: str | None
) -> str:
    payload = canonical_json(
        {
            "outcome": outcome,
            "observation": observation,
            "tool_status": tool_status,
        }
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _committed_external_result_hash(
    ledger: RunLedger, invocation: ToolInvocation
) -> str | None:
    if not invocation.observation_recorded or invocation.last_event_seq < 1:
        return None
    events = await ledger.list_events(
        invocation.run_id,
        after_seq=invocation.last_event_seq - 1,
    )
    completed = next(
        (
            event
            for event in events
            if event.seq == invocation.last_event_seq
            and event.type == "tool.invocation_completed"
            and event.tool_call_id == invocation.tool_call_id
        ),
        None,
    )
    if completed is None:
        return None
    return _external_result_payload_hash(
        outcome=completed.outcome,
        observation=completed.observation,
        tool_status=completed.tool_status,
    )


def _external_result_conflict(
    tool_call_id: str, existing_hash: str, requested_hash: str
) -> LedgerError:
    return LedgerError(
        f"external tool result conflict for {tool_call_id}: "
        f"existing payload hash {existing_hash}, requested {requested_hash}"
    )


@dataclass(frozen=True)
class CrashRecoveryReport:
    """Outcome of recovering one crashed run: in-flight invocations settled
    by effect split, then the run paused so its durable status stops lying."""

    run_id: str
    failed: int
    unknown: int


class AgentRuntime:
    """RuntimeControl: the awaited control surface for state-changing run
    operations. All transitions go through the ledger; there is no direct
    status write anywhere."""

    def __init__(
        self,
        services: RuntimeServices,
        inference_config: InferenceConfig,
        default_listeners: Iterable[RuntimeEventListener] = (),
    ) -> None:
        self._services = services
        self._inference_config = inference_config
        self._default_listeners = tuple(default_listeners)

    @asynccontextmanager
    async def host_lifespan(self) -> AsyncIterator[AgentRuntime]:
        """Run process-scoped services once for the owning host lifetime."""
        async with anyio.create_task_group() as task_group:
            service = self._services.skill_hot_reload_service
            if service is not None:
                task_group.start_soon(service.run)
            try:
                yield self
            finally:
                task_group.cancel_scope.cancel()

    async def run_once(
        self, prompt: str, *, images: Iterable[UserImageInput] = ()
    ) -> RunResult:
        async with self.start(prompt, images=images) as session:
            return await session.result()

    def start(
        self,
        prompt: str,
        *,
        run_id: str | None = None,
        parent_run_id: str | None = None,
        parent_tool_call_id: str | None = None,
        child_key: str | None = None,
        max_turns: int = 32,
        agent_definition_digest: str | None = None,
        policy_cap_digest: str | None = None,
        listeners: Iterable[RuntimeEventListener] = (),
        images: Iterable[UserImageInput] = (),
    ) -> RunSession:
        return RunSession(
            mode="start",
            services=self._services,
            inference_config=self._inference_config,
            prompt=prompt,
            run_id=run_id,
            parent_run_id=parent_run_id,
            parent_tool_call_id=parent_tool_call_id,
            child_key=child_key,
            max_turns=max_turns,
            agent_definition_digest=agent_definition_digest,
            policy_cap_digest=policy_cap_digest,
            listeners=(*self._default_listeners, *listeners),
            images=images,
        )

    def continue_run(
        self,
        run_id: str,
        prompt: str,
        *,
        listeners: Iterable[RuntimeEventListener] = (),
        images: Iterable[UserImageInput] = (),
    ) -> RunSession:
        return RunSession(
            mode="continue",
            services=self._services,
            inference_config=self._inference_config,
            run_id=run_id,
            prompt=prompt,
            listeners=(*self._default_listeners, *listeners),
            images=images,
        )

    def resume(
        self,
        run_id: str,
        *,
        listeners: Iterable[RuntimeEventListener] = (),
    ) -> RunSession:
        return RunSession(
            mode="resume",
            services=self._services,
            inference_config=self._inference_config,
            run_id=run_id,
            listeners=(*self._default_listeners, *listeners),
        )

    async def resolve_approval(
        self,
        approval_id: str,
        decision: Literal["approved", "denied"],
        *,
        actor: str,
    ) -> Approval:
        """Resolve once and durably retain the first deciding actor."""
        if not actor.strip():
            raise ValueError("approval actor is required")
        return await self._resolve_approval(approval_id, decision, actor=actor)

    async def approve(
        self, approval_id: str, *, actor: str
    ) -> Approval:
        return await self.resolve_approval(approval_id, "approved", actor=actor)

    async def deny(
        self, approval_id: str, *, actor: str
    ) -> Approval:
        return await self.resolve_approval(approval_id, "denied", actor=actor)

    async def _resolve_approval(
        self,
        approval_id: str,
        resolution: Literal["approved", "denied"],
        *,
        actor: str,
    ) -> Approval:
        ledger = self._services.ledger
        approval = await ledger.get_approval(approval_id)
        expected = (
            ApprovalStatus.APPROVED
            if resolution == "approved"
            else ApprovalStatus.DENIED
        )
        if approval.status != ApprovalStatus.PENDING:
            if approval.status == expected:
                return approval
            raise _approval_resolution_conflict(approval, resolution)
        try:
            await ledger.apply(
                approval.run_id,
                ApprovalResolvedDraft(
                    approval_id=approval_id,
                    resolution=resolution,
                    resolved_by=actor,
                ),
            )
        except LedgerError:
            # A competing client may have committed after our read.
            approval = await ledger.get_approval(approval_id)
            if approval.status == expected:
                return approval
            if approval.status != ApprovalStatus.PENDING:
                raise _approval_resolution_conflict(approval, resolution) from None
            raise
        return await ledger.get_approval(approval_id)

    async def resolve_unknown(
        self,
        tool_call_id: str,
        outcome: Literal["succeeded", "failed"],
        note: str | None = None,
    ) -> ToolInvocation:
        """Human resolution for an UNKNOWN external-write outcome.

        Appends the human-confirmed completion; the batch can close afterwards.
        """
        ledger = self._services.ledger
        invocation = await ledger.get_invocation(tool_call_id)
        observation = (
            f"Outcome confirmed by user: the tool call {outcome}."
            + (f" Note: {note}" if note else "")
        )
        await ledger.apply(
            invocation.run_id,
            ToolInvocationCompletedDraft(
                tool_call_id=tool_call_id,
                tool_name=invocation.tool_name,
                outcome=outcome,
                observation=observation,
                tool_status="resolved_by_user",
            ),
        )
        await self._run_after_tool_result_committed(invocation.run_id)
        return await ledger.get_invocation(tool_call_id)

    async def submit_tool_result(
        self,
        run_id: str,
        tool_call_id: str,
        outcome: Literal["succeeded", "failed"],
        observation: str,
        *,
        tool_status: str = "client_tool_result",
    ) -> ToolInvocation:
        """Record a result supplied by an external/client tool executor.

        This only appends the observation. The caller must resume the run
        explicitly so transport adapters do not hide control-flow ownership.
        """
        ledger = self._services.ledger
        invocation = await ledger.get_invocation(tool_call_id)
        if invocation.run_id != run_id:
            raise KeyError(
                f"tool invocation {tool_call_id} does not belong to run {run_id}"
            )
        requested_hash = _external_result_payload_hash(
            outcome=outcome,
            observation=observation,
            tool_status=tool_status,
        )
        existing_hash = await _committed_external_result_hash(ledger, invocation)
        if existing_hash is not None:
            if existing_hash == requested_hash:
                return invocation
            raise _external_result_conflict(
                tool_call_id, existing_hash, requested_hash
            )
        try:
            await ledger.apply(
                run_id,
                ToolInvocationCompletedDraft(
                    tool_call_id=tool_call_id,
                    tool_name=invocation.tool_name,
                    outcome=outcome,
                    observation=observation,
                    tool_status=tool_status,
                ),
            )
        except LedgerError:
            # A competing result may have committed while this request was in flight.
            invocation = await ledger.get_invocation(tool_call_id)
            existing_hash = await _committed_external_result_hash(ledger, invocation)
            if existing_hash == requested_hash:
                return invocation
            if existing_hash is not None:
                raise _external_result_conflict(
                    tool_call_id, existing_hash, requested_hash
                ) from None
            raise
        await self._run_after_tool_result_committed(run_id)
        return await ledger.get_invocation(tool_call_id)

    async def _run_after_tool_result_committed(self, run_id: str) -> None:
        runner = self._services.message_middleware_runner
        if runner is None:
            return
        await runner.run_checkpoint(
            run_id,
            MessageMiddlewareCheckpoint.AFTER_TOOL_RESULT_COMMITTED,
        )

    async def status(self, run_id: str) -> RunStatus:
        return (await self._services.ledger.get_run(run_id)).status

    async def run_state(self, run_id: str):
        """Current run projection: status, open batch, and pending approvals."""
        return await self._services.ledger.run_state(run_id)

    async def cancel(self, run_id: str, reason: str = "cancelled by user") -> RunStatus:
        """Atomically terminate a run waiting for tool approval."""
        ledger = self._services.ledger
        state = await ledger.run_state(run_id)
        if state.run.status != RunStatus.WAITING_APPROVAL:
            raise LedgerError(
                f"run {run_id} cannot be cancelled from status "
                f"{state.run.status.value}; expected waiting_approval"
            )
        batch = state.open_batch
        if batch is None:
            raise LedgerError(
                f"run {run_id} is waiting for approval without an open batch"
            )

        drafts = [
            ApprovalResolvedDraft(
                approval_id=approval.id,
                resolution="denied",
                resolved_by="runtime:cancel",
            )
            for approval in state.pending_approvals
        ]
        for invocation in batch.invocations:
            if invocation.observation_recorded:
                continue
            if invocation.status in {
                ToolInvocationStatus.AWAITING_APPROVAL,
                ToolInvocationStatus.DENIED,
            }:
                drafts.append(
                    ToolInvocationCompletedDraft(
                        tool_call_id=invocation.tool_call_id,
                        tool_name=invocation.tool_name,
                        outcome="denied",
                        observation=(
                            invocation.denied_observation
                            or f"Tool {invocation.tool_name} was not executed: approval was cancelled."
                        ),
                        tool_status="cancelled",
                    )
                )
                continue
            if invocation.status == ToolInvocationStatus.APPROVED:
                drafts.append(
                    ToolInvocationCompletedDraft(
                        tool_call_id=invocation.tool_call_id,
                        tool_name=invocation.tool_name,
                        outcome="interrupted",
                        observation=(
                            f"Tool {invocation.tool_name} was not executed:"
                            " the run was cancelled before it ran."
                        ),
                        tool_status="cancelled",
                    )
                )
                continue
            raise LedgerError(
                f"run {run_id} cannot be cancelled while tool "
                f"{invocation.tool_call_id} is {invocation.status.value}"
            )

        drafts.extend(
            [
                ToolBatchClosedDraft(batch_id=batch.batch_id),
                RunCancelledDraft(reason=reason),
            ]
        )
        await ledger.apply_many(run_id, drafts)
        self._services.tool_broker.release_run_bindings(run_id)
        return RunStatus.CANCELLED

    async def runs(self, limit: int = 20) -> list[AgentRun]:
        return await self._services.ledger.list_runs(limit)

    async def root_runs(self, limit: int = 20) -> list[AgentRun]:
        return await self._services.ledger.list_root_runs(limit)

    async def child_runs(
        self,
        parent_run_id: str,
        *,
        limit: int = 100,
    ) -> list[AgentRun]:
        return await self._services.ledger.list_child_runs(
            parent_run_id,
            limit=limit,
        )

    async def events(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        through_seq: int | None = None,
        limit: int = 200,
    ) -> EventPage:
        return await self._services.ledger.event_page(
            run_id,
            after_seq=after_seq,
            through_seq=through_seq,
            limit=limit,
        )

    async def read_artifact(
        self, run_id: str, artifact_id: str
    ) -> tuple[bytes, str | None]:
        """Return ``(raw_bytes, media_type)`` for a stored artifact.

        Serves image artifacts uploaded as user input (``put_bytes``); those
        carry a concrete ``media_type``. Missing artifacts raise ``KeyError``.
        """
        store = self._services.artifact_store
        return await store.read_bytes_with_meta(run_id, artifact_id)

    async def messages(
        self, run_id: str, *, through_seq: int | None = None
    ) -> list[InferenceMessage]:
        events = await self._services.ledger.list_events(
            run_id, through_seq=through_seq
        )
        return await raw_ledger_messages_from_events(events)

    async def model_context_messages(self, run_id: str) -> list[InferenceMessage]:
        events = await self._services.ledger.list_events(run_id)
        state = await self._services.ledger.run_state(run_id)
        return await project_messages_from_events(
            events,
            allow_open_tool_batch=state.open_batch is not None,
        )

    async def rewrite_audit(self, run_id: str) -> list[dict]:
        events = await self._services.ledger.list_events(run_id)
        audit: list[dict] = []
        active: dict[str, dict] = {}
        for event in events:
            if event.type == "message.rewrite_anchor" and event.kind == "begin":
                record = {
                    "rewrite_id": event.rewrite_id,
                    "middleware": event.middleware,
                    "operation": event.operation,
                    "position": event.position.model_dump()
                    if event.position is not None
                    else None,
                    "suppresses": list(event.suppresses),
                    "replacement_messages": [],
                    "begin_seq": event.seq,
                    "end_seq": None,
                }
                active[event.rewrite_id] = record
                audit.append(record)
            elif event.type == "message.rewrite_message":
                record = active.get(event.rewrite_id)
                if record is not None:
                    record["replacement_messages"].append(
                        {
                            "message_id": event.message_id,
                            "role": event.message.role.value,
                            "content": event.message.content,
                            "tool_call_id": event.message.tool_call_id,
                            "tool_name": event.message.tool_name,
                            "metadata": dict(event.metadata),
                            "seq": event.seq,
                        }
                    )
            elif event.type == "message.rewrite_anchor" and event.kind == "end":
                record = active.pop(event.rewrite_id, None)
                if record is not None:
                    record["end_seq"] = event.seq
        return audit

    async def tools(self) -> list[dict]:
        return await self._services.tool_broker.list_visible_tools("cli")

    async def skills(self) -> list[SkillInfo]:
        manager = self._services.skill_manager
        if manager is None:
            return []
        return manager.to_skill_infos()

    async def pending_approvals(self, run_id: str | None = None) -> list[Approval]:
        return await self._services.ledger.pending_approvals(run_id)

    async def refold(self) -> RefoldStats:
        """Drop the derived projections and rebuild them from the event log.

        Projection schema changes are not data migrations (design rule three);
        this is the rebuild path that makes that rule real.
        """
        return await self._services.ledger.refold()

    async def recover_crashed_runs(
        self, run_id: str | None = None, *, abandon_unstarted: bool = False
    ) -> list[CrashRecoveryReport]:
        """Settle work a dead or force-stopped process left in flight.

        For every RUNNING run (or just ``run_id``): running invocations are
        settled by effect split — retryable effects fail with a crash
        observation, external writes become UNKNOWN — and the run is paused,
        so durable state no longer claims an execution that is not happening.

        When ``abandon_unstarted`` is set (the host/live-manager force-cancel
        path, where the cancellation followed a *user stop*), the open batch's
        unstarted invocations also receive abandoned observations, so a later
        resume cannot run tools from a turn the user already stopped. Plain
        crash recovery leaves them as the batch's resume point.

        v0 has no worker lease, so liveness cannot be proven from the ledger;
        this runs only on explicit request (``knuth recover``) or the host's own
        force-cancel cleanup, never automatically against runs another process
        may still be driving.
        """
        ledger = self._services.ledger
        if run_id is not None:
            candidates = [await ledger.get_run(run_id)]
        else:
            candidates = await ledger.list_runs(limit=1000, status=RunStatus.RUNNING)

        reports: list[CrashRecoveryReport] = []
        for run in candidates:
            if run.status != RunStatus.RUNNING:
                continue
            state = await ledger.run_state(run.id)
            failed = unknown = 0
            drafts = []
            abandoned = []
            if state.open_batch is not None:
                drafts, failed, unknown = crashed_invocation_settlement_drafts(
                    state.open_batch
                )
                if abandon_unstarted:
                    abandoned = self._abandon_unstarted_in_batch(
                        state.open_batch
                    )
                    drafts.extend(abandoned)
            drafts.append(
                RunPausedDraft(reason="recovered after crash; resume to continue")
            )
            await ledger.apply_many(run.id, drafts)
            if failed or abandoned:
                await self._run_after_tool_result_committed(run.id)
            reports.append(
                CrashRecoveryReport(run_id=run.id, failed=failed, unknown=unknown)
            )
        return reports

    @staticmethod
    def _abandon_unstarted_in_batch(batch) -> list[ToolInvocationCompletedDraft]:
        unstarted = batch.by_status(
            ToolInvocationStatus.PROPOSED,
            ToolInvocationStatus.AWAITING_APPROVAL,
            ToolInvocationStatus.APPROVED,
        )
        drafts: list[ToolInvocationCompletedDraft] = []
        for inv in unstarted:
            if inv.observation_recorded:
                continue
            drafts.append(
                ToolInvocationCompletedDraft(
                    tool_call_id=inv.tool_call_id,
                    tool_name=inv.tool_name,
                    outcome="interrupted",
                    observation=(
                        f"Tool {inv.tool_name} was not executed: the user stopped"
                        " this turn before it ran."
                    ),
                    tool_status="abandoned",
                )
            )
        return drafts


class _DemoInferenceClient:
    model = "knuth-demo"

    async def stream(self, messages, tools, config, runtime=None):
        yield InferenceGenerationCompleted(
            generation_id="demo-generation",
            seq=1,
            run_id=config.run_id,
            message=InferenceMessage(
                role=InferenceRole.ASSISTANT,
                content="Knuth demo runtime is configured.",
            ),
        )


def _build_tool_registry(
    *,
    include_default_tools: bool,
    enable_plugins: bool,
) -> ToolRegistry:
    if include_default_tools:
        return create_default_registry(enable_entry_point_discovery=enable_plugins)
    return ToolRegistry(enable_entry_point_discovery=enable_plugins)


def _default_message_middlewares() -> list[MessageMiddleware]:
    return [
        ObservationCondensationMiddleware(),
        ContextCompactionMiddleware(),
    ]


def _skill_manager(skill_config: SkillRuntimeConfig | None) -> SkillManager:
    config = skill_config or SkillRuntimeConfig()
    manager = SkillManager([*config.roots, builtin_skill_root()])
    manager.refresh_if_dirty()
    return manager


def _compose_section_providers(
    section_providers: list[SystemSectionProvider] | None,
    skill_manager: SkillManager | None,
) -> list[SystemSectionProvider] | None:
    sections = list(section_providers or [])
    if skill_manager is not None:
        sections.append(SkillSystemSectionProvider())
    return sections or None


def _compose_message_middlewares(
    message_middlewares: list[MessageMiddleware] | None,
    skill_manager: SkillManager | None,
) -> list[MessageMiddleware]:
    middlewares = (
        list(message_middlewares)
        if message_middlewares is not None
        else _default_message_middlewares()
    )
    if skill_manager is not None:
        middlewares.append(SkillReminderMiddleware(skill_manager))
    return middlewares


def _skill_hot_reload_service(
    skill_config: SkillRuntimeConfig | None,
    skill_manager: SkillManager,
) -> SkillHotReloadService | None:
    config = skill_config or SkillRuntimeConfig()
    if not config.hot_reload:
        return None
    return SkillHotReloadService(
        skill_manager,
        debounce_ms=config.hot_reload_debounce_ms,
    )


def build_sqlite_runtime(
    *,
    inference_client,
    inference_config: InferenceConfig,
    db_path: Path | str | None = None,
    section_providers: list[SystemSectionProvider] | None = None,
    message_middlewares: list[MessageMiddleware] | None = None,
    tool_providers: Iterable[ToolProvider] = (),
    include_default_tools: bool = True,
    redactor: EventRedactor | None = None,
    enable_plugins: bool = False,
    debug_sink_dir: Path | str | None = None,
    skill_config: SkillRuntimeConfig | None = None,
    artifact_root: Path | str | None = None,
    policy_engine: ToolPolicyEngine | None = None,
    tool_names_for_run: ToolNamesForRun | None = None,
) -> AgentRuntime:
    # Redaction is a v0 security floor (design §8): the ledger is append-only,
    # so secrets must be stripped before apply. Default on; pass a custom
    # redactor to change what counts as a secret.
    redactor = redactor or RegexSecretRedactor()
    ledger = SQLiteRunLedger(db_path or Path("~/.knuth/knuth.db"), redactor=redactor)
    artifact_redactor = (
        redactor if isinstance(redactor, RegexSecretRedactor) else RegexSecretRedactor()
    )
    store_root = (
        Path(artifact_root)
        if artifact_root is not None
        else _default_artifact_root(db_path)
    )
    artifact_store = FilesystemArtifactStore(store_root, redactor=artifact_redactor)
    registry = _build_tool_registry(
        include_default_tools=include_default_tools,
        enable_plugins=enable_plugins,
    )
    registry.add_provider(RLMToolProvider(ledger, artifact_store))
    skill_manager = _skill_manager(skill_config)
    skill_hot_reload_service = _skill_hot_reload_service(skill_config, skill_manager)
    registry.add_provider(SkillToolProvider(skill_manager))
    for provider in tool_providers:
        registry.add_provider(provider)
    broker = ToolBroker(
        registry,
        policy_engine=(
            policy_engine if policy_engine is not None else PolicyEngine()
        ),
        artifact_sink_provider=artifact_store,
        tool_names_for_run=tool_names_for_run,
        result_cache=SQLiteToolResultCache(ledger.db_path),
    )
    message_middleware_runner = MessageMiddlewareRunner(
        ledger,
        _compose_message_middlewares(message_middlewares, skill_manager),
    )
    services = RuntimeServices(
        inference_client=inference_client,
        tool_broker=broker,
        ledger=ledger,
        artifact_store=artifact_store,
        message_middleware_runner=message_middleware_runner,
        projection_checkpoint_writer=ProjectionCheckpointWriter(ledger),
        skill_manager=skill_manager,
        skill_hot_reload_service=skill_hot_reload_service,
        context_builder=ContextBuilder(
            ledger,
            broker,
            section_providers=_compose_section_providers(
                section_providers, skill_manager
            ),
            redactor=redactor if isinstance(redactor, ContextRedactor) else None,
            artifact_store=artifact_store,
        ),
    )
    default_listeners: tuple[RuntimeEventListener, ...] = ()
    if debug_sink_dir is not None:
        default_listeners = (DebugEventSink(debug_sink_dir),)
    return AgentRuntime(
        services=services,
        inference_config=inference_config,
        default_listeners=default_listeners,
    )


async def build_default_runtime(db_path: Path | str | None = None) -> AgentRuntime:
    """Build a demo/test runtime without agent-specific configuration policy."""
    return build_sqlite_runtime(
        inference_client=_DemoInferenceClient(),
        inference_config=InferenceConfig(),
        db_path=db_path,
    )


def build_memory_runtime(
    inference_client,
    inference_config: InferenceConfig,
    ledger: RunLedger | None = None,
    tool_broker: ToolBroker | None = None,
    section_providers: list[SystemSectionProvider] | None = None,
    message_middlewares: list[MessageMiddleware] | None = None,
    tool_providers: Iterable[ToolProvider] = (),
    include_default_tools: bool = True,
    skill_config: SkillRuntimeConfig | None = None,
    artifact_root: Path | str | None = None,
    policy_engine: ToolPolicyEngine | None = None,
    tool_names_for_run: ToolNamesForRun | None = None,
) -> AgentRuntime:
    ledger = ledger or MemoryRunLedger()
    artifact_store = FilesystemArtifactStore(
        Path(artifact_root)
        if artifact_root is not None
        else Path(tempfile.mkdtemp(prefix="knuth-artifacts-")),
        redactor=RegexSecretRedactor(),
    )
    skill_manager = _skill_manager(skill_config)
    skill_hot_reload_service = _skill_hot_reload_service(skill_config, skill_manager)
    if tool_broker is None:
        registry = _build_tool_registry(
            include_default_tools=include_default_tools,
            enable_plugins=False,
        )
        registry.add_provider(RLMToolProvider(ledger, artifact_store))
        registry.add_provider(SkillToolProvider(skill_manager))
        for provider in tool_providers:
            registry.add_provider(provider)
        tool_broker = ToolBroker(
            registry,
            policy_engine=(
                policy_engine if policy_engine is not None else PolicyEngine()
            ),
            artifact_sink_provider=artifact_store,
            tool_names_for_run=tool_names_for_run,
            result_cache=MemoryToolResultCache(),
        )
    else:
        if policy_engine is not None:
            raise ValueError(
                "policy_engine cannot be supplied together with tool_broker"
            )
        if tool_names_for_run is not None:
            raise ValueError(
                "tool_names_for_run cannot be supplied together with tool_broker"
            )
        if tool_broker.artifact_sink_provider is None:
            tool_broker.artifact_sink_provider = artifact_store
        if tool_broker.result_cache is None:
            tool_broker.result_cache = MemoryToolResultCache()
        tool_broker.registry.add_provider(RLMToolProvider(ledger, artifact_store))
        tool_broker.registry.add_provider(SkillToolProvider(skill_manager))
    message_middleware_runner = MessageMiddlewareRunner(
        ledger,
        _compose_message_middlewares(message_middlewares, skill_manager),
    )
    services = RuntimeServices(
        inference_client=inference_client,
        tool_broker=tool_broker,
        ledger=ledger,
        artifact_store=artifact_store,
        message_middleware_runner=message_middleware_runner,
        projection_checkpoint_writer=ProjectionCheckpointWriter(ledger),
        skill_manager=skill_manager,
        skill_hot_reload_service=skill_hot_reload_service,
        context_builder=ContextBuilder(
            ledger,
            tool_broker,
            section_providers=_compose_section_providers(
                section_providers, skill_manager
            ),
            artifact_store=artifact_store,
        ),
    )
    return AgentRuntime(services=services, inference_config=inference_config)


def _default_artifact_root(db_path: Path | str | None) -> Path:
    if db_path is None:
        return Path("~/.knuth/artifacts")
    return Path(db_path).expanduser().parent / "artifacts"

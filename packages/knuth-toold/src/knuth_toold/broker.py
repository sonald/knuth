from __future__ import annotations

from typing import Any, Protocol

import anyio
from jsonschema import ValidationError, validate

from knuth.core.artifacts import ArtifactSinkProvider
from knuth.core.interrupts import InterruptSignal
from knuth.core.invocations import (
    EXTERNAL_EFFECTS,
    ToolCallDecision,
    ToolEffect,
    ToolInvocation,
    ToolRisk,
)
from knuth.core.tools import ToolExecutionResult, ToolResult
from knuth.core.types import ErrorInfo, KnuthModel

from knuth_toold.base import ToolManifest, ToolRuntimeContext
from knuth_toold.registry import ToolBinding, ToolCatalogSnapshot, ToolRegistry


class ToolBindingError(RuntimeError):
    """A planned call no longer resolves to its model-request binding."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class PolicyDecision(KnuthModel):
    decision: ToolCallDecision
    error: ErrorInfo | None = None
    approval_title: str | None = None
    approval_reason: str | None = None


class PolicyEngine(Protocol):
    async def evaluate_tool_call(
        self,
        run_id: str,
        manifest: ToolManifest,
        args: dict[str, Any],
    ) -> PolicyDecision:
        ...


class AllowAllPolicy:
    async def evaluate_tool_call(
        self,
        run_id: str,
        manifest: ToolManifest,
        args: dict[str, Any],
    ) -> PolicyDecision:
        return PolicyDecision(decision=ToolCallDecision.ALLOWED)


class ToolProposal(KnuthModel):
    """Outcome of proposing one tool call: policy decision plus manifest facts."""

    tool_name: str
    decision: ToolCallDecision
    effect: ToolEffect = ToolEffect.READ
    risk: ToolRisk = ToolRisk.LOW
    error: ErrorInfo | None = None
    approval_title: str | None = None
    approval_reason: str | None = None


class ToolBroker:
    """Runtime-facing gateway for tool workflow.

    ``propose`` is a pure decision (registry + schema + policy); approval state
    lives in the ledger, never here, so proposing is safely repeatable.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        policy_engine: PolicyEngine | None = None,
        artifact_sink_provider: ArtifactSinkProvider | None = None,
    ) -> None:
        self.registry = registry
        self.policy_engine = policy_engine or AllowAllPolicy()
        self.artifact_sink_provider = artifact_sink_provider

    async def list_visible_tools(self, run_id: str) -> list[dict[str, Any]]:
        return (await self.catalog_snapshot(run_id)).specs()

    async def catalog_snapshot(self, run_id: str) -> ToolCatalogSnapshot:
        return await self.registry.snapshot(run_id)

    async def propose(
        self,
        invocation: ToolInvocation,
    ) -> ToolProposal:
        snapshot = await self.catalog_snapshot(invocation.run_id)
        try:
            binding = snapshot.get(invocation.tool_name)
        except KeyError:
            return ToolProposal(
                tool_name=invocation.tool_name,
                decision=ToolCallDecision.DENIED,
                error=ErrorInfo(
                    code="tool_not_found",
                    message=f"Tool not found: {invocation.tool_name}",
                    retryable=False,
                ),
            )
        self._require_planned_binding(invocation, binding)
        manifest = binding.manifest
        try:
            validate(instance=invocation.args, schema=manifest.parameters)
        except ValidationError as exc:
            return ToolProposal(
                tool_name=invocation.tool_name,
                decision=ToolCallDecision.DENIED,
                effect=manifest.effect,
                risk=manifest.risk,
                error=ErrorInfo(
                    code="invalid_tool_arguments",
                    message=exc.message,
                    retryable=True,
                ),
            )
        decision = await self.policy_engine.evaluate_tool_call(
            run_id=invocation.run_id,
            manifest=manifest,
            args=invocation.args,
        )
        return ToolProposal(
            tool_name=invocation.tool_name,
            decision=decision.decision,
            effect=manifest.effect,
            risk=manifest.risk,
            error=decision.error,
            approval_title=decision.approval_title,
            approval_reason=decision.approval_reason,
        )

    async def resolve_binding(self, invocation: ToolInvocation) -> ToolBinding:
        snapshot = await self.catalog_snapshot(invocation.run_id)
        try:
            binding = snapshot.get(invocation.tool_name)
        except KeyError:
            binding = None
        if (
            binding is not None
            and invocation.binding_digest is not None
            and binding.digest == invocation.binding_digest
        ):
            return binding
        retained = (
            self.registry.retained_binding(
                invocation.run_id,
                invocation.tool_name,
                invocation.binding_digest,
            )
            if invocation.binding_digest is not None
            else None
        )
        if retained is not None:
            return retained
        if binding is None:
            raise ToolBindingError(
                "tool_binding_unavailable",
                f"Tool binding is no longer available: {invocation.tool_name}",
            )
        self._require_planned_binding(invocation, binding)
        return binding

    def release_run_bindings(self, run_id: str) -> None:
        self.registry.release_run(run_id)

    async def awaits_external_result(
        self, invocation: ToolInvocation, binding: ToolBinding
    ) -> bool:
        self._require_planned_binding(invocation, binding)
        method = getattr(binding.provider, "awaits_external_result", None)
        if method is None:
            return False
        return bool(await method(invocation))

    async def execute(
        self,
        invocation: ToolInvocation,
        binding: ToolBinding,
        signal: InterruptSignal | None = None,
    ) -> ToolExecutionResult:
        """Execute one approved tool call and report a cooperative outcome.

        The signal is handed to the tool so it can stop at its own safe point.
        A tool may return a plain ``ToolResult`` (normalized to succeeded/failed)
        or a richer ``ToolExecutionResult``. Routing of a raised exception
        depends on the signal: a user-stop cancellation is not the tool's own
        failure, so non-external tools fall back to ``interrupted`` while
        external-write/dangerous tools fall back to ``unknown``.
        """
        self._require_planned_binding(invocation, binding)
        manifest = binding.manifest
        provider = binding.provider
        try:
            artifact_sink = (
                self.artifact_sink_provider.sink_for(
                    invocation.run_id,
                    invocation.tool_call_id,
                )
                if self.artifact_sink_provider is not None
                else None
            )
        except ValueError as exc:
            # An unsafe run_id / tool_call_id (e.g. a provider-issued call id
            # with a path separator) must surface as a structured tool failure,
            # not an unhandled error out of execute().
            return ToolExecutionResult.failed(
                ToolResult.from_error("artifact_sink_unavailable", str(exc))
            )
        ctx = ToolRuntimeContext(
            run_id=invocation.run_id,
            tool_call_id=invocation.tool_call_id,
            interrupt_signal=signal,
            artifacts=artifact_sink,
        )
        # Cooperation, not preemption (design R4): poll-friendly tools observe
        # ``signal.interrupted`` and return their own outcome; single-blocking
        # tools bind the signal themselves (e.g. the shell tool waking its
        # subprocess). The broker does not impose a cancel scope, which would
        # rob a cooperative tool of the chance to report a precise outcome.
        try:
            if manifest.timeout_s is not None:
                with anyio.fail_after(manifest.timeout_s):
                    raw = await provider.call_tool(invocation, ctx)
            else:
                raw = await provider.call_tool(invocation, ctx)
        except TimeoutError:
            return ToolExecutionResult.failed(
                ToolResult.from_error(
                    "tool_timeout",
                    f"Tool {invocation.tool_name} timed out after"
                    f" {manifest.timeout_s}s",
                    retryable=True,
                )
            )
        except anyio.get_cancelled_exc_class():
            # A real cancellation here is always a force-stop or teardown:
            # graceful interrupt only sets the signal, it never cancels the tool
            # task (verified: no graceful scope-cancel touches tool execution).
            # ADR-007 §9 forbids forging a clean interrupted outcome on force
            # stop, and the loop's interrupt collapse is shielded — so converting
            # this to ``interrupted`` would write a clean INTERRUPTED collapse
            # *during a force stop*. Propagate instead; the host/recovery path
            # settles durable state conservatively (UNKNOWN for external writes,
            # crash-failed otherwise) and abandons the rest of the batch.
            raise
        except Exception as exc:
            # A tool that surfaced a *non-cancellation* error while a stop was in
            # flight is not itself a failure: fall back by effect
            # (external/dangerous -> UNKNOWN, otherwise -> interrupted). This is
            # the cooperative graceful path, e.g. a tool that caught its own
            # wakeup and re-raised a domain error.
            if signal is not None and signal.interrupted:
                return self._interrupt_fallback(manifest, exc)
            return ToolExecutionResult.failed(
                ToolResult.from_error(exc.__class__.__name__, str(exc))
            )
        return self._normalize(raw)

    @staticmethod
    def _require_planned_binding(
        invocation: ToolInvocation, binding: ToolBinding
    ) -> None:
        if invocation.binding_digest is None:
            raise ToolBindingError(
                "tool_binding_missing",
                f"Tool call {invocation.tool_call_id} has no frozen binding digest",
            )
        if invocation.binding_digest != binding.digest:
            raise ToolBindingError(
                "tool_binding_changed",
                f"Tool binding changed after planning: {invocation.tool_name}",
            )

    @staticmethod
    def _normalize(raw: ToolResult | ToolExecutionResult) -> ToolExecutionResult:
        if isinstance(raw, ToolExecutionResult):
            return raw
        return (
            ToolExecutionResult.succeeded(raw)
            if raw.ok
            else ToolExecutionResult.failed(raw)
        )

    @staticmethod
    def _interrupt_fallback(
        manifest: ToolManifest, exc: BaseException
    ) -> ToolExecutionResult:
        if manifest.effect in EXTERNAL_EFFECTS:
            return ToolExecutionResult.unknown(
                reason=(
                    f"{manifest.name} was interrupted by user stop and could not"
                    " confirm whether its external side effect happened"
                    f" ({exc.__class__.__name__})"
                )
            )
        # A user stop is not the tool's own failure; default to interrupted.
        return ToolExecutionResult.interrupted(
            f"Tool {manifest.name} was interrupted by the user before it could"
            " report a result.",
            tool_status="interrupted",
        )

from __future__ import annotations

import hashlib
import json
import inspect
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import anyio
from jsonschema import ValidationError, validate
from pydantic import Field

from knuth.core.artifacts import ArtifactSinkProvider
from knuth.core.interrupts import InterruptSignal
from knuth.core.invocations import (
    EXTERNAL_EFFECTS,
    ToolCallDecision,
    ToolEffect,
    ToolInvocation,
    ToolRisk,
)
from knuth.core.tools import (
    ToolExecutionOutcome,
    ToolExecutionResult,
    ToolResult,
)
from knuth.core.types import ErrorInfo, KnuthModel

from knuth_toold.base import ToolRuntimeContext
from knuth_toold.cache import (
    ToolCacheDescriptor,
    ToolResultCache,
)
from knuth_toold.registry import ToolBinding, ToolCatalogSnapshot, ToolRegistry

ToolNamesForRun = Callable[
    [str],
    frozenset[str] | None | Awaitable[frozenset[str] | None],
]


def _audit_digest(label: str) -> str:
    encoded = json.dumps(
        {"policy": label},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ToolBindingError(RuntimeError):
    """A planned call no longer resolves to its model-request binding."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ToolPolicyError(RuntimeError):
    """Trusted policy state could not be evaluated safely."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class PolicyDecision(KnuthModel):
    decision: ToolCallDecision
    effect: ToolEffect
    risk: ToolRisk
    decision_source: str = Field(min_length=1)
    decision_reason: str = Field(min_length=1)
    policy_digest: str = Field(min_length=1)
    error: ErrorInfo | None = None
    approval_title: str | None = None
    approval_reason: str | None = None


class PolicyEngine(Protocol):
    async def evaluate_tool_call(
        self,
        run_id: str,
        binding: ToolBinding,
        args: dict[str, Any],
    ) -> PolicyDecision:
        ...

    async def check_hard_denial(
        self,
        run_id: str,
        binding: ToolBinding,
        args: dict[str, Any],
    ) -> PolicyDecision | None:
        ...


class AllowAllPolicy:
    async def evaluate_tool_call(
        self,
        run_id: str,
        binding: ToolBinding,
        args: dict[str, Any],
    ) -> PolicyDecision:
        manifest = binding.manifest
        return PolicyDecision(
            decision=ToolCallDecision.ALLOWED,
            effect=manifest.effect,
            risk=manifest.risk,
            decision_source="host_allow_all",
            decision_reason="the host explicitly installed AllowAllPolicy",
            policy_digest=_audit_digest("host_allow_all:v1"),
        )

    async def check_hard_denial(
        self,
        run_id: str,
        binding: ToolBinding,
        args: dict[str, Any],
    ) -> PolicyDecision | None:
        return None


class _AskUnknownPolicy:
    """Fail-safe broker default for hosts that did not install a policy."""

    async def evaluate_tool_call(
        self,
        run_id: str,
        binding: ToolBinding,
        args: dict[str, Any],
    ) -> PolicyDecision:
        return PolicyDecision(
            decision=ToolCallDecision.REQUIRES_APPROVAL,
            effect=ToolEffect.DANGEROUS,
            risk=ToolRisk.HIGH,
            decision_source="unknown_binding",
            decision_reason="the host did not install a trusted rule for this binding",
            policy_digest=_audit_digest("ask_unknown:v1"),
            approval_title=f"Approve untrusted tool call: {binding.manifest.name}",
            approval_reason="Unknown tool bindings require explicit approval.",
        )

    async def check_hard_denial(
        self,
        run_id: str,
        binding: ToolBinding,
        args: dict[str, Any],
    ) -> PolicyDecision | None:
        return None


class ToolProposal(KnuthModel):
    """Auditable proposal outcome produced from one frozen binding."""

    tool_name: str
    decision: ToolCallDecision
    effect: ToolEffect = ToolEffect.READ
    risk: ToolRisk = ToolRisk.LOW
    decision_source: str = Field(min_length=1)
    decision_reason: str = Field(min_length=1)
    policy_digest: str = Field(min_length=1)
    binding_digest: str | None = None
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
        tool_names_for_run: ToolNamesForRun | None = None,
        result_cache: ToolResultCache | None = None,
    ) -> None:
        self.registry = registry
        self.policy_engine = (
            policy_engine if policy_engine is not None else _AskUnknownPolicy()
        )
        self.artifact_sink_provider = artifact_sink_provider
        self._tool_names_for_run = tool_names_for_run
        self.result_cache = result_cache

    async def list_visible_tools(self, run_id: str) -> list[dict[str, Any]]:
        return (await self.catalog_snapshot(run_id)).specs()

    async def catalog_snapshot(self, run_id: str) -> ToolCatalogSnapshot:
        snapshot = await self.registry.snapshot(run_id)
        allowed = await self._allowed_tool_names(run_id)
        if allowed is None:
            return snapshot
        return ToolCatalogSnapshot(
            bindings=tuple(
                binding
                for binding in snapshot.bindings
                if binding.manifest.name in allowed
            )
        )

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
                effect=ToolEffect.DANGEROUS,
                risk=ToolRisk.HIGH,
                decision_source="registry",
                decision_reason="the planned tool binding is unavailable",
                policy_digest=_audit_digest("registry_tool_not_found:v1"),
                binding_digest=invocation.binding_digest,
                error=ErrorInfo(
                    code="tool_not_found",
                    message=f"Tool not found: {invocation.tool_name}",
                    retryable=False,
                ),
            )
        self._require_planned_binding(invocation, binding)
        manifest = binding.manifest
        if manifest.max_arguments_bytes is not None:
            arguments_bytes = len(
                json.dumps(
                    invocation.args,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
            if arguments_bytes > manifest.max_arguments_bytes:
                return ToolProposal(
                    tool_name=invocation.tool_name,
                    decision=ToolCallDecision.DENIED,
                    effect=ToolEffect.DANGEROUS,
                    risk=ToolRisk.HIGH,
                    decision_source="schema",
                    decision_reason="arguments exceed the frozen tool payload limit",
                    policy_digest=_audit_digest("frozen_payload_limit:v1"),
                    binding_digest=binding.digest,
                    error=ErrorInfo(
                        code="payload_too_large",
                        message=(
                            f"tool arguments are {arguments_bytes} bytes; limit is "
                            f"{manifest.max_arguments_bytes} bytes"
                        ),
                        retryable=True,
                    ),
                )
        try:
            validate(instance=invocation.args, schema=manifest.parameters)
        except ValidationError as exc:
            return ToolProposal(
                tool_name=invocation.tool_name,
                decision=ToolCallDecision.DENIED,
                effect=ToolEffect.DANGEROUS,
                risk=ToolRisk.HIGH,
                decision_source="schema",
                decision_reason="arguments do not satisfy the frozen tool schema",
                policy_digest=_audit_digest("frozen_schema_validation:v1"),
                binding_digest=binding.digest,
                error=ErrorInfo(
                    code="invalid_tool_arguments",
                    message=exc.message,
                    retryable=True,
                ),
            )
        try:
            decision = await self.policy_engine.evaluate_tool_call(
                run_id=invocation.run_id,
                binding=binding,
                args=invocation.args,
            )
        except Exception as exc:
            raise ToolPolicyError(
                "tool_policy_unavailable",
                f"Tool policy could not be evaluated: {type(exc).__name__}",
            ) from exc
        return ToolProposal(
            tool_name=invocation.tool_name,
            decision=decision.decision,
            effect=decision.effect,
            risk=decision.risk,
            decision_source=decision.decision_source,
            decision_reason=decision.decision_reason,
            policy_digest=decision.policy_digest,
            binding_digest=binding.digest,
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
        allowed = await self._allowed_tool_names(invocation.run_id)
        if retained is not None and (
            allowed is None or retained.manifest.name in allowed
        ):
            return retained
        if binding is None:
            raise ToolBindingError(
                "tool_binding_unavailable",
                f"Tool binding is no longer available: {invocation.tool_name}",
            )
        self._require_planned_binding(invocation, binding)
        return binding

    async def _allowed_tool_names(self, run_id: str) -> frozenset[str] | None:
        if self._tool_names_for_run is None:
            return None
        names = self._tool_names_for_run(run_id)
        if inspect.isawaitable(names):
            names = await names
        if names is None:
            return None
        return frozenset(names)

    async def check_hard_denial(
        self,
        invocation: ToolInvocation,
        binding: ToolBinding,
    ) -> PolicyDecision | None:
        """Re-evaluate only non-bypassable deny rules before side effects."""
        self._require_planned_binding(invocation, binding)
        checker = getattr(self.policy_engine, "check_hard_denial", None)
        if checker is None:
            raise ToolPolicyError(
                "tool_policy_recheck_unsupported",
                "Tool policy does not support execution-time hard-deny checks",
            )
        try:
            decision = await checker(
                run_id=invocation.run_id,
                binding=binding,
                args=invocation.args,
            )
        except Exception as exc:
            raise ToolPolicyError(
                "tool_policy_recheck_unavailable",
                f"Hard-deny policy could not be evaluated: {type(exc).__name__}",
            ) from exc
        if decision is not None and decision.decision != ToolCallDecision.DENIED:
            raise ToolPolicyError(
                "invalid_hard_denial_result",
                "Hard-deny recheck returned a non-denied decision",
            )
        return decision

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
        cache_key = await self._cache_key(invocation, binding)
        if cache_key is not None and self.result_cache is not None:
            try:
                cached = await self.result_cache.get(cache_key)
            except Exception:
                cached = None
            if cached is not None and self._cacheable_result(cached):
                return ToolExecutionResult(
                    outcome=ToolExecutionOutcome.SUCCEEDED,
                    result=cached,
                    tool_status="cache_hit",
                )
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
                return self._interrupt_fallback(
                    invocation.tool_name, invocation.effect, exc
                )
            return ToolExecutionResult.failed(
                ToolResult.from_error(exc.__class__.__name__, str(exc))
            )
        normalized = self._normalize(raw)
        if (
            cache_key is not None
            and self.result_cache is not None
            and normalized.outcome == ToolExecutionOutcome.SUCCEEDED
            and normalized.result is not None
            and self._cacheable_result(normalized.result)
        ):
            try:
                await self.result_cache.put(cache_key, normalized.result)
            except Exception:
                pass
        return normalized

    async def _cache_key(
        self,
        invocation: ToolInvocation,
        binding: ToolBinding,
    ) -> str | None:
        if (
            self.result_cache is None
            or not binding.manifest.cacheable
            or invocation.effect != ToolEffect.PURE
            or binding.manifest.effect != ToolEffect.PURE
            or not invocation.policy_digest
        ):
            return None
        method = getattr(binding.provider, "cache_descriptor", None)
        if method is None:
            return None
        try:
            descriptor = method(invocation)
            if inspect.isawaitable(descriptor):
                descriptor = await descriptor
        except Exception:
            return None
        if not isinstance(descriptor, ToolCacheDescriptor):
            return None
        try:
            encoded = json.dumps(
                {
                    "version": 1,
                    "binding_digest": binding.digest,
                    "args": invocation.args,
                    "scope": descriptor.scope,
                    "dependency_fingerprint": descriptor.dependency_fingerprint,
                    "policy_digest": invocation.policy_digest,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except (TypeError, ValueError):
            return None
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _cacheable_result(result: ToolResult) -> bool:
        if (
            not result.ok
            or result.error is not None
            or result.artifacts
            or result.data is not None
        ):
            return False
        try:
            return len(result.model_dump_json().encode("utf-8")) <= 64 * 1024
        except (TypeError, ValueError):
            return False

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
        tool_name: str, effect: ToolEffect, exc: BaseException
    ) -> ToolExecutionResult:
        if effect in EXTERNAL_EFFECTS:
            return ToolExecutionResult.unknown(
                reason=(
                    f"{tool_name} was interrupted by user stop and could not"
                    " confirm whether its external side effect happened"
                    f" ({exc.__class__.__name__})"
                )
            )
        # A user stop is not the tool's own failure; default to interrupted.
        return ToolExecutionResult.interrupted(
            f"Tool {tool_name} was interrupted by the user before it could"
            " report a result.",
            tool_status="interrupted",
        )

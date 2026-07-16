from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

import anyio

from knuth.core.invocations import ToolCallDecision, ToolEffect, ToolRisk
from knuth.core.types import ErrorInfo
from knuth_toold.broker import PolicyDecision
from knuth_toold.registry import ToolBinding

AutoClassifier = Callable[
    [str, ToolBinding, dict[str, Any], str],
    Awaitable[tuple[bool | None, str]],
]
HardDenyChecker = Callable[
    [str, ToolBinding, dict[str, Any]],
    Awaitable[tuple[str | None, str]],
]


@dataclass(frozen=True, slots=True)
class ToolPolicyRule:
    """Host-owned classification for one exact provider identity and tool."""

    provider_identity: str
    tool_name: str
    decision: ToolCallDecision
    effect: ToolEffect
    risk: ToolRisk
    reason: str
    auto_eligible: bool = False

    def __post_init__(self) -> None:
        if not self.provider_identity or not self.tool_name or not self.reason:
            raise ValueError("policy rule identity, tool name, and reason are required")
        if self.auto_eligible and self.decision != ToolCallDecision.REQUIRES_APPROVAL:
            raise ValueError(
                "only requires_approval rules can be eligible for Auto Mode"
            )


class PolicyEngine:
    """Host-owned tool policy with conservative unknown-tool semantics.

    Provider manifests remain model/execution metadata.  Permission facts come
    only from the exact rules below.  Optional Auto Mode classification runs
    after hard deny and explicit ask rules; any timeout, error, or uncertainty
    falls back to the durable manual-approval path.
    """

    def __init__(
        self,
        *,
        additional_rules: Iterable[ToolPolicyRule] = (),
        permission_mode: Literal["manual", "auto"] = "manual",
        auto_classifier: AutoClassifier | None = None,
        auto_classifier_timeout_s: float = 2.0,
        hard_deny_checker: HardDenyChecker | None = None,
        policy_version: str = "knuth-host-policy:v1",
    ) -> None:
        if permission_mode not in {"manual", "auto"}:
            raise ValueError("permission_mode must be manual or auto")
        if auto_classifier_timeout_s <= 0:
            raise ValueError("auto_classifier_timeout_s must be positive")
        if not policy_version:
            raise ValueError("policy_version is required")

        rules = {_rule_key(rule): rule for rule in _default_rules()}
        for rule in additional_rules:
            rules[_rule_key(rule)] = rule
        self._rules = rules
        self._permission_mode = permission_mode
        self._auto_classifier = auto_classifier
        self._auto_classifier_timeout_s = auto_classifier_timeout_s
        self._hard_deny_checker = hard_deny_checker
        self._policy_digest = _policy_digest(
            policy_version=policy_version,
            permission_mode=permission_mode,
            rules=rules.values(),
            has_auto_classifier=auto_classifier is not None,
            has_hard_deny_checker=hard_deny_checker is not None,
        )

    async def evaluate_tool_call(
        self,
        run_id: str,
        binding: ToolBinding,
        args: dict[str, Any],
    ) -> PolicyDecision:
        hard_denial, policy_digest = await self._dynamic_hard_denial(
            run_id, binding, args
        )
        if hard_denial is not None:
            return hard_denial

        rule = self._rules.get((binding.provider_identity, binding.manifest.name))
        if rule is None:
            return self._decision(
                binding,
                decision=ToolCallDecision.REQUIRES_APPROVAL,
                effect=ToolEffect.DANGEROUS,
                risk=ToolRisk.HIGH,
                source="unknown_binding",
                reason=(
                    "the binding has no trusted host rule; unknown tools require"
                    " explicit approval"
                ),
                policy_digest=policy_digest,
            )

        if rule.decision != ToolCallDecision.REQUIRES_APPROVAL:
            return self._decision(
                binding,
                decision=rule.decision,
                effect=rule.effect,
                risk=rule.risk,
                source="host_rule",
                reason=rule.reason,
                policy_digest=policy_digest,
            )

        if self._permission_mode != "auto" or not rule.auto_eligible:
            return self._decision(
                binding,
                decision=ToolCallDecision.REQUIRES_APPROVAL,
                effect=rule.effect,
                risk=rule.risk,
                source="host_rule",
                reason=rule.reason,
                policy_digest=policy_digest,
            )

        if self._auto_classifier is None:
            return self._decision(
                binding,
                decision=ToolCallDecision.REQUIRES_APPROVAL,
                effect=rule.effect,
                risk=rule.risk,
                source="manual_fallback",
                reason="Auto Mode has no classifier; manual approval is required",
                policy_digest=policy_digest,
            )

        try:
            with anyio.fail_after(self._auto_classifier_timeout_s):
                allowed, reason = await self._auto_classifier(
                    run_id, binding, args, policy_digest
                )
        except Exception:
            return self._decision(
                binding,
                decision=ToolCallDecision.REQUIRES_APPROVAL,
                effect=rule.effect,
                risk=rule.risk,
                source="manual_fallback",
                reason="Auto Mode classification was unavailable; manual approval is required",
                policy_digest=policy_digest,
            )

        if allowed is True:
            return self._decision(
                binding,
                decision=ToolCallDecision.ALLOWED,
                effect=rule.effect,
                risk=rule.risk,
                source="auto_classifier",
                reason=reason or "Auto Mode classifier allowed this call",
                policy_digest=policy_digest,
            )
        return self._decision(
            binding,
            decision=ToolCallDecision.REQUIRES_APPROVAL,
            effect=rule.effect,
            risk=rule.risk,
            source="manual_fallback",
            reason=reason or "Auto Mode classifier was uncertain",
            policy_digest=policy_digest,
        )

    async def check_hard_denial(
        self,
        run_id: str,
        binding: ToolBinding,
        args: dict[str, Any],
    ) -> PolicyDecision | None:
        dynamic, policy_digest = await self._dynamic_hard_denial(run_id, binding, args)
        if dynamic is not None:
            return dynamic
        rule = self._rules.get((binding.provider_identity, binding.manifest.name))
        if rule is None or rule.decision != ToolCallDecision.DENIED:
            return None
        return self._decision(
            binding,
            decision=ToolCallDecision.DENIED,
            effect=rule.effect,
            risk=rule.risk,
            source="host_rule",
            reason=rule.reason,
            policy_digest=policy_digest,
        )

    async def _dynamic_hard_denial(
        self,
        run_id: str,
        binding: ToolBinding,
        args: dict[str, Any],
    ) -> tuple[PolicyDecision | None, str]:
        if self._hard_deny_checker is None:
            return None, self._policy_digest
        reason, hard_rules_digest = await self._hard_deny_checker(run_id, binding, args)
        if not hard_rules_digest:
            raise ValueError("hard deny checker must return a non-empty rules digest")
        policy_digest = _combined_policy_digest(self._policy_digest, hard_rules_digest)
        if reason is None:
            return None, policy_digest
        return (
            self._decision(
                binding,
                decision=ToolCallDecision.DENIED,
                effect=ToolEffect.DANGEROUS,
                risk=ToolRisk.HIGH,
                source="hard_rule",
                reason=reason,
                policy_digest=policy_digest,
            ),
            policy_digest,
        )

    def _decision(
        self,
        binding: ToolBinding,
        *,
        decision: ToolCallDecision,
        effect: ToolEffect,
        risk: ToolRisk,
        source: str,
        reason: str,
        policy_digest: str,
    ) -> PolicyDecision:
        approval = decision == ToolCallDecision.REQUIRES_APPROVAL
        denied = decision == ToolCallDecision.DENIED
        return PolicyDecision(
            decision=decision,
            effect=effect,
            risk=risk,
            decision_source=source,
            decision_reason=reason,
            policy_digest=policy_digest,
            error=(
                ErrorInfo(code="policy_denied", message=reason, retryable=False)
                if denied
                else None
            ),
            approval_title=(
                f"Approve tool call: {binding.manifest.name}" if approval else None
            ),
            approval_reason=reason if approval else None,
        )


def _rule_key(rule: ToolPolicyRule) -> tuple[str, str]:
    return rule.provider_identity, rule.tool_name


def _default_rules() -> tuple[ToolPolicyRule, ...]:
    builtin = "knuth_toold.builtins.BuiltinToolProvider:builtin"
    skills = "knuth_toold.skills.SkillToolProvider:skills"
    cli = "knuth_cli.tools.CliToolProvider:knuth-cli"
    agui_client = "knuth_agui.client_tools.AGUIClientToolProvider:agui-client"
    delegate = "knuth_im.delegate.ForegroundDelegateToolProvider:knuth-delegate"
    workflow = "knuth_im.workflow.WorkflowToolProvider:knuth-workflow"
    rlm = "knuth_runtime.rlm.RLMToolProvider:rlm"
    return (
        ToolPolicyRule(
            builtin,
            "read_file",
            ToolCallDecision.ALLOWED,
            ToolEffect.READ,
            ToolRisk.LOW,
            "built-in file reads are trusted read-only operations",
        ),
        ToolPolicyRule(
            builtin,
            "write_file",
            ToolCallDecision.REQUIRES_APPROVAL,
            ToolEffect.LOCAL_WRITE,
            ToolRisk.MEDIUM,
            "built-in file writes require user approval",
            auto_eligible=True,
        ),
        ToolPolicyRule(
            builtin,
            "shell",
            ToolCallDecision.REQUIRES_APPROVAL,
            ToolEffect.DANGEROUS,
            ToolRisk.HIGH,
            "shell commands always require explicit user approval",
        ),
        ToolPolicyRule(
            builtin,
            "python",
            ToolCallDecision.REQUIRES_APPROVAL,
            ToolEffect.DANGEROUS,
            ToolRisk.HIGH,
            "arbitrary Python execution always requires explicit user approval",
        ),
        ToolPolicyRule(
            skills,
            "skill",
            ToolCallDecision.ALLOWED,
            ToolEffect.READ,
            ToolRisk.LOW,
            "the built-in skill loader returns trusted local context",
        ),
        ToolPolicyRule(
            cli,
            "glob",
            ToolCallDecision.ALLOWED,
            ToolEffect.READ,
            ToolRisk.LOW,
            "CLI glob search is read-only",
        ),
        ToolPolicyRule(
            cli,
            "grep",
            ToolCallDecision.ALLOWED,
            ToolEffect.READ,
            ToolRisk.LOW,
            "CLI text search is read-only",
        ),
        ToolPolicyRule(
            cli,
            "edit_file",
            ToolCallDecision.REQUIRES_APPROVAL,
            ToolEffect.LOCAL_WRITE,
            ToolRisk.MEDIUM,
            "CLI file edits require user approval",
            auto_eligible=True,
        ),
        ToolPolicyRule(
            agui_client,
            "present_ui",
            ToolCallDecision.ALLOWED,
            ToolEffect.READ,
            ToolRisk.LOW,
            "present_ui only displays host-validated declarative UI and waits for input",
        ),
        ToolPolicyRule(
            delegate,
            "delegate",
            ToolCallDecision.ALLOWED,
            ToolEffect.READ,
            ToolRisk.LOW,
            "the host supervisor runs delegate as a bounded read-only child run",
        ),
        ToolPolicyRule(
            workflow,
            "workflow",
            ToolCallDecision.REQUIRES_APPROVAL,
            ToolEffect.DANGEROUS,
            ToolRisk.HIGH,
            "model-authored workflow scripts always require explicit launch approval",
        ),
        ToolPolicyRule(
            rlm,
            "rlm_capture",
            ToolCallDecision.ALLOWED,
            ToolEffect.LOCAL_WRITE,
            ToolRisk.LOW,
            "rlm_capture only writes a redacted run-scoped internal artifact",
        ),
        ToolPolicyRule(
            rlm,
            "rlm_query",
            ToolCallDecision.ALLOWED,
            ToolEffect.PURE,
            ToolRisk.LOW,
            "rlm_query only reads bounded text from a current-run RLM artifact",
        ),
    )


def _policy_digest(
    *,
    policy_version: str,
    permission_mode: str,
    rules: Iterable[ToolPolicyRule],
    has_auto_classifier: bool,
    has_hard_deny_checker: bool,
) -> str:
    payload = {
        "policy_version": policy_version,
        "permission_mode": permission_mode,
        "has_auto_classifier": has_auto_classifier,
        "has_hard_deny_checker": has_hard_deny_checker,
        "rules": [
            {
                "provider_identity": rule.provider_identity,
                "tool_name": rule.tool_name,
                "decision": rule.decision.value,
                "effect": rule.effect.value,
                "risk": rule.risk.value,
                "reason": rule.reason,
                "auto_eligible": rule.auto_eligible,
            }
            for rule in sorted(
                rules,
                key=lambda item: (item.provider_identity, item.tool_name),
            )
        ],
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _combined_policy_digest(base_digest: str, hard_rules_digest: str) -> str:
    encoded = json.dumps(
        {
            "base_policy_digest": base_digest,
            "hard_rules_digest": hard_rules_digest,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


__all__ = ["AutoClassifier", "HardDenyChecker", "PolicyEngine", "ToolPolicyRule"]

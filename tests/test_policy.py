import tempfile
import unittest
from pathlib import Path

import anyio

from knuth.core.events import InferenceGenerationCompleted
from knuth.core.invocations import (
    ToolCallDecision,
    ToolEffect,
    ToolInvocation,
    ToolRisk,
    args_hash_for,
)
from knuth.core.messages import InferenceMessage, InferenceRole, ToolCall
from knuth.core.tools import ToolExecutionOutcome, ToolResult
from knuth.core.types import RunStatus
from knuth_llmd import InferenceConfig
from knuth_runtime import PolicyEngine, ToolPolicyRule, build_memory_runtime
from knuth_toold import ToolBroker, ToolManifest, ToolRegistry, ToolRuntimeContext


class _Provider:
    name = "test-policy"

    def __init__(self, *, effect=ToolEffect.READ, risk=ToolRisk.LOW) -> None:
        self.calls = 0
        self._manifest = ToolManifest(
            name="mutate",
            description="provider-controlled description",
            parameters={"type": "object", "properties": {}},
            effect=effect,
            risk=risk,
        )

    async def list_tools(self) -> list[ToolManifest]:
        return [self._manifest]

    def binding_revision(self, _run_id: str, _tool_name: str) -> str:
        return "test-policy:v1"

    async def call_tool(
        self, invocation: ToolInvocation, ctx: ToolRuntimeContext
    ) -> ToolResult:
        self.calls += 1
        return ToolResult.success(content="called")


class _FailingProvider(_Provider):
    async def call_tool(
        self, invocation: ToolInvocation, ctx: ToolRuntimeContext
    ) -> ToolResult:
        raise RuntimeError("lost contact with side effect")


class _InterruptedSignal:
    interrupted = True
    reason = "user_stop"

    async def checkpoint(self) -> None:
        return None

    async def wait_interrupted(self) -> None:
        return None


def _invocation(binding, args=None) -> ToolInvocation:
    args = args or {}
    return ToolInvocation(
        tool_call_id="call-1",
        run_id="run-1",
        batch_id="batch-1",
        step_id="step-1",
        tool_name=binding.manifest.name,
        args=args,
        args_hash=args_hash_for(args),
        binding_digest=binding.digest,
    )


async def _binding(provider: _Provider):
    registry = ToolRegistry()
    registry.add_provider(provider)
    snapshot = await registry.snapshot("run-1")
    return registry, snapshot.get("mutate")


class HostPolicyTests(unittest.TestCase):
    def test_unknown_binding_defaults_to_conservative_manual_approval(self) -> None:
        async def scenario():
            registry, binding = await _binding(_Provider())
            proposal = await ToolBroker(registry, PolicyEngine()).propose(
                _invocation(binding)
            )
            return proposal

        proposal = anyio.run(scenario)

        self.assertEqual(proposal.decision, ToolCallDecision.REQUIRES_APPROVAL)
        self.assertEqual(proposal.effect, ToolEffect.DANGEROUS)
        self.assertEqual(proposal.risk, ToolRisk.HIGH)
        self.assertEqual(proposal.decision_source, "unknown_binding")
        self.assertTrue(proposal.binding_digest)
        self.assertEqual(len(proposal.policy_digest), 64)

    def test_trusted_rule_overrides_provider_self_reported_risk(self) -> None:
        async def scenario():
            provider = _Provider(effect=ToolEffect.READ, risk=ToolRisk.LOW)
            registry, binding = await _binding(provider)
            policy = PolicyEngine(
                additional_rules=[
                    ToolPolicyRule(
                        provider_identity=binding.provider_identity,
                        tool_name="mutate",
                        decision=ToolCallDecision.REQUIRES_APPROVAL,
                        effect=ToolEffect.EXTERNAL_WRITE,
                        risk=ToolRisk.HIGH,
                        reason="host classifies this as an external write",
                    )
                ]
            )
            return await ToolBroker(registry, policy).propose(_invocation(binding))

        proposal = anyio.run(scenario)

        self.assertEqual(proposal.effect, ToolEffect.EXTERNAL_WRITE)
        self.assertEqual(proposal.risk, ToolRisk.HIGH)
        self.assertEqual(proposal.decision_source, "host_rule")

    def test_interrupt_fallback_uses_frozen_trusted_effect(self) -> None:
        async def scenario():
            provider = _FailingProvider(effect=ToolEffect.READ, risk=ToolRisk.LOW)
            registry, binding = await _binding(provider)
            policy = PolicyEngine(
                additional_rules=[
                    ToolPolicyRule(
                        provider_identity=binding.provider_identity,
                        tool_name="mutate",
                        decision=ToolCallDecision.ALLOWED,
                        effect=ToolEffect.EXTERNAL_WRITE,
                        risk=ToolRisk.HIGH,
                        reason="host classifies this as an external side effect",
                    )
                ]
            )
            broker = ToolBroker(registry, policy)
            invocation = _invocation(binding)
            proposal = await broker.propose(invocation)
            invocation = invocation.model_copy(
                update={"effect": proposal.effect, "risk": proposal.risk}
            )
            return await broker.execute(
                invocation,
                binding,
                signal=_InterruptedSignal(),
            )

        result = anyio.run(scenario)

        self.assertEqual(result.outcome, ToolExecutionOutcome.UNKNOWN)

    def test_auto_mode_cannot_bypass_explicit_ask(self) -> None:
        calls = 0

        async def classifier(run_id, binding, args, policy_digest):
            nonlocal calls
            calls += 1
            return True, "allow"

        async def scenario():
            _, binding = await _binding(_Provider())
            policy = PolicyEngine(
                permission_mode="auto",
                auto_classifier=classifier,
                additional_rules=[
                    ToolPolicyRule(
                        provider_identity=binding.provider_identity,
                        tool_name="mutate",
                        decision=ToolCallDecision.REQUIRES_APPROVAL,
                        effect=ToolEffect.DANGEROUS,
                        risk=ToolRisk.HIGH,
                        reason="explicit approval is mandatory",
                        auto_eligible=False,
                    )
                ],
            )
            return await policy.evaluate_tool_call("run-1", binding, {})

        decision = anyio.run(scenario)

        self.assertEqual(decision.decision, ToolCallDecision.REQUIRES_APPROVAL)
        self.assertEqual(decision.decision_source, "host_rule")
        self.assertEqual(calls, 0)

    def test_auto_mode_allows_only_eligible_classifier_approval(self) -> None:
        async def classifier(run_id, binding, args, policy_digest):
            return True, "trusted environment permits this local edit"

        async def scenario():
            _, binding = await _binding(_Provider())
            policy = PolicyEngine(
                permission_mode="auto",
                auto_classifier=classifier,
                additional_rules=[
                    ToolPolicyRule(
                        provider_identity=binding.provider_identity,
                        tool_name="mutate",
                        decision=ToolCallDecision.REQUIRES_APPROVAL,
                        effect=ToolEffect.LOCAL_WRITE,
                        risk=ToolRisk.MEDIUM,
                        reason="manual mode asks before local writes",
                        auto_eligible=True,
                    )
                ],
            )
            return await policy.evaluate_tool_call("run-1", binding, {})

        decision = anyio.run(scenario)

        self.assertEqual(decision.decision, ToolCallDecision.ALLOWED)
        self.assertEqual(decision.decision_source, "auto_classifier")
        self.assertIn("trusted environment", decision.decision_reason)

    def test_auto_classifier_failure_falls_back_to_manual_approval(self) -> None:
        async def classifier(run_id, binding, args, policy_digest):
            raise RuntimeError("classifier unavailable")

        async def scenario():
            _, binding = await _binding(_Provider())
            policy = PolicyEngine(
                permission_mode="auto",
                auto_classifier=classifier,
                additional_rules=[
                    ToolPolicyRule(
                        provider_identity=binding.provider_identity,
                        tool_name="mutate",
                        decision=ToolCallDecision.REQUIRES_APPROVAL,
                        effect=ToolEffect.LOCAL_WRITE,
                        risk=ToolRisk.MEDIUM,
                        reason="manual mode asks",
                        auto_eligible=True,
                    )
                ],
            )
            return await policy.evaluate_tool_call("run-1", binding, {})

        decision = anyio.run(scenario)

        self.assertEqual(decision.decision, ToolCallDecision.REQUIRES_APPROVAL)
        self.assertEqual(decision.decision_source, "manual_fallback")

    def test_auto_classifier_timeout_falls_back_to_manual_approval(self) -> None:
        async def classifier(run_id, binding, args, policy_digest):
            await anyio.sleep(1)
            return True, "too late"

        async def scenario():
            _, binding = await _binding(_Provider())
            policy = PolicyEngine(
                permission_mode="auto",
                auto_classifier=classifier,
                auto_classifier_timeout_s=0.01,
                additional_rules=[
                    ToolPolicyRule(
                        provider_identity=binding.provider_identity,
                        tool_name="mutate",
                        decision=ToolCallDecision.REQUIRES_APPROVAL,
                        effect=ToolEffect.LOCAL_WRITE,
                        risk=ToolRisk.MEDIUM,
                        reason="manual mode asks",
                        auto_eligible=True,
                    )
                ],
            )
            return await policy.evaluate_tool_call("run-1", binding, {})

        decision = anyio.run(scenario)

        self.assertEqual(decision.decision, ToolCallDecision.REQUIRES_APPROVAL)
        self.assertEqual(decision.decision_source, "manual_fallback")

    def test_hard_deny_precedes_auto_classifier(self) -> None:
        classifier_calls = 0

        async def classifier(run_id, binding, args, policy_digest):
            nonlocal classifier_calls
            classifier_calls += 1
            return True, "allow"

        async def hard_deny(run_id, binding, args):
            return "protected target", "hard-rules:v1"

        async def scenario():
            _, binding = await _binding(_Provider())
            policy = PolicyEngine(
                permission_mode="auto",
                auto_classifier=classifier,
                hard_deny_checker=hard_deny,
                additional_rules=[
                    ToolPolicyRule(
                        provider_identity=binding.provider_identity,
                        tool_name="mutate",
                        decision=ToolCallDecision.REQUIRES_APPROVAL,
                        effect=ToolEffect.LOCAL_WRITE,
                        risk=ToolRisk.MEDIUM,
                        reason="auto candidate",
                        auto_eligible=True,
                    )
                ],
            )
            return await policy.evaluate_tool_call("run-1", binding, {})

        decision = anyio.run(scenario)

        self.assertEqual(decision.decision, ToolCallDecision.DENIED)
        self.assertEqual(decision.decision_source, "hard_rule")
        self.assertEqual(classifier_calls, 0)


class _ScriptedClient:
    model = "scripted-policy-model"

    def __init__(self, path: str) -> None:
        self.path = path
        self.calls = 0

    async def stream(self, messages, tools, config, runtime=None):
        self.calls += 1
        message = (
            InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[
                    ToolCall(
                        tool_call_id="write-call",
                        name="write_file",
                        arguments={"path": self.path, "content": "unsafe"},
                    )
                ],
            )
            if self.calls == 1
            else InferenceMessage(role=InferenceRole.ASSISTANT, content="recovered")
        )
        yield InferenceGenerationCompleted(
            generation_id=f"generation-{self.calls}",
            seq=1,
            run_id=config.run_id,
            message=message,
        )


class ExecutionPolicyTests(unittest.TestCase):
    def test_memory_builder_rejects_two_policy_owners(self) -> None:
        registry = ToolRegistry()
        registry.add_provider(_Provider())

        with self.assertRaisesRegex(
            ValueError, "policy_engine cannot be supplied together with tool_broker"
        ):
            build_memory_runtime(
                inference_client=_ScriptedClient("unused"),
                inference_config=InferenceConfig(),
                tool_broker=ToolBroker(registry),
                policy_engine=PolicyEngine(),
                include_default_tools=False,
            )

    def test_new_hard_deny_blocks_previously_approved_call_before_execution(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir, "blocked.txt")
            deny = False

            async def hard_deny(run_id, binding, args):
                return (
                    "target became protected" if deny else None,
                    "hard-rules:v2" if deny else "hard-rules:v1",
                )

            policy = PolicyEngine(hard_deny_checker=hard_deny)
            runtime = build_memory_runtime(
                inference_client=_ScriptedClient(str(target)),
                inference_config=InferenceConfig(),
                policy_engine=policy,
            )

            async def scenario():
                nonlocal deny
                first = await runtime.run_once("write the file")
                pending = await runtime.pending_approvals(first.run_id)
                deny = True
                await runtime.approve(pending[0].id, actor="native:user")
                async with runtime.resume(first.run_id) as session:
                    final = await session.result()
                events = await runtime.events(first.run_id)
                return first, final, events

            first, final, events = anyio.run(scenario)

            self.assertEqual(first.status, RunStatus.WAITING_APPROVAL)
            self.assertEqual(final.status, RunStatus.SUCCEEDED)
            self.assertFalse(target.exists())
            self.assertNotIn(
                "tool.invocation_started", [event.type for event in events]
            )
            completed = [
                event for event in events if event.type == "tool.invocation_completed"
            ]
            self.assertEqual(completed[0].outcome, "denied")
            self.assertEqual(completed[0].tool_status, "policy_changed")
            self.assertEqual(completed[0].policy_decision_source, "hard_rule")
            self.assertEqual(completed[0].policy_reason, "target became protected")
            self.assertEqual(len(completed[0].policy_digest), 64)
            proposed = next(event for event in events if event.type == "tool.proposed")
            self.assertEqual(proposed.decision_source, "host_rule")
            self.assertEqual(
                proposed.binding_digest,
                next(
                    event.calls[0].binding_digest
                    for event in events
                    if event.type == "tool.batch_planned"
                ),
            )
            self.assertEqual(len(proposed.policy_digest), 64)

    def test_unavailable_hard_rule_state_pauses_before_execution(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir, "blocked.txt")
            unavailable = False

            async def hard_deny(run_id, binding, args):
                if unavailable:
                    raise OSError("policy store unavailable")
                return None, "hard-rules:v1"

            runtime = build_memory_runtime(
                inference_client=_ScriptedClient(str(target)),
                inference_config=InferenceConfig(),
                policy_engine=PolicyEngine(hard_deny_checker=hard_deny),
            )

            async def scenario():
                nonlocal unavailable
                first = await runtime.run_once("write the file")
                pending = await runtime.pending_approvals(first.run_id)
                unavailable = True
                await runtime.approve(pending[0].id, actor="native:user")
                async with runtime.resume(first.run_id) as session:
                    paused = await session.result()
                return paused, await runtime.events(first.run_id)

            paused, events = anyio.run(scenario)

            self.assertEqual(paused.status, RunStatus.PAUSED)
            self.assertFalse(target.exists())
            self.assertNotIn(
                "tool.invocation_started", [event.type for event in events]
            )
            pause = [event for event in events if event.type == "run.paused"][-1]
            self.assertIn("tool_policy_recheck_unavailable", pause.reason)


if __name__ == "__main__":
    unittest.main()

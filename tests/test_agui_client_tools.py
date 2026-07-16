from __future__ import annotations

import unittest

import anyio

from knuth.core.invocations import ToolInvocation, args_hash_for
from knuth_agui import create_agui_client_tool_provider
from knuth_toold import ToolBroker, ToolRegistry
from knuth_toold.broker import ToolBindingError


def _tool(name: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": f"client capability {name}",
            "parameters": {"type": "object", "properties": {}},
        },
    }


class RunScopedClientToolTests(unittest.TestCase):
    def test_catalogs_are_run_scoped_and_replace_is_complete(self) -> None:
        async def scenario():
            provider = create_agui_client_tool_provider()
            registry = ToolRegistry()
            registry.add_provider(provider)
            broker = ToolBroker(registry)

            provider.replace_agui_tools("run-a", [_tool("alpha")])
            provider.replace_agui_tools("run-b", [_tool("beta")])
            first_a = await broker.catalog_snapshot("run-a")
            first_b = await broker.catalog_snapshot("run-b")

            provider.replace_agui_tools("run-a", [_tool("gamma")])
            second_a = await broker.catalog_snapshot("run-a")
            second_b = await broker.catalog_snapshot("run-b")
            return first_a, first_b, second_a, second_b

        first_a, first_b, second_a, second_b = anyio.run(scenario)
        self.assertEqual([item.manifest.name for item in first_a.bindings], ["alpha"])
        self.assertEqual([item.manifest.name for item in first_b.bindings], ["beta"])
        self.assertEqual([item.manifest.name for item in second_a.bindings], ["gamma"])
        self.assertEqual([item.manifest.name for item in second_b.bindings], ["beta"])

    def test_open_batch_can_resolve_retained_binding_until_run_release(self) -> None:
        async def scenario():
            provider = create_agui_client_tool_provider()
            registry = ToolRegistry()
            registry.add_provider(provider)
            broker = ToolBroker(registry)

            provider.replace_agui_tools("run-a", [_tool("alpha")])
            original = (await broker.catalog_snapshot("run-a")).get("alpha")
            args: dict = {}
            invocation = ToolInvocation(
                tool_call_id="call-alpha",
                run_id="run-a",
                batch_id="batch-a",
                step_id="step-a",
                tool_name="alpha",
                args=args,
                args_hash=args_hash_for(args),
                binding_digest=original.digest,
            )

            provider.replace_agui_tools("run-a", [_tool("gamma")])
            retained = await broker.resolve_binding(invocation)
            broker.release_run_bindings("run-a")
            try:
                await broker.resolve_binding(invocation)
            except ToolBindingError as exc:
                after_release_error = exc.code
            else:
                after_release_error = None
            return retained, after_release_error, await broker.catalog_snapshot("run-a")

        retained, error, after_release = anyio.run(scenario)
        self.assertEqual(retained.manifest.name, "alpha")
        self.assertEqual(error, "tool_binding_unavailable")
        self.assertEqual(after_release.bindings, ())


if __name__ == "__main__":
    unittest.main()

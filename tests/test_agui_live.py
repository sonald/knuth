"""Phase 5 acceptance: AG-UI live run manager.

SSE is a subscription, not the run lifecycle: disconnect unsubscribes, explicit
stop interrupts, a stuck tool is force-cleaned after the deadline, and a
duplicate active prompt is rejected.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

import anyio

from knuth.core.events import (
    InferenceAborted,
    InferenceContentDelta,
    InferenceGenerationCompleted,
)
from knuth.core.interrupts import InterruptSignal
from knuth.core.invocations import ToolEffect, ToolInvocationStatus, ToolRisk
from knuth.core.messages import InferenceMessage, InferenceRole, ToolCall as CoreToolCall
from knuth.core.types import RunStatus
from knuth_llmd import InferenceConfig
from knuth_runtime import MemoryRunLedger, build_memory_runtime
from knuth_toold import AllowAllPolicy, ToolBroker, ToolManifest, ToolRegistry
from knuth_agui.agent_stream import stream_agui_event_feed
from knuth_agui.feed import stream_event_feed
from knuth_agui.live import DuplicateActivePromptError, LiveRunManager


class _WaitingModel:
    """Blocks on the interrupt signal, then aborts cooperatively."""

    model = "waiting"

    async def stream(self, messages, tools, config, runtime=None):
        signal: InterruptSignal = runtime.abort_signal
        await signal.wait_interrupted()
        yield InferenceAborted(
            generation_id="g1", seq=1, run_id=config.run_id, reason=signal.reason
        )


class _OkModel:
    model = "ok"

    async def stream(self, messages, tools, config, runtime=None):
        yield InferenceGenerationCompleted(
            generation_id="g1",
            seq=1,
            run_id=config.run_id,
            message=InferenceMessage(role=InferenceRole.ASSISTANT, content="done"),
        )


class _BurstModel:
    """Produces more deltas than one idle browser subscriber can buffer."""

    model = "burst"

    async def stream(self, messages, tools, config, runtime=None):
        for seq in range(1, 602):
            yield InferenceContentDelta(
                generation_id="g1",
                seq=seq,
                run_id=config.run_id,
                delta="x",
            )
        yield InferenceGenerationCompleted(
            generation_id="g1",
            seq=602,
            run_id=config.run_id,
            message=InferenceMessage(
                role=InferenceRole.ASSISTANT,
                content="x" * 601,
            ),
        )


class _ToolModel:
    model = "tool"

    async def stream(self, messages, tools, config, runtime=None):
        yield InferenceGenerationCompleted(
            generation_id="g1",
            seq=1,
            run_id=config.run_id,
            message=InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[CoreToolCall(tool_call_id="c1", name="stuck", arguments={})],
            ),
        )


class _TwoToolModel:
    model = "two-tool"

    async def stream(self, messages, tools, config, runtime=None):
        yield InferenceGenerationCompleted(
            generation_id="g1",
            seq=1,
            run_id=config.run_id,
            message=InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[
                    CoreToolCall(tool_call_id="c1", name="stuck", arguments={}, index=0),
                    CoreToolCall(tool_call_id="c2", name="stuck", arguments={}, index=1),
                ],
            ),
        )


class _PausableToolModel:
    model = "pausable-tool"

    def __init__(self) -> None:
        self.started = anyio.Event()
        self.release = anyio.Event()

    async def stream(self, messages, tools, config, runtime=None):
        self.started.set()
        await self.release.wait()
        yield InferenceGenerationCompleted(
            generation_id="g1",
            seq=1,
            run_id=config.run_id,
            message=InferenceMessage(
                role=InferenceRole.ASSISTANT,
                tool_calls=[
                    CoreToolCall(
                        tool_call_id="c1",
                        name="missing_tool",
                        arguments={},
                    )
                ],
            ),
        )


class _StuckTool:
    """Never checks the signal and never returns — a tool stuck off-safe-point."""

    @property
    def manifest(self) -> ToolManifest:
        return ToolManifest(
            name="stuck",
            description="never returns",
            parameters={"type": "object", "properties": {}},
            effect=ToolEffect.EXTERNAL_WRITE,
            risk=ToolRisk.HIGH,
        )

    async def invoke(self, invocation, ctx):
        await anyio.sleep(100)


class _Provider:
    name = "test"

    def __init__(self, *tools):
        self._tools = {t.manifest.name: t for t in tools}

    async def list_tools(self):
        return [t.manifest for t in self._tools.values()]

    async def call_tool(self, invocation, ctx):
        return await self._tools[invocation.tool_name].invoke(invocation, ctx)


def _runtime(model, *tools):
    if tools:
        registry = ToolRegistry()
        registry.add_provider(_Provider(*tools))
        # Allow the stuck tool to actually run (no approval gate) so we can
        # exercise the force-cancel + recovery path.
        broker = ToolBroker(registry, AllowAllPolicy())
    else:
        broker = None
    return build_memory_runtime(
        inference_client=model,
        inference_config=InferenceConfig(),
        ledger=MemoryRunLedger(),
        tool_broker=broker,
        include_default_tools=not tools,
    )


def _factory(runtime, prompt, run_id):
    async def build_factory():
        def make(listener):
            return runtime.start(prompt, run_id=run_id, listeners=[listener])

        return make

    return build_factory


class LiveManagerTests(unittest.TestCase):
    def test_agui_run_started_waits_until_live_run_is_ready(self) -> None:
        class Subscriber:
            async def aclose(self) -> None:
                pass

        class Fanout:
            def remove(self, subscriber) -> None:
                pass

        async def scenario():
            live = SimpleNamespace(
                ready=anyio.Event(),
                startup_error=None,
                fanout=Fanout(),
            )
            stream = stream_agui_event_feed(
                object(),
                "run_ready",
                live=live,
                subscriber=Subscriber(),
                observe_only=False,
                after_seq=0,
            )
            frames: list[str] = []

            async def read_first_frame() -> None:
                frames.append(await anext(stream))

            async with anyio.create_task_group() as tg:
                tg.start_soon(read_first_frame)
                await anyio.sleep(0)
                self.assertEqual(frames, [])
                live.ready.set()
                with anyio.fail_after(1):
                    while not frames:
                        await anyio.sleep(0)
                tg.cancel_scope.cancel()
            await stream.aclose()
            return frames[0]

        self.assertIn("RUN_STARTED", anyio.run(scenario))

    def test_running_run_can_detach_and_reattach_with_cursor_replay(self) -> None:
        async def scenario():
            runtime = _runtime(_WaitingModel())
            manager = LiveRunManager(runtime, deadline_s=5.0)
            async with anyio.create_task_group() as tg:
                manager.bind(tg)
                live, first = await manager.start_or_attach(
                    "run_reattach",
                    prompt="go",
                    build_factory=_factory(runtime, "go", "run_reattach"),
                )
                await live.ready.wait()
                live.fanout.remove(first)
                await first.aclose()

                attached = manager.attach_if_live("run_reattach")
                self.assertIsNotNone(attached)
                same_live, subscriber = attached
                frames = []

                async def consume():
                    async for frame in stream_event_feed(
                        runtime,
                        "run_reattach",
                        attached=(same_live.fanout, subscriber),
                    ):
                        frames.append(frame)

                tg.start_soon(consume)
                await anyio.sleep(0)
                await manager.interrupt("run_reattach")
                await live.finished.wait()
                with anyio.fail_after(2.0):
                    while not any(
                        frame.control == "live_complete" for frame in frames
                    ):
                        await anyio.sleep(0.01)
                tg.cancel_scope.cancel()
            return frames

        frames = anyio.run(scenario)
        replay_types = [
            frame.event.type
            for frame in frames
            if frame.phase == "replay" and frame.event is not None
        ]
        live_types = [
            frame.event.type
            for frame in frames
            if frame.phase == "live" and frame.event is not None
        ]
        self.assertIn("run.created", replay_types)
        self.assertIn("user.message", replay_types)
        self.assertIn("run.invocation.ended", live_types)

    def test_slow_subscriber_does_not_backpressure_agent_loop(self) -> None:
        async def scenario():
            runtime = _runtime(_BurstModel())
            manager = LiveRunManager(runtime, deadline_s=5.0)
            async with anyio.create_task_group() as tg:
                manager.bind(tg)
                live, subscriber = await manager.start_or_attach(
                    "run_burst",
                    prompt="go",
                    build_factory=_factory(runtime, "go", "run_burst"),
                )
                # Deliberately never read subscriber.stream. The run must still
                # finish; only this bounded subscription is closed on overflow.
                with anyio.fail_after(2.0):
                    await live.finished.wait()
                reason = subscriber.close_reason
                await subscriber.aclose()
                tg.cancel_scope.cancel()
            return await runtime.status("run_burst"), reason

        status, close_reason = anyio.run(scenario)
        self.assertEqual(status, RunStatus.SUCCEEDED)
        self.assertEqual(close_reason, "overflow")

    def test_pause_routes_to_live_session_and_waits_for_safe_point(self) -> None:
        async def scenario():
            model = _PausableToolModel()
            runtime = _runtime(model)
            manager = LiveRunManager(runtime, deadline_s=5.0)
            async with anyio.create_task_group() as tg:
                manager.bind(tg)
                live, subscriber = await manager.start_or_attach(
                    "run_pause",
                    prompt="go",
                    build_factory=_factory(runtime, "go", "run_pause"),
                )
                await model.started.wait()
                requested = manager.request_pause("run_pause")
                model.release.set()
                await live.finished.wait()
                await subscriber.aclose()
                tg.cancel_scope.cancel()
            return requested, await runtime.status("run_pause")

        requested, status = anyio.run(scenario)
        self.assertTrue(requested)
        self.assertEqual(status, RunStatus.PAUSED)

    def test_disconnect_unsubscribes_but_run_continues(self) -> None:
        async def scenario():
            runtime = _runtime(_WaitingModel())
            manager = LiveRunManager(runtime, deadline_s=5.0)
            async with anyio.create_task_group() as tg:
                manager.bind(tg)
                live, sub_a = await manager.start_or_attach(
                    "run_a", prompt="go", build_factory=_factory(runtime, "go", "run_a")
                )
                # A second viewer attaches without a prompt.
                attached = manager.attach_if_live("run_a")
                self.assertIsNotNone(attached)
                _, sub_b = attached
                # Viewer A "disconnects": unsubscribe + close. Run must continue.
                live.fanout.remove(sub_a)
                await sub_a.aclose()
                await anyio.sleep(0.02)
                # The run is still live (model blocked on the signal).
                self.assertTrue(manager.is_live("run_a"))
                # Now stop it explicitly.
                await manager.interrupt("run_a")
                await live.finished.wait()
                await sub_b.aclose()
                tg.cancel_scope.cancel()
            return await runtime.status("run_a")

        status = anyio.run(scenario)
        self.assertEqual(status, RunStatus.INTERRUPTED)

    def test_duplicate_active_prompt_is_rejected(self) -> None:
        async def scenario():
            runtime = _runtime(_WaitingModel())
            manager = LiveRunManager(runtime, deadline_s=5.0)
            async with anyio.create_task_group() as tg:
                manager.bind(tg)
                live, subscriber = await manager.start_or_attach(
                    "run_b", prompt="go", build_factory=_factory(runtime, "go", "run_b")
                )
                raised = False
                try:
                    await manager.start_or_attach(
                        "run_b",
                        prompt="second",
                        build_factory=_factory(runtime, "second", "run_b"),
                    )
                except DuplicateActivePromptError:
                    raised = True
                await manager.interrupt("run_b")
                await live.finished.wait()
                await subscriber.aclose()
                tg.cancel_scope.cancel()
            return raised

        self.assertTrue(anyio.run(scenario))

    def test_explicit_stop_interrupts_active_run(self) -> None:
        async def scenario():
            runtime = _runtime(_WaitingModel())
            manager = LiveRunManager(runtime, deadline_s=5.0)
            async with anyio.create_task_group() as tg:
                manager.bind(tg)
                live, subscriber = await manager.start_or_attach(
                    "run_c", prompt="go", build_factory=_factory(runtime, "go", "run_c")
                )
                await anyio.sleep(0.02)
                stopped = await manager.interrupt("run_c")
                await live.finished.wait()
                await subscriber.aclose()
                tg.cancel_scope.cancel()
            return stopped, await runtime.status("run_c")

        stopped, status = anyio.run(scenario)
        self.assertTrue(stopped)
        self.assertEqual(status, RunStatus.INTERRUPTED)

    def test_stop_with_no_live_session_is_noop(self) -> None:
        async def scenario():
            runtime = _runtime(_OkModel())
            manager = LiveRunManager(runtime, deadline_s=5.0)
            async with anyio.create_task_group() as tg:
                manager.bind(tg)
                stopped = await manager.interrupt("run_missing")
                tg.cancel_scope.cancel()
            return stopped

        self.assertFalse(anyio.run(scenario))

    def test_deadline_force_cleanup_recovers_stuck_tool(self) -> None:
        async def scenario():
            runtime = _runtime(_ToolModel(), _StuckTool())
            manager = LiveRunManager(runtime, deadline_s=0.2)
            async with anyio.create_task_group() as tg:
                manager.bind(tg)
                live, subscriber = await manager.start_or_attach(
                    "run_d", prompt="go", build_factory=_factory(runtime, "go", "run_d")
                )
                # Wait until the stuck tool is running.
                await anyio.sleep(0.1)
                await manager.interrupt("run_d")
                # Tool ignores the signal; deadline force-cancels, then recovery.
                await live.finished.wait()
                await subscriber.aclose()
                tg.cancel_scope.cancel()
            status = await runtime.status("run_d")
            inv = await runtime._services.ledger.get_invocation("c1")
            return status, inv.status

        status, inv_status = anyio.run(scenario)
        # Force-cancel left no zombie RUNNING: recovery paused the run and
        # marked the external-write invocation UNKNOWN.
        self.assertEqual(status, RunStatus.PAUSED)
        self.assertEqual(inv_status, ToolInvocationStatus.UNKNOWN)

    def test_force_cleanup_abandons_unstarted_batch_siblings(self) -> None:
        async def scenario():
            runtime = _runtime(_TwoToolModel(), _StuckTool())
            manager = LiveRunManager(runtime, deadline_s=0.2)
            async with anyio.create_task_group() as tg:
                manager.bind(tg)
                live, subscriber = await manager.start_or_attach(
                    "run_e", prompt="go", build_factory=_factory(runtime, "go", "run_e")
                )
                await anyio.sleep(0.1)
                await manager.interrupt("run_e")
                await live.finished.wait()
                await subscriber.aclose()
                tg.cancel_scope.cancel()
            status = await runtime.status("run_e")
            c1 = await runtime._services.ledger.get_invocation("c1")
            c2 = await runtime._services.ledger.get_invocation("c2")
            return status, c1.status, c2.status

        status, c1_status, c2_status = anyio.run(scenario)
        self.assertEqual(status, RunStatus.PAUSED)
        # Active tool: UNKNOWN; the unstarted sibling must be abandoned so a
        # later resume cannot run a tool from a turn the user stopped.
        self.assertEqual(c1_status, ToolInvocationStatus.UNKNOWN)
        self.assertEqual(c2_status, ToolInvocationStatus.INTERRUPTED)


if __name__ == "__main__":
    unittest.main()

"""Host-owned live run manager for the AG-UI transport.

ADR-006/007: an SSE response is a *subscription*, not a run's lifecycle. The
``RunSession`` must outlive any single HTTP connection so a browser refresh or
dropped socket only unsubscribes — it never interrupts or pauses the run. This
manager owns live sessions in a host task group; SSE handlers attach as
subscribers and detach on disconnect. ``AgentRuntime`` keeps no session
registry; routing to the active session is this host concern.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import anyio

from knuth.core.events import RuntimeEvent
from knuth_runtime import RunSession
from knuth_runtime.observation import RuntimeEventInterest


class DuplicateActivePromptError(Exception):
    """A new prompt arrived for a run that already has a live invocation."""


class LiveManagerNotRunningError(RuntimeError):
    """The manager was used before its host task group was bound."""


SessionFactory = Callable[["_Fanout"], RunSession]
FactoryBuilder = Callable[[], Awaitable[SessionFactory]]


class _Subscriber:
    """One SSE connection's pull stream, fed by the run's fanout."""

    def __init__(self, buffer: int = 512) -> None:
        self._send, self._receive = anyio.create_memory_object_stream[
            tuple[int, RuntimeEvent]
        ](buffer)
        self._close_reason: str | None = None
        self._last_enqueued = 0

    def push_nowait(self, event: RuntimeEvent) -> bool:
        """Best-effort delivery; a slow browser never backpressures the run."""
        ordinal = self._last_enqueued + 1
        try:
            self._send.send_nowait((ordinal, event))
        except anyio.WouldBlock:
            self.close("overflow")
            return False
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            self.close("disconnected")
            return False
        self._last_enqueued = ordinal
        return True

    @property
    def stream(self) -> anyio.abc.ObjectReceiveStream[tuple[int, RuntimeEvent]]:
        return self._receive

    async def aclose(self) -> None:
        # ``close_all`` may already have synchronously closed the producer.
        # Synchronous close is idempotent and still guarantees the consumer
        # endpoint is released when the SSE generator exits.
        self.close("client_closed")
        self._receive.close()

    def close(self, reason: str = "run_finished") -> None:
        # Close only the producer. The SSE task may still be draining buffered
        # canonical events (notably approval.requested before invocation.ended).
        # Closing its receive end from this task raises ClosedResourceError and
        # can turn an ordinary WAITING_APPROVAL boundary into a spurious
        # RUN_ERROR before the buffered approval reaches the browser.
        if self._close_reason is None:
            self._close_reason = reason
        self._send.close()

    @property
    def close_reason(self) -> str | None:
        return self._close_reason

    @property
    def last_enqueued(self) -> int:
        return self._last_enqueued


class _Fanout:
    """A runtime listener that broadcasts every event to live subscribers."""

    interest = RuntimeEventInterest.all()
    required = False
    buffer_size = 512

    def __init__(self) -> None:
        self._subscribers: set[_Subscriber] = set()

    def add(self, *, buffer: int = 512) -> _Subscriber:
        subscriber = _Subscriber(buffer)
        self._subscribers.add(subscriber)
        return subscriber

    def remove(self, subscriber: _Subscriber) -> None:
        self._subscribers.discard(subscriber)

    async def handle_event(self, event: RuntimeEvent) -> None:
        for subscriber in list(self._subscribers):
            if not subscriber.push_nowait(event):
                self._subscribers.discard(subscriber)

    def close_all(self) -> None:
        for subscriber in list(self._subscribers):
            subscriber.close()
        self._subscribers.clear()


@dataclass
class LiveRun:
    run_id: str
    session: RunSession
    fanout: _Fanout
    finished: anyio.Event = field(default_factory=anyio.Event)
    ready: anyio.Event = field(default_factory=anyio.Event)
    scope: anyio.CancelScope | None = None
    startup_error: BaseException | None = None


class LiveRunManager:
    def __init__(self, runtime, *, deadline_s: float = 30.0) -> None:
        self._runtime = runtime
        self._deadline_s = deadline_s
        self._live: dict[str, LiveRun] = {}
        self._lock = anyio.Lock()
        self._task_group: anyio.abc.TaskGroup | None = None

    def bind(self, task_group: anyio.abc.TaskGroup) -> None:
        self._task_group = task_group

    def _require_tg(self) -> anyio.abc.TaskGroup:
        if self._task_group is None:
            raise LiveManagerNotRunningError(
                "LiveRunManager used before bind(); is the app lifespan running?"
            )
        return self._task_group

    async def start_or_attach(
        self, run_id: str, *, prompt: str | None, build_factory: FactoryBuilder
    ) -> tuple[LiveRun, _Subscriber]:
        """Attach to a live run, or create one. 409 on a duplicate active prompt.

        When a live session already exists, a request without a prompt attaches
        a fresh subscriber; a request *with* a prompt is a duplicate active turn
        and is rejected rather than silently opening a second invocation.
        """
        async with self._lock:
            live = self._live.get(run_id)
            if live is not None:
                if prompt is not None:
                    raise DuplicateActivePromptError(run_id)
                return live, live.fanout.add()
            # No live session: resolve how to create one (may raise to signal a
            # 4xx for terminal/invalid durable state) before registering.
            make_session = await build_factory()
            fanout = _Fanout()
            session = make_session(fanout)
            live = LiveRun(run_id=run_id, session=session, fanout=fanout)
            self._live[run_id] = live
            subscriber = fanout.add()
            self._require_tg().start_soon(self._drive, live)
            return live, subscriber

    def attach_if_live(self, run_id: str) -> tuple[LiveRun, _Subscriber] | None:
        live = self._live.get(run_id)
        if live is None:
            return None
        return live, live.fanout.add()

    async def _drive(self, live: LiveRun) -> None:
        forced = False
        try:
            with anyio.CancelScope() as scope:
                live.scope = scope
                async with live.session as session:
                    live.ready.set()
                    await session.result()
        except Exception as exc:
            # Driver-level failures are already reflected as durable run state;
            # subscribers see the error event sequence.
            if not live.ready.is_set():
                live.startup_error = exc
        finally:
            live.ready.set()
            forced = live.scope is not None and live.scope.cancel_called
            async with self._lock:
                self._live.pop(live.run_id, None)
            if forced:
                # The deadline force-cancelled this invocation after a user
                # stop. We owe a conservative durable outcome rather than a
                # zombie RUNNING run: recovery settles the in-flight tool and
                # abandons the rest of the (user-stopped) batch so a later
                # resume cannot run tools from a turn the user already stopped.
                with anyio.CancelScope(shield=True):
                    try:
                        await self._runtime.recover_crashed_runs(
                            live.run_id, abandon_unstarted=True
                        )
                    except Exception:
                        pass
            live.fanout.close_all()
            live.finished.set()

    async def interrupt(self, run_id: str, reason: str = "user_stop") -> bool:
        """Send a graceful interrupt to a live run; arm the force deadline.

        Returns whether a live session existed to interrupt. The durable
        ``INTERRUPTED`` transition is the loop's safe point, not this call.
        """
        live = self._live.get(run_id)
        if live is None:
            return False
        live.session.interrupt(reason)
        self._require_tg().start_soon(self._enforce_deadline, live)
        return True

    def request_pause(self, run_id: str, reason: str = "paused_by_user") -> bool:
        """Ask a live session to pause at its next effect boundary."""
        live = self._live.get(run_id)
        if live is None:
            return False
        live.session.request_pause(reason)
        return True

    async def _enforce_deadline(self, live: LiveRun) -> None:
        with anyio.move_on_after(self._deadline_s):
            await live.finished.wait()
        if not live.finished.is_set() and live.scope is not None:
            # Graceful interrupt did not reach a safe point in time: force-cancel.
            # ``_drive`` then calls runtime recovery to avoid a stranded RUNNING.
            live.scope.cancel()

    def is_live(self, run_id: str) -> bool:
        return run_id in self._live

    async def shutdown(self) -> None:
        # Host shutdown: interrupt live runs so they collapse cleanly if they
        # can. Remaining work is torn down by the host task group cancellation.
        for live in list(self._live.values()):
            live.session.interrupt("shutdown")

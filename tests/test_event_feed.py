from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import anyio

from knuth.core.events import (
    ConversationNoticeDraft,
    ModelContentDeltaDraft,
    emit_transient_runtime_event,
)
from knuth_runtime import MemoryRunLedger, SQLiteRunLedger
from knuth_agui.feed import stream_event_feed
from knuth_agui.live import _Fanout


async def _seed(ledger, run_id: str) -> None:
    await ledger.create_run("hello", run_id=run_id)
    for index in range(5):
        await ledger.apply(
            run_id,
            ConversationNoticeDraft(
                kind="runtime",
                content=f"notice {index}",
            ),
        )


class EventFeedTests(unittest.TestCase):
    def _ledgers(self):
        yield MemoryRunLedger()
        with tempfile.TemporaryDirectory() as tmp:
            yield SQLiteRunLedger(Path(tmp) / "events.sqlite3")

    def test_page_uses_fixed_watermark_while_run_keeps_appending(self) -> None:
        async def scenario(ledger):
            await _seed(ledger, "run_page")
            first = await ledger.event_page("run_page", limit=2)
            await ledger.apply(
                "run_page",
                ConversationNoticeDraft(kind="runtime", content="late"),
            )
            second = await ledger.event_page(
                "run_page",
                after_seq=first.last_seq,
                through_seq=first.through_seq,
                limit=2,
            )
            third = await ledger.event_page(
                "run_page",
                after_seq=second.last_seq,
                through_seq=first.through_seq,
                limit=2,
            )
            tail = await ledger.event_page(
                "run_page",
                after_seq=third.last_seq,
                limit=2,
            )
            return first, second, third, tail

        for ledger in self._ledgers():
            with self.subTest(ledger=ledger.__class__.__name__):
                first, second, third, tail = anyio.run(scenario, ledger)
                self.assertEqual([event.seq for event in first], [1, 2])
                self.assertEqual([event.seq for event in second], [3, 4])
                self.assertEqual([event.seq for event in third], [5, 6])
                self.assertEqual(first.through_seq, 6)
                self.assertEqual(second.through_seq, 6)
                self.assertEqual(third.through_seq, 6)
                self.assertTrue(first.has_more)
                self.assertTrue(second.has_more)
                self.assertFalse(third.has_more)
                self.assertEqual([event.seq for event in tail], [7])
                self.assertEqual(tail.through_seq, 7)

    def test_empty_page_keeps_after_seq_as_last_seq(self) -> None:
        async def scenario(ledger):
            await _seed(ledger, "run_empty_page")
            return await ledger.event_page(
                "run_empty_page",
                after_seq=6,
                through_seq=6,
            )

        for ledger in self._ledgers():
            with self.subTest(ledger=ledger.__class__.__name__):
                page = anyio.run(scenario, ledger)
                self.assertEqual(tuple(page), ())
                self.assertEqual(page.last_seq, 6)
                self.assertFalse(page.has_more)
                self.assertEqual(page.through_seq, 6)

    def test_invalid_cursor_window_is_rejected(self) -> None:
        async def scenario(ledger):
            await _seed(ledger, "run_invalid_page")
            errors = []
            for kwargs in (
                {"after_seq": -1},
                {"limit": 0},
                {"limit": 1001},
                {"through_seq": 7},
                {"after_seq": 6, "through_seq": 5},
            ):
                try:
                    await ledger.event_page("run_invalid_page", **kwargs)
                except ValueError as exc:
                    errors.append(str(exc))
            return errors

        for ledger in self._ledgers():
            with self.subTest(ledger=ledger.__class__.__name__):
                errors = anyio.run(scenario, ledger)
                self.assertEqual(len(errors), 5)

    def test_replay_tail_deduplicates_attach_snapshot_race(self) -> None:
        async def scenario():
            ledger = MemoryRunLedger()
            await _seed(ledger, "run_tail")
            fanout = _Fanout()
            subscriber = fanout.add(buffer=10)

            class RacingRuntime:
                first = True

                async def events(self, run_id, **kwargs):
                    page = await ledger.event_page(run_id, **kwargs)
                    if self.first:
                        self.first = False
                        existing = (await ledger.list_events(run_id))[-1]
                        await fanout.handle_event(existing)
                        appended = await ledger.apply(
                            run_id,
                            ConversationNoticeDraft(
                                kind="runtime",
                                content="after watermark",
                            ),
                        )
                        await fanout.handle_event(appended)
                        await fanout.handle_event(
                            emit_transient_runtime_event(
                                run_id,
                                ModelContentDeltaDraft(delta="live"),
                                event_id="evt_live_delta",
                                created_at="2026-07-16T00:00:00Z",
                            )
                        )
                        fanout.close_all()
                    return page

            frames = []
            async for frame in stream_event_feed(
                RacingRuntime(),
                "run_tail",
                attached=(fanout, subscriber),
                page_size=2,
            ):
                frames.append(frame)
            return frames

        frames = anyio.run(scenario)
        durable = [
            frame.event.seq
            for frame in frames
            if frame.event is not None and hasattr(frame.event, "seq")
        ]
        self.assertEqual(durable, [1, 2, 3, 4, 5, 6, 7])
        replay_complete = [
            frame for frame in frames if frame.control == "replay_complete"
        ]
        self.assertEqual(len(replay_complete), 1)
        self.assertEqual(replay_complete[0].last_seq, 6)
        live_types = [
            frame.event.type
            for frame in frames
            if frame.phase == "live" and frame.event is not None
        ]
        self.assertEqual(live_types, ["conversation.notice", "model.content.delta"])


if __name__ == "__main__":
    unittest.main()

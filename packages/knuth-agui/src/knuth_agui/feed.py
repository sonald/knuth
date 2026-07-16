"""Race-free durable replay followed by a best-effort live tail."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal

from knuth.core.events import RuntimeEvent

from knuth_agui.live import _Fanout, _Subscriber


@dataclass(frozen=True)
class EventFeedFrame:
    """One internal transport frame shared by product and debug SSE routes."""

    phase: Literal["replay", "live", "control"]
    event: RuntimeEvent | None = None
    control: Literal[
        "replay_complete", "subscription_overflow", "live_complete"
    ] | None = None
    last_seq: int = 0
    live: bool = False
    catchup: bool = False


async def stream_event_feed(
    runtime: Any,
    run_id: str,
    *,
    attached: tuple[_Fanout, _Subscriber] | None,
    after_seq: int = 0,
    page_size: int = 200,
    drop_catchup_transient: bool = False,
) -> AsyncIterator[EventFeedFrame]:
    """Replay a fixed watermark, de-duplicate the attached queue, then tail.

    The caller must attach before entering this generator. Events committed in
    the attach/snapshot race therefore appear in both sources and are removed
    by their durable ``seq``. Transient events have no cursor and remain
    best-effort for the current connection.
    """

    fanout: _Fanout | None = None
    subscriber: _Subscriber | None = None
    if attached is not None:
        fanout, subscriber = attached

    cursor = after_seq
    watermark: int | None = None
    try:
        while True:
            page = await runtime.events(
                run_id,
                after_seq=cursor,
                through_seq=watermark,
                limit=page_size,
            )
            if watermark is None:
                watermark = page.through_seq
            for event in page.events:
                cursor = event.seq
                yield EventFeedFrame(
                    phase="replay",
                    event=event,
                    last_seq=cursor,
                    live=attached is not None,
                )
            if not page.has_more:
                break
            cursor = page.last_seq

        assert watermark is not None
        yield EventFeedFrame(
            phase="control",
            control="replay_complete",
            last_seq=watermark,
            live=attached is not None,
        )

        if subscriber is None:
            return

        replay_delivery_cut = subscriber.last_enqueued
        async for ordinal, event in subscriber.stream:
            seq = getattr(event, "seq", None)
            catchup = ordinal <= replay_delivery_cut
            if catchup and seq is None and drop_catchup_transient:
                continue
            if seq is not None:
                if seq <= watermark:
                    continue
                cursor = seq
            yield EventFeedFrame(
                phase="live",
                event=event,
                last_seq=cursor,
                live=True,
                catchup=catchup,
            )

        if subscriber.close_reason == "overflow":
            yield EventFeedFrame(
                phase="control",
                control="subscription_overflow",
                last_seq=cursor,
                live=True,
            )
        elif subscriber.close_reason == "run_finished":
            yield EventFeedFrame(
                phase="control",
                control="live_complete",
                last_seq=cursor,
                live=True,
            )
    finally:
        if fanout is not None and subscriber is not None:
            fanout.remove(subscriber)
            await subscriber.aclose()

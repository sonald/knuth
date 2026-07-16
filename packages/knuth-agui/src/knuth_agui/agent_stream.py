"""Translate the shared cursor feed into one AG-UI SSE connection."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from knuth_agui.events import (
    custom,
    encode_sse,
    messages_snapshot,
    run_error,
    run_finished,
    run_started,
)
from knuth_agui.feed import stream_event_feed
from knuth_agui.translator import AGUITranslator


async def stream_agui_event_feed(
    runtime: Any,
    thread_id: str,
    *,
    live: Any | None,
    subscriber: Any | None,
    observe_only: bool,
    after_seq: int,
) -> AsyncIterator[str]:
    """Emit a complete AG-UI connection over durable replay plus live tail."""

    translator = AGUITranslator(thread_id, thread_id)
    ended_seen = False
    replayed_model_completion = False
    feed_owns_subscriber = False
    try:
        feed_attached = None
        if live is not None and subscriber is not None:
            await live.ready.wait()
            # Transport lifecycle is connection-scoped and must not depend on
            # whether the transient runtime start event raced into the
            # subscriber. Waiting for ``ready`` also guarantees a normal invoke
            # is already visible in the durable thread list.
            yield encode_sse(run_started(thread_id, thread_id))
            if live.startup_error is not None:
                raise live.startup_error
            feed_attached = (live.fanout, subscriber)
        else:
            yield encode_sse(run_started(thread_id, thread_id))

        feed_owns_subscriber = feed_attached is not None
        async for frame in stream_event_feed(
            runtime,
            thread_id,
            attached=feed_attached,
            after_seq=after_seq,
            drop_catchup_transient=observe_only,
        ):
            event = frame.event
            if event is not None:
                if event.type == "run.invocation.started":
                    continue
                if frame.phase == "replay" and event.type == "model.completed":
                    replayed_model_completion = True
                    if observe_only:
                        # The replay-complete snapshot below restores canonical
                        # messages without flashing each old completion as a
                        # second chat bubble.
                        continue
                if (
                    frame.catchup
                    and replayed_model_completion
                    and getattr(event, "seq", None) is None
                ):
                    continue
                for ag_event in translator.translate(event):
                    yield encode_sse(ag_event)
                if event.type == "model.completed" and observe_only:
                    snapshot = await runtime.messages(
                        thread_id, through_seq=event.seq
                    )
                    yield encode_sse(messages_snapshot(snapshot, thread_id))
                if event.type == "run.invocation.ended":
                    ended_seen = True
                continue

            if frame.control == "replay_complete":
                if observe_only or replayed_model_completion:
                    snapshot = await runtime.messages(
                        thread_id, through_seq=frame.last_seq
                    )
                    yield encode_sse(messages_snapshot(snapshot, thread_id))
                if not frame.live:
                    yield encode_sse(run_finished(thread_id, thread_id))
                    ended_seen = True
            elif frame.control == "subscription_overflow":
                yield encode_sse(
                    custom(
                        "knuth.subscription_overflow",
                        {
                            "threadId": thread_id,
                            "runId": thread_id,
                            "afterSeq": frame.last_seq,
                        },
                    )
                )
            elif frame.control == "live_complete" and not ended_seen:
                yield encode_sse(run_finished(thread_id, thread_id))
                ended_seen = True
    except Exception as exc:
        yield encode_sse(run_error(str(exc), code=exc.__class__.__name__))
    finally:
        if (
            not feed_owns_subscriber
            and live is not None
            and subscriber is not None
        ):
            live.fanout.remove(subscriber)
            await subscriber.aclose()

"""The event bus: one fan-out point between the engine and every browser tab.

Why this exists rather than "await ws.send() in the turn loop"
-------------------------------------------------------------
A turn emits one ``text_delta`` per token. A fast model on a fast route
produces 60-120 of them a second, and each one is a 40-byte JSON frame with a
WebSocket header on top. Sending them one at a time is what makes a web
harness feel *worse* than a terminal: the browser spends its frame budget
parsing envelopes instead of painting text, and the socket becomes the
bottleneck for a stream the model produced in one go.

So deltas are **coalesced**: they accumulate in a per-session buffer and are
flushed on a 33 ms tick as a single frame. The operator sees the same thing —
text appearing at 30 fps is indistinguishable from text appearing at 120 fps,
because the display is 60 Hz and the eye is slower than that — and the wire
carries 20x fewer frames.

Everything that is *not* a delta (a tool call, a finding, a permission
request) is dispatched immediately, after flushing whatever deltas were
pending, so ordering is preserved: the text that preceded a tool call is
always delivered before the tool call itself.

Backpressure
------------
Each subscriber owns a bounded queue. A tab that has been backgrounded by the
browser stops reading, and a queue that grows without bound is a memory leak
with a slow fuse. When a queue is full the *oldest* delta is dropped — deltas
are the only thing that is safe to drop, because the next one carries the
text that follows it and the client re-renders from the accumulated buffer it
already has. A non-delta event is never dropped: if the queue is full of
deltas, they are evicted to make room.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

#: How often accumulated deltas are flushed. 33 ms is 30 fps — the point at
#: which a stream of text reads as continuous without spending the browser's
#: whole frame budget on DOM writes.
TICK_SECONDS = 0.033

#: The delta event types that are coalesced. Anything else is dispatched at
#: once. Kept as a set rather than an ``if`` so a new streaming event is one
#: line to add and cannot be forgotten in two places.
COALESCED = frozenset({"text_delta", "reasoning_delta"})


def coalesce_key(event: dict) -> str | None:
    """The buffer key an event coalesces under, or None if it must not.

    A text delta merges with the next text delta because the client appends
    them to one buffer and the order is the only thing that matters. A shell's
    output is the same shape — but a session can have more than one stream
    (stdout and stderr) and more than one command, so the key has to carry
    both. Merging a command's stderr into its stdout would lose the only thing
    that tells them apart.
    """
    etype = event.get("type")
    if etype in COALESCED:
        return str(etype)
    if etype == "shell_output":
        return f"shell_output:{event.get('id', '')}:{event.get('stream', '')}"
    return None


def _frame_for(key: str, text: str) -> dict:
    """The frame a coalesced buffer flushes as.

    The inverse of :func:`coalesce_key`: the key carries the event type and,
    for a shell stream, which command and which pipe the text came from. The
    client needs all three to paint the line in the right terminal.
    """
    if key.startswith("shell_output:"):
        _, ident, stream = key.split(":", 2)
        return {"type": "shell_output", "id": ident, "stream": stream,
                "text": text}
    return {"type": key, "text": text}

#: How many events a subscriber may fall behind before deltas start being
#: dropped. 512 is roughly ten seconds of a busy turn at 30 fps — far more
#: than a healthy tab ever holds, small enough that a dead one is bounded.
QUEUE_LIMIT = 512


class Subscriber:
    """One connected client's view of one session.

    A queue plus the bookkeeping the bus needs to evict from it. The queue
    holds ``(kind, payload)`` pairs where ``kind`` is ``"event"`` for a normal
    event and ``"delta"`` for a coalesced one — the distinction is what lets
    the bus drop a delta without ever dropping a tool result.
    """

    __slots__ = ("queue", "uid", "dropped", "closed")

    def __init__(self, uid: int, limit: int = QUEUE_LIMIT) -> None:
        self.uid = uid
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=limit)
        self.dropped = 0
        self.closed = False

    def offer(self, kind: str, payload: dict) -> None:
        """Put one item on the queue, evicting a delta if it is full."""
        if self.closed:
            return
        try:
            self.queue.put_nowait((kind, payload))
            return
        except asyncio.QueueFull:
            pass
        # Full. Evict the oldest delta to make room; if there is no delta to
        # evict, the queue is genuinely backed up on real events and the
        # newest one is dropped rather than blocking the engine.
        if not self._evict_delta():
            self.dropped += 1
            return
        try:
            self.queue.put_nowait((kind, payload))
        except asyncio.QueueFull:  # pragma: no cover - racy, defensive
            self.dropped += 1

    def _evict_delta(self) -> bool:
        """Remove the oldest delta from the queue. True if one was removed."""
        try:
            items = list(self.queue._queue)  # noqa: SLF001 - asyncio has no API
        except AttributeError:  # pragma: no cover - a different Queue impl
            return False
        for index, (kind, _payload) in enumerate(items):
            if kind == "delta":
                del self.queue._queue[index]  # noqa: SLF001
                self.dropped += 1
                return True
        return False

    async def get(self) -> tuple[str, dict]:
        return await self.queue.get()

    def close(self) -> None:
        self.closed = True


class EventBus:
    """Fan-out from the engine to every subscriber, with delta coalescing.

    One bus per server. Sessions are addressed by uid, so a tab watching
    session 3 never sees session 4's stream — which is what makes two
    conversations in two tabs genuinely independent rather than two views of
    one.
    """

    def __init__(self, tick: float = TICK_SECONDS) -> None:
        self.tick = tick
        self._subs: dict[int, list[Subscriber]] = {}
        #: uid -> {"text_delta": str, "reasoning_delta": str}
        self._pending: dict[int, dict[str, str]] = {}
        self._task: asyncio.Task | None = None
        self._stopped = False
        #: The loop the queues belong to. Captured in :meth:`start`, because
        #: ``asyncio.Queue`` is not thread-safe and the pentest browser and the
        #: RCE manager record their journals on worker threads.
        self._loop: asyncio.AbstractEventLoop | None = None
        #: Counters, for the /stats endpoint and for tests.
        self.published = 0
        self.flushed = 0

    # ---- lifecycle --------------------------------------------------------
    def start(self) -> None:
        """Start the flush ticker. Idempotent."""
        if self._task is not None and not self._task.done():
            return
        self._stopped = False
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - started outside a loop
            self._loop = None
        self._task = asyncio.create_task(self._ticker(), name="zim-bus-tick")

    async def stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        # Flush whatever is left so a shutdown does not eat the last words.
        for uid in list(self._pending):
            self._flush(uid)

    # ---- subscription -----------------------------------------------------
    def subscribe(self, uid: int) -> Subscriber:
        sub = Subscriber(uid)
        self._subs.setdefault(uid, []).append(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        sub.close()
        subs = self._subs.get(sub.uid)
        if not subs:
            return
        try:
            subs.remove(sub)
        except ValueError:
            pass
        if not subs:
            self._subs.pop(sub.uid, None)

    def subscriber_count(self, uid: int | None = None) -> int:
        if uid is None:
            return sum(len(v) for v in self._subs.values())
        return len(self._subs.get(uid, ()))

    # ---- publishing -------------------------------------------------------
    def publish(self, uid: int, event: dict) -> None:
        """Publish one engine event for a session.

        Synchronous on purpose: it is called from inside the turn loop, and a
        turn must never await the network. The queue is the only thing between
        the engine and the socket.

        Safe to call from any thread. The pentest browser and the RCE manager
        record their journals on worker threads — a ``pb_act`` runs on the
        browser thread, an ``rce_exec`` on a worker — and an ``asyncio.Queue``
        is not thread-safe. A call from off the loop is handed to the loop with
        ``call_soon_threadsafe`` rather than touching the queue directly, which
        is what keeps a live journal from corrupting the socket's queue.
        """
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not loop:
                try:
                    loop.call_soon_threadsafe(self._publish_now, uid, event)
                    return
                except RuntimeError:  # pragma: no cover - loop closing
                    return
        self._publish_now(uid, event)

    def _publish_now(self, uid: int, event: dict) -> None:
        """The loop-thread half of :meth:`publish`."""
        self.published += 1
        key = coalesce_key(event)
        if key is not None:
            buf = self._pending.setdefault(uid, {})
            buf[key] = buf.get(key, "") + str(event.get("text") or "")
            return
        # Not a delta: flush what came before it so the order the model
        # produced is the order the browser paints.
        self._flush(uid)
        self._dispatch(uid, "event", event)

    def publish_many(self, uid: int, events: list[dict]) -> None:
        for event in events:
            self.publish(uid, event)

    def _dispatch(self, uid: int, kind: str, payload: dict) -> None:
        for sub in list(self._subs.get(uid, ())):
            sub.offer(kind, payload)

    def _flush(self, uid: int) -> None:
        """Emit whatever deltas are buffered for a session, as one frame each."""
        buf = self._pending.pop(uid, None)
        if not buf:
            return
        for key, text in buf.items():
            if not text:
                continue
            self.flushed += 1
            self._dispatch(uid, "delta", _frame_for(key, text))

    async def _ticker(self) -> None:
        """Flush every session's buffer on a fixed cadence."""
        while not self._stopped:
            try:
                await asyncio.sleep(self.tick)
            except asyncio.CancelledError:
                raise
            for uid in list(self._pending):
                self._flush(uid)

    # ---- introspection ----------------------------------------------------
    def stats(self) -> dict:
        return {
            "subscribers": self.subscriber_count(),
            "sessions": len(self._subs),
            "published": self.published,
            "flushed": self.flushed,
            "pending": sum(len(v) for v in self._pending.values()),
        }

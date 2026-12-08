"""Abstract base for IM channel adapters."""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod

import anyio

from ..models import IncomingMessage, OutgoingMessage

log = logging.getLogger(__name__)

# How long a single channel send may block before the loop gives up on it.
# Without a bound, one hung HTTP request / WebSocket ack stalls every message
# queued behind it on that channel.
DEFAULT_SEND_TIMEOUT = 60.0

# Uploads are legitimately slow (chunked transfer of up to ~100MB), so media
# sends get a much larger bound than plain text.
DEFAULT_MEDIA_SEND_TIMEOUT = 600.0

# Log a warning when a message sat in the queues longer than this (seconds).
_BACKLOG_WARN_AGE = 10.0

# A superseded message this fresh is still delivered: it is the tail of the
# turn that just finished, not stale backlog from a previous request. Without
# this grace, a follow-up message would truncate the previous answer's last
# few seconds of output.
_SUPERSEDED_GRACE_SECONDS = 5.0

# Fallback defaults; App overrides these from settings when it starts channels.
_DEFAULT_OUTBOUND_MAX_AGE = 30.0
_DEFAULT_MERGE_PROGRESS = True
_DEFAULT_MERGE_MAX_CHARS = 2000


def _is_progress(msg: OutgoingMessage) -> bool:
    """A tool-progress line (🔧/📖/✏️ …) that may be merged with its neighbours."""
    return bool((msg.data or {}).get("progress"))


def _merge_progress(batch: list[OutgoingMessage], max_chars: int) -> OutgoingMessage:
    """Combine consecutive progress messages into one delivery."""
    base = batch[0]
    text = "\n".join(m.text for m in batch if m.text)[:max_chars]
    data = dict(base.data or {})
    data["merged"] = len(batch)
    return OutgoingMessage(
        text=text,
        user_id=base.user_id,
        channel=base.channel,
        type=base.type,
        data=data,
        conversation_id=base.conversation_id,
        # Keep the oldest timestamp so age-based dropping still sees the
        # batch's real queue age.
        created_at=base.created_at,
    )


class BaseChannel(ABC):
    """An IM channel that receives messages and sends replies."""

    # Per-send hard timeout (seconds). Overridable per adapter.
    send_timeout: float = DEFAULT_SEND_TIMEOUT
    media_send_timeout: float = DEFAULT_MEDIA_SEND_TIMEOUT

    # Minimum spacing between two sends in the same conversation (seconds).
    # 0 disables pacing. Adapters that talk to rate-limited platforms set this
    # to match the platform quota (e.g. WeCom allows 30 messages/minute per
    # conversation, so 2.0s). Pacing is applied by ``send_loop``.
    min_send_interval: float = 0.0

    # Drop deliverable messages that spent longer than this in the outbound
    # queue. A stale reply is worse than no reply: the user sees an answer to
    # a question they already moved past. 0 disables the check.
    outbound_max_age: float = _DEFAULT_OUTBOUND_MAX_AGE

    # Superseded messages younger than this are delivered (see the module
    # constant). Mostly exposed so tests can disable the grace.
    superseded_grace: float = _SUPERSEDED_GRACE_SECONDS

    # Coalesce consecutive queued tool-progress messages into one send.
    merge_progress: bool = _DEFAULT_MERGE_PROGRESS
    merge_progress_max_chars: int = _DEFAULT_MERGE_MAX_CHARS

    # Set by ``App.run``: conversation_id → newest inbound turn epoch, and the
    # channel instance id used as the key prefix. Messages stamped with an
    # older ``data["_epoch"]`` are superseded and skipped.
    _conv_epoch: dict[tuple[str, str], int] | None = None
    _channel_key: str = ""

    def __init__(self, send_stream: anyio.abc.ObjectSendStream[IncomingMessage]) -> None:
        self.send_stream = send_stream

    @abstractmethod
    async def start(self) -> None:
        """Start polling / listening for incoming messages."""

    @abstractmethod
    async def send_reply(self, msg: OutgoingMessage) -> None:
        """Send a reply back through this channel."""

    async def turn_finished(self, msg: OutgoingMessage) -> None:
        """Called when the inbound turn for ``msg.conversation_id`` ends.

        Channels that need an explicit end-of-turn signal (the relay channel
        acks the delivery here) override this. The default is a no-op.
        """

    def delivers(self, msg: OutgoingMessage) -> bool:
        """Whether this channel will actually deliver ``msg``.

        Adapters that can only render some message types (the IM channels only
        send ``text`` in ``send_reply``) override this so ``send_loop`` does
        not spend their per-conversation pacing budget on messages nobody will
        ever see. The agent emits a high-frequency stream of transient
        ``system`` frames; pacing those starves the real replies behind them.
        """
        return True

    def send_interval_for(self, msg: OutgoingMessage) -> float:
        """Pacing interval to apply before sending ``msg`` (0 = send now)."""
        return self.min_send_interval

    def send_timeout_for(self, msg: OutgoingMessage) -> float:
        """Hard timeout for one send; media uploads get a larger budget."""
        data = msg.data or {}
        if data.get("file_path") or data.get("image_path") or data.get("image_url"):
            return self.media_send_timeout
        return self.send_timeout

    def _is_superseded(self, msg: OutgoingMessage, key: str) -> bool:
        """Whether a newer inbound turn has made this queued message obsolete."""
        epoch = (msg.data or {}).get("_epoch")
        if epoch is None or self._conv_epoch is None:
            return False
        newest = self._conv_epoch.get((self._channel_key, key), 0)
        return epoch < newest

    def _coalesce_progress(
        self,
        first: OutgoingMessage,
        recv: anyio.abc.ObjectReceiveStream[OutgoingMessage],
        pending: OutgoingMessage | None,
    ) -> tuple[OutgoingMessage, OutgoingMessage | None]:
        """Pull immediately-available progress frames into ``first``.

        Only consecutive progress messages for the same conversation are
        merged. The first non-progress message is returned as ``pending`` so
        the caller can process it on the next iteration without re-queuing.
        """
        if pending is not None or not self.merge_progress or not self.delivers(first):
            return first, pending

        first_key = first.conversation_id or first.user_id
        batch = [first]
        size = len(first.text or "")
        while size < self.merge_progress_max_chars:
            try:
                nxt = recv.receive_nowait()
            except (anyio.WouldBlock, anyio.EndOfStream, anyio.ClosedResourceError):
                break
            if (nxt.data or {}).get("_turn_end") or not _is_progress(nxt) or not self.delivers(nxt):
                pending = nxt
                break
            if (nxt.conversation_id or nxt.user_id) != first_key:
                pending = nxt
                break
            # Stop before exceeding the cap rather than truncating a line.
            if size + len(nxt.text or "") + 1 > self.merge_progress_max_chars:
                pending = nxt
                break
            batch.append(nxt)
            size += len(nxt.text or "") + 1

        if len(batch) == 1:
            return first, pending
        return _merge_progress(batch, self.merge_progress_max_chars), pending

    async def send_loop(self, recv: anyio.abc.ObjectReceiveStream[OutgoingMessage]) -> None:
        """Consume outgoing messages and send them.

        A failed send must not kill this loop: every channel shares one task
        group in ``App.run``, so an escaping exception would cancel the whole
        application over a single transient network error.

        Sends are bounded by ``send_timeout`` and spaced by ``min_send_interval``
        so a slow or rate-limited platform cannot stall the queue indefinitely.

        The queue is unbounded and can fall minutes behind on a rate-limited
        platform. Three safeguards keep a fresh reply from being buried behind
        stale ones:

        * ``_is_superseded`` drops messages from an older inbound turn once a
          newer one has arrived for the same conversation.
        * ``outbound_max_age`` drops anything that waited too long.
        * consecutive tool-progress lines are merged into one send.
        """
        last_sent: dict[str, float] = {}
        pending: OutgoingMessage | None = None
        while True:
            if pending is not None:
                msg, pending = pending, None
            else:
                try:
                    msg = await recv.receive()
                except anyio.EndOfStream:
                    return
                except anyio.ClosedResourceError:
                    return

            if (msg.data or {}).get("_turn_end"):
                try:
                    await self.turn_finished(msg)
                except Exception:
                    log.exception(
                        "%s: failed to finish turn for %s",
                        type(self).__name__, msg.conversation_id,
                    )
                continue

            key = msg.conversation_id or msg.user_id

            # Merge queued progress lines before spending a pacing slot.
            msg, pending = self._coalesce_progress(msg, recv, pending)

            # A new inbound message supersedes everything still queued from
            # earlier turns; delivering those old replies ahead of the fresh
            # one is exactly the "user gets reply2 instead of reply5" bug.
            # Very fresh messages are kept: they are the previous turn's tail,
            # not backlog.
            if self._is_superseded(msg, key) and (
                time.monotonic() - msg.created_at > self.superseded_grace
            ):
                log.info(
                    "%s: dropping superseded message to %s (conversation=%s, epoch=%s)",
                    type(self).__name__, msg.user_id, key, (msg.data or {}).get("_epoch"),
                )
                continue

            deliverable = self.delivers(msg)
            if deliverable and self.outbound_max_age > 0:
                age = time.monotonic() - msg.created_at
                if age > self.outbound_max_age:
                    log.warning(
                        "%s: dropping stale message to %s after %.1fs in queue "
                        "(conversation=%s)",
                        type(self).__name__, msg.user_id, age, key,
                    )
                    continue

            # Messages this channel drops (non-text status frames) still flow
            # through the queue, but they must not burn the conversation's
            # pacing budget — otherwise a burst of invisible frames delays the
            # real answer by minutes on a rate-limited platform.
            interval = self.send_interval_for(msg) if deliverable else 0.0
            if interval > 0:
                wait = last_sent.get(key, 0.0) + interval - time.monotonic()
                if wait > 0:
                    await anyio.sleep(wait)

            started = time.monotonic()
            age = started - msg.created_at
            timeout = self.send_timeout_for(msg)
            try:
                with anyio.fail_after(timeout):
                    await self.send_reply(msg)
                elapsed = time.monotonic() - started
                if not deliverable:
                    log.debug(
                        "%s: discarded non-deliverable frame for %s (queued %.2fs)",
                        type(self).__name__, msg.user_id, age,
                    )
                elif age > _BACKLOG_WARN_AGE:
                    log.warning(
                        "%s: sent queued message to %s after %.1fs in queue "
                        "(send took %.2fs, conversation=%s)",
                        type(self).__name__, msg.user_id, age, elapsed, key,
                    )
                else:
                    log.debug(
                        "%s: sent to %s in %.2fs (queued %.2fs)",
                        type(self).__name__, msg.user_id, elapsed, age,
                    )
            except TimeoutError:
                log.error(
                    "%s: send to %s timed out after %.0fs, message dropped",
                    type(self).__name__, msg.user_id, timeout,
                )
            except Exception:
                log.exception(
                    "%s: failed to send reply to %s, message dropped",
                    type(self).__name__, msg.user_id,
                )
            finally:
                # Pace from the last attempt even when it failed, otherwise a
                # failing platform is hammered in a tight retry loop. Sends we
                # did not pace must not start a new pacing window either.
                if interval > 0:
                    last_sent[key] = time.monotonic()

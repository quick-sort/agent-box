"""Tests for agent_box.channels."""

from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest

from agent_box.models import IncomingMessage, OutgoingMessage
from agent_box.channels.base import BaseChannel


# ── BaseChannel ──

def test_base_channel_is_abstract():
    with pytest.raises(TypeError):
        BaseChannel(MagicMock())


def test_base_channel_subclass():
    class Dummy(BaseChannel):
        async def start(self): pass
        async def send_reply(self, msg): pass

    d = Dummy(MagicMock())
    assert d.send_stream is not None


@pytest.mark.anyio
async def test_send_loop():
    """send_loop should call send_reply for each outgoing message."""
    replies = []

    class Collector(BaseChannel):
        async def start(self): pass
        async def send_reply(self, msg: OutgoingMessage):
            replies.append(msg)

    send, recv = anyio.create_memory_object_stream[OutgoingMessage](4)
    channel = Collector(MagicMock())

    async with anyio.create_task_group() as tg:
        tg.start_soon(channel.send_loop, recv)
        await send.send(OutgoingMessage(text="a", user_id="u1"))
        await send.send(OutgoingMessage(text="b", user_id="u1"))
        await send.aclose()

    assert len(replies) == 2
    assert replies[0].text == "a"
    assert replies[1].text == "b"


@pytest.mark.anyio
async def test_send_loop_survives_send_reply_error():
    """A failing send_reply must not kill the loop; later messages still go out."""
    replies = []

    class Flaky(BaseChannel):
        async def start(self): pass
        async def send_reply(self, msg: OutgoingMessage):
            if msg.text == "bad":
                raise RuntimeError("network down")
            replies.append(msg)

    send, recv = anyio.create_memory_object_stream[OutgoingMessage](4)
    channel = Flaky(MagicMock())

    async with anyio.create_task_group() as tg:
        tg.start_soon(channel.send_loop, recv)
        await send.send(OutgoingMessage(text="bad", user_id="u1"))
        await send.send(OutgoingMessage(text="good", user_id="u1"))
        await send.aclose()

    assert [m.text for m in replies] == ["good"]


@pytest.mark.anyio
async def test_send_loop_times_out_hung_send():
    """A send that never returns is abandoned; later messages still go out."""
    replies = []

    class Hanging(BaseChannel):
        send_timeout = 0.05

        async def start(self): pass
        async def send_reply(self, msg: OutgoingMessage):
            if msg.text == "hang":
                await anyio.sleep(5)
            replies.append(msg)

    send, recv = anyio.create_memory_object_stream[OutgoingMessage](4)
    channel = Hanging(MagicMock())

    async with anyio.create_task_group() as tg:
        tg.start_soon(channel.send_loop, recv)
        await send.send(OutgoingMessage(text="hang", user_id="u1"))
        await send.send(OutgoingMessage(text="after", user_id="u1"))
        await send.aclose()

    assert [m.text for m in replies] == ["after"]


@pytest.mark.anyio
async def test_send_loop_paces_per_conversation():
    """Consecutive sends to one conversation are spaced by min_send_interval."""
    import time as _time

    sent_at: list[float] = []

    class Paced(BaseChannel):
        min_send_interval = 0.1

        async def start(self): pass
        async def send_reply(self, msg: OutgoingMessage):
            sent_at.append(_time.monotonic())

    send, recv = anyio.create_memory_object_stream[OutgoingMessage](4)
    channel = Paced(MagicMock())

    async with anyio.create_task_group() as tg:
        tg.start_soon(channel.send_loop, recv)
        await send.send(OutgoingMessage(text="a", user_id="u1"))
        await send.send(OutgoingMessage(text="b", user_id="u1"))
        await send.aclose()

    assert len(sent_at) == 2
    assert sent_at[1] - sent_at[0] >= 0.09


@pytest.mark.anyio
async def test_send_loop_does_not_pace_undeliverable_messages():
    """Frames the channel drops must not delay deliverable messages.

    A turn can emit thousands of transient system frames. Pacing those (2.1s
    each on WeCom) starves the real reply behind them — the queue grows faster
    than it drains and the user never sees anything.
    """
    import time as _time
    from agent_box.models import MessageType

    sent_at: list[float] = []

    class Paced(BaseChannel):
        min_send_interval = 0.2

        def delivers(self, msg: OutgoingMessage) -> bool:
            return msg.type == MessageType.text

        async def start(self): pass
        async def send_reply(self, msg: OutgoingMessage):
            if msg.type == MessageType.text:
                sent_at.append(_time.monotonic())

    send, recv = anyio.create_memory_object_stream[OutgoingMessage](16)
    channel = Paced(MagicMock())

    start = _time.monotonic()
    async with anyio.create_task_group() as tg:
        tg.start_soon(channel.send_loop, recv)
        for i in range(20):
            await send.send(OutgoingMessage(
                text="thinking_tokens", user_id="u1", type=MessageType.system,
            ))
        await send.send(OutgoingMessage(text="answer", user_id="u1", type=MessageType.text))
        await send.aclose()

    assert len(sent_at) == 1
    assert sent_at[0] - start < 0.15


@pytest.mark.anyio
async def test_send_loop_drops_stale_message():
    """A message that waited longer than outbound_max_age must not be sent.

    Reproduces the WeCom symptom: scheduled replies back up behind the 2.1s
    pacing and are delivered minutes later, so a fresh user question gets an
    answer to an older one.
    """
    import time as _time

    sent: list[str] = []

    class Fresh(BaseChannel):
        outbound_max_age = 0.5

        async def start(self): pass
        async def send_reply(self, msg: OutgoingMessage):
            sent.append(msg.text)

    send, recv = anyio.create_memory_object_stream[OutgoingMessage](16)
    stale = OutgoingMessage(text="old-reply", user_id="u1")
    stale.created_at = _time.monotonic() - 10
    await send.send(stale)
    await send.send(OutgoingMessage(text="fresh-reply", user_id="u1"))
    await send.aclose()

    channel = Fresh(MagicMock())
    async with anyio.create_task_group() as tg:
        tg.start_soon(channel.send_loop, recv)

    assert sent == ["fresh-reply"]


@pytest.mark.anyio
async def test_send_loop_drops_superseded_message():
    """Messages from an older turn are dropped once a newer turn arrives."""
    sent: list[str] = []

    class Superseding(BaseChannel):
        superseded_grace = 0.0

        async def start(self): pass
        async def send_reply(self, msg: OutgoingMessage):
            sent.append(msg.text)

    send, recv = anyio.create_memory_object_stream[OutgoingMessage](16)
    await send.send(OutgoingMessage(text="reply2", user_id="u1", data={"_epoch": 2}))
    await send.send(OutgoingMessage(text="reply3", user_id="u1", data={"_epoch": 3}))
    await send.send(OutgoingMessage(text="reply5", user_id="u1", data={"_epoch": 5}))
    await send.aclose()

    channel = Superseding(MagicMock())
    channel._channel_key = "wecom:test"
    channel._conv_epoch = {("wecom:test", "u1"): 5}

    async with anyio.create_task_group() as tg:
        tg.start_soon(channel.send_loop, recv)

    assert sent == ["reply5"]


@pytest.mark.anyio
async def test_send_loop_merges_progress_messages():
    """Consecutive queued tool-progress lines are delivered as one message."""
    sent: list[str] = []

    class Merging(BaseChannel):
        async def start(self): pass
        async def send_reply(self, msg: OutgoingMessage):
            sent.append(msg.text)

    send, recv = anyio.create_memory_object_stream[OutgoingMessage](16)
    await send.send(OutgoingMessage(
        text="🔧 Bash: ls", user_id="u1", data={"progress": True},
    ))
    await send.send(OutgoingMessage(
        text="📖 Read: a.py", user_id="u1", data={"progress": True},
    ))
    await send.send(OutgoingMessage(text="final answer", user_id="u1"))
    await send.aclose()

    channel = Merging(MagicMock())
    async with anyio.create_task_group() as tg:
        tg.start_soon(channel.send_loop, recv)

    assert sent == ["🔧 Bash: ls\n📖 Read: a.py", "final answer"]


@pytest.mark.anyio
async def test_send_loop_merge_stops_before_char_limit():
    """A merge that would exceed the cap keeps the next line separate."""
    sent: list[str] = []

    class Merging(BaseChannel):
        merge_progress_max_chars = 10

        async def start(self): pass
        async def send_reply(self, msg: OutgoingMessage):
            sent.append(msg.text)

    send, recv = anyio.create_memory_object_stream[OutgoingMessage](16)
    await send.send(OutgoingMessage(
        text="aaaaa", user_id="u1", data={"progress": True},
    ))
    await send.send(OutgoingMessage(
        text="bbbbb", user_id="u1", data={"progress": True},
    ))
    await send.aclose()

    channel = Merging(MagicMock())
    async with anyio.create_task_group() as tg:
        tg.start_soon(channel.send_loop, recv)

    assert sent == ["aaaaa", "bbbbb"]


# ── WeixinChannel ──

@pytest.mark.anyio
async def test_weixin_start_polls_and_emits(tmp_path):
    """WeixinChannel.start() should poll and emit IncomingMessage."""
    from agent_box.channels.weixin import WeixinChannel

    fake_poll = MagicMock()
    fake_poll.messages = [
        {"from_user_id": "wx_user", "item_list": [{"type": 1, "text_item": {"text": "hi"}}]},
    ]

    fake_account = MagicMock()
    fake_account.poll_once = MagicMock(return_value=fake_poll)

    send, recv = anyio.create_memory_object_stream[IncomingMessage](4)

    with patch("agent_box.channels.weixin.AccountClient") as MockAC, \
         patch("agent_box.channels.weixin._resolve_account_id", return_value="fake_id"):
        MockAC.from_store.return_value = fake_account
        channel = WeixinChannel(send)
        channel.account = fake_account

        # Run start() but cancel after first poll
        async with anyio.create_task_group() as tg:
            async def run_then_cancel():
                await channel.start()

            async def stop_after_message():
                msg = await recv.receive()
                assert msg.text == "hi"
                assert msg.user_id == "wx_user"
                assert msg.channel == "weixin"
                tg.cancel_scope.cancel()

            tg.start_soon(run_then_cancel)
            tg.start_soon(stop_after_message)


@pytest.mark.anyio
async def test_weixin_start_skips_empty_text(tmp_path):
    """Messages with no text should be skipped."""
    from agent_box.channels.weixin import WeixinChannel

    fake_poll = MagicMock()
    fake_poll.messages = [
        {"from_user_id": "wx_user", "item_list": [{"type": 2, "image_item": {}}]},  # image, no text
    ]

    fake_account = MagicMock()
    # First poll returns image-only, then raise to stop
    fake_account.poll_once = MagicMock(side_effect=[fake_poll, TimeoutError()])

    send, recv = anyio.create_memory_object_stream[IncomingMessage](4)

    with patch("agent_box.channels.weixin.AccountClient"):
        channel = WeixinChannel.__new__(WeixinChannel)
        channel.send_stream = send
        channel._account_id = "fake-account"
        channel._store = MagicMock()
        channel.account = fake_account

        async with anyio.create_task_group() as tg:
            async def run_start():
                await channel.start()

            async def timeout_stop():
                await anyio.sleep(0.5)
                tg.cancel_scope.cancel()

            tg.start_soon(run_start)
            tg.start_soon(timeout_stop)

    # recv should be empty — no text messages were emitted
    with pytest.raises((anyio.WouldBlock, anyio.EndOfStream)):
        recv.receive_nowait()


@pytest.mark.anyio
async def test_weixin_send_reply():
    from agent_box.channels.weixin import WeixinChannel

    fake_account = MagicMock()
    fake_account.send_text = MagicMock()

    with patch("agent_box.channels.weixin.AccountClient"):
        channel = WeixinChannel.__new__(WeixinChannel)
        channel._account_id = "fake-account"
        channel._store = MagicMock()
        channel.account = fake_account

        await channel.send_reply(OutgoingMessage(text="reply", user_id="wx_user"))

    fake_account.send_text.assert_called_once()
    call_kwargs = fake_account.send_text.call_args
    assert call_kwargs.kwargs.get("to_user_id") == "wx_user" or "wx_user" in str(call_kwargs)


@pytest.mark.anyio
async def test_weixin_send_reply_retries_on_timeout():
    """A transient TimeoutError is retried once and the reply still goes out."""
    from agent_box.channels.weixin import WeixinChannel

    fake_account = MagicMock()
    fake_account.send_text = MagicMock(
        side_effect=[TimeoutError("POST sendmessage timed out after 15.0s"), None]
    )

    with patch("agent_box.channels.weixin.AccountClient"), \
         patch("anyio.sleep", new=AsyncMock()) as fake_sleep:
        channel = WeixinChannel.__new__(WeixinChannel)
        channel._account_id = "fake-account"
        channel._store = MagicMock()
        channel.account = fake_account

        await channel.send_reply(OutgoingMessage(text="reply", user_id="wx_user"))

    assert fake_account.send_text.call_count == 2
    fake_sleep.assert_awaited_once_with(2)


@pytest.mark.anyio
async def test_weixin_send_reply_gives_up_after_second_failure():
    """Two failed attempts drop the message without raising (send_loop safety net)."""
    from agent_box.channels.weixin import WeixinChannel

    fake_account = MagicMock()
    fake_account.send_text = MagicMock(side_effect=TimeoutError("still down"))

    with patch("agent_box.channels.weixin.AccountClient"), \
         patch("anyio.sleep", new=AsyncMock()):
        channel = WeixinChannel.__new__(WeixinChannel)
        channel._account_id = "fake-account"
        channel._store = MagicMock()
        channel.account = fake_account

        # Should not raise; both attempts were logged and the message dropped.
        await channel.send_reply(OutgoingMessage(text="reply", user_id="wx_user"))

    assert fake_account.send_text.call_count == 2


@pytest.mark.anyio
async def test_weixin_handles_poll_exception():
    """Exceptions during poll should be caught and not crash the loop."""
    from agent_box.channels.weixin import WeixinChannel

    fake_account = MagicMock()
    call_count = 0

    def poll_side_effect():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise ConnectionError("network down")
        raise TimeoutError()  # stop loop

    fake_account.poll_once = MagicMock(side_effect=poll_side_effect)

    send, recv = anyio.create_memory_object_stream[IncomingMessage](4)

    with patch("agent_box.channels.weixin.AccountClient.from_store", return_value=fake_account):
        channel = WeixinChannel.__new__(WeixinChannel)
        channel.send_stream = send
        channel._account_id = "fake-account"
        channel._store = MagicMock()
        channel.account = fake_account

        async with anyio.create_task_group() as tg:
            tg.start_soon(channel.start)
            await anyio.sleep(2)
            tg.cancel_scope.cancel()

    assert call_count >= 2  # survived the first exception


# ── TuiChannel ──

@pytest.mark.anyio
async def test_tui_channel_has_app():
    """TuiChannel should create an AgentBoxApp instance."""
    from agent_box.channels.tui import TuiChannel, AgentBoxApp

    send, recv = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = TuiChannel(send)
    assert isinstance(channel._app, AgentBoxApp)


@pytest.mark.anyio
async def test_tui_send_reply_when_not_running():
    """send_reply should not crash when app is not running."""
    from agent_box.channels.tui import TuiChannel

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = TuiChannel(send)
    # App is not running, should silently skip
    await channel.send_reply(OutgoingMessage(text="hello back", user_id="local"))


# ── WeixinChannel file sending ──


@pytest.mark.anyio
async def test_weixin_send_reply_with_file_path():
    """send_reply with file_path should call MediaClient.send_file."""
    from agent_box.channels.weixin import WeixinChannel

    fake_account = MagicMock()
    fake_account.media = MagicMock()
    fake_account.media.send_file = MagicMock()

    with patch("agent_box.channels.weixin.AccountClient"):
        channel = WeixinChannel.__new__(WeixinChannel)
        channel.send_stream = MagicMock()
        channel._account_id = "fake-account"
        channel._store = MagicMock()
        channel.account = fake_account

        await channel.send_reply(OutgoingMessage(
            text="report",
            user_id="wx_user",
            data={"file_path": "/tmp/report.pdf"},
        ))

    fake_account.media.send_file.assert_called_once()
    call_kwargs = fake_account.media.send_file.call_args
    assert call_kwargs.kwargs.get("file_path") == "/tmp/report.pdf"
    assert call_kwargs.kwargs.get("to_user_id") == "wx_user"


@pytest.mark.anyio
async def test_weixin_send_reply_with_image_path():
    """send_reply with image_path should call send_file with forced_kind='image'."""
    from agent_box.channels.weixin import WeixinChannel

    fake_account = MagicMock()
    fake_account.media = MagicMock()
    fake_account.media.send_file = MagicMock()

    with patch("agent_box.channels.weixin.AccountClient"):
        channel = WeixinChannel.__new__(WeixinChannel)
        channel.send_stream = MagicMock()
        channel._account_id = "fake-account"
        channel._store = MagicMock()
        channel.account = fake_account

        await channel.send_reply(OutgoingMessage(
            text="photo",
            user_id="wx_user",
            data={"image_path": "/tmp/photo.jpg"},
        ))

    fake_account.media.send_file.assert_called_once()
    call_kwargs = fake_account.media.send_file.call_args
    assert call_kwargs.kwargs.get("file_path") == "/tmp/photo.jpg"
    assert call_kwargs.kwargs.get("forced_kind") == "image"


# ── QQ Channel media helpers ──


def test_detect_file_type():
    from agent_box.channels.qq import _detect_file_type, _FILE_TYPE_IMAGE, _FILE_TYPE_VIDEO, _FILE_TYPE_VOICE, _FILE_TYPE_FILE

    assert _detect_file_type("photo.jpg") == _FILE_TYPE_IMAGE
    assert _detect_file_type("photo.png") == _FILE_TYPE_IMAGE
    assert _detect_file_type("anim.gif") == _FILE_TYPE_IMAGE
    assert _detect_file_type("clip.mp4") == _FILE_TYPE_VIDEO
    assert _detect_file_type("clip.mov") == _FILE_TYPE_VIDEO
    assert _detect_file_type("song.mp3") == _FILE_TYPE_VOICE
    assert _detect_file_type("voice.wav") == _FILE_TYPE_VOICE
    assert _detect_file_type("report.pdf") == _FILE_TYPE_FILE
    assert _detect_file_type("data.xlsx") == _FILE_TYPE_FILE
    assert _detect_file_type("archive.zip") == _FILE_TYPE_FILE


def test_detect_file_type_case_insensitive():
    from agent_box.channels.qq import _detect_file_type, _FILE_TYPE_IMAGE

    assert _detect_file_type("photo.JPG") == _FILE_TYPE_IMAGE
    assert _detect_file_type("photo.Png") == _FILE_TYPE_IMAGE


def test_format_size():
    from agent_box.channels.qq import _format_size

    assert _format_size(0) == "0B"
    assert _format_size(1023) == "1023B"
    assert _format_size(1024) == "1.0KB"
    assert _format_size(1024 * 1024) == "1.0MB"
    assert _format_size(1024 * 1024 * 100) == "100.0MB"


@pytest.mark.anyio
async def test_compute_file_hashes():
    from agent_box.channels.qq import QQChannel

    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
        f.write(b"hello world test data for hashing")
        f.flush()
        path = f.name

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send

    hashes = await channel._compute_file_hashes(path)

    assert "md5" in hashes
    assert "sha1" in hashes
    assert "md5_10m" in hashes
    assert len(hashes["md5"]) == 32
    assert len(hashes["sha1"]) == 40
    # File is small, md5_10m should equal md5
    assert hashes["md5_10m"] == hashes["md5"]

    import os
    os.unlink(path)


@pytest.mark.anyio
async def test_read_chunk_and_hash():
    from agent_box.channels.qq import QQChannel

    import tempfile
    content = b"0123456789abcdef"  # 16 bytes
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
        f.write(content)
        f.flush()
        path = f.name

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send

    data, md5_hex = await channel._read_chunk_and_hash(path, 4, 8)
    assert data == b"456789ab"
    assert len(md5_hex) == 32

    import os
    os.unlink(path)


@pytest.mark.anyio
async def test_chunked_upload_success():
    """Full chunked upload flow with mocked API and HTTP."""
    from agent_box.channels.qq import QQChannel, _FILE_TYPE_FILE
    from unittest.mock import AsyncMock, patch

    import tempfile
    content = b"A" * 1000
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
        f.write(content)
        f.flush()
        path = f.name

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send

    api_responses = [
        # upload_prepare
        {"upload_id": "uid-123", "block_size": 500, "parts": [
            {"index": 1, "presigned_url": "https://cos.example.com/part1"},
            {"index": 2, "presigned_url": "https://cos.example.com/part2"},
        ]},
        # upload_part_finish for part 1
        {},
        # upload_part_finish for part 2
        {},
        # complete_upload
        {"file_info": "serialized_file_info_abc", "file_uuid": "f-uuid"},
    ]
    call_count = 0

    async def mock_api_post(path, body):
        nonlocal call_count
        resp = api_responses[call_count]
        call_count += 1
        return resp

    channel._api_post = mock_api_post
    channel._put_chunk = AsyncMock(return_value=True)
    channel._compute_file_hashes = AsyncMock(return_value={
        "md5": "a" * 32, "sha1": "b" * 40, "md5_10m": "a" * 32,
    })

    file_info = await channel._chunked_upload("user-123", "c2c", path, _FILE_TYPE_FILE)

    assert file_info == "serialized_file_info_abc"
    assert channel._put_chunk.call_count == 2
    assert call_count == 4

    import os
    os.unlink(path)


@pytest.mark.anyio
async def test_chunked_upload_prepare_fails():
    """chunked_upload returns None when upload_prepare fails."""
    from agent_box.channels.qq import QQChannel, _FILE_TYPE_FILE

    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
        f.write(b"test data")
        f.flush()
        path = f.name

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send

    channel._api_post = AsyncMock(return_value={})  # no upload_id
    channel._compute_file_hashes = AsyncMock(return_value={
        "md5": "a" * 32, "sha1": "b" * 40, "md5_10m": "a" * 32,
    })

    file_info = await channel._chunked_upload("user-123", "c2c", path, _FILE_TYPE_FILE)
    assert file_info is None

    import os
    os.unlink(path)


@pytest.mark.anyio
async def test_chunked_upload_file_not_found():
    from agent_box.channels.qq import QQChannel, _FILE_TYPE_FILE

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send

    file_info = await channel._chunked_upload("user-123", "c2c", "/nonexistent/file.txt", _FILE_TYPE_FILE)
    assert file_info is None


@pytest.mark.anyio
async def test_send_media_calls_chunked_upload():
    """_send_media should detect file type and send media message."""
    from agent_box.channels.qq import QQChannel

    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        f.write(b"pdf content")
        f.flush()
        path = f.name

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send

    api_calls: list[tuple[str, dict]] = []

    async def mock_api_post(path, body):
        api_calls.append((path, body))
        if "upload_prepare" in path:
            return {"upload_id": "uid", "block_size": 1024, "parts": [
                {"index": 1, "presigned_url": "https://cos.example.com/part1"},
            ]}
        if "files" in path and "upload" not in path:
            return {"file_info": "fi-123"}
        if "upload_part_finish" in path:
            return {}
        if path.endswith("/messages"):
            return {"id": "msg-1", "timestamp": "0"}
        return {}

    channel._api_post = mock_api_post
    channel._put_chunk = AsyncMock(return_value=True)

    await channel._send_media("user-123", "c2c", path, msg_id="msg-0")

    # Last API call should be sending the media message
    last_path, last_body = api_calls[-1]
    assert last_path == "/v2/users/user-123/messages"
    assert last_body["msg_type"] == 7
    assert last_body["media"]["file_info"] == "fi-123"
    assert last_body["msg_id"] == "msg-0"

    import os
    os.unlink(path)


@pytest.mark.anyio
async def test_send_reply_with_file_path():
    """send_reply with file_path in data should call _send_media."""
    from agent_box.channels.qq import QQChannel

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send
    channel._last_msg_id = {"c2c:user-1": "msg-0"}

    called_with = {}

    async def mock_send_media(target_id, target_type, file_path, *, msg_id=None, msg_seq=None):
        called_with["target_id"] = target_id
        called_with["target_type"] = target_type
        called_with["file_path"] = file_path
        called_with["msg_id"] = msg_id

    channel._send_media = mock_send_media

    await channel.send_reply(OutgoingMessage(
        text="report",
        user_id="c2c:user-1",
        data={"file_path": "/tmp/report.pdf"},
    ))

    assert called_with["target_id"] == "user-1"
    assert called_with["target_type"] == "c2c"
    assert called_with["file_path"] == "/tmp/report.pdf"
    assert called_with["msg_id"] == "msg-0"


@pytest.mark.anyio
async def test_send_reply_with_image_path_fallback():
    """send_reply with image_path (legacy) should still use _send_image."""
    from agent_box.channels.qq import QQChannel

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send
    channel._last_msg_id = {"c2c:user-1": "msg-0"}

    called_with = {}

    async def mock_send_image(target_id, target_type, *, image_url=None, image_path=None, msg_id=None, msg_seq=None):
        called_with["target_id"] = target_id
        called_with["image_path"] = image_path

    channel._send_image = mock_send_image

    await channel.send_reply(OutgoingMessage(
        text="photo",
        user_id="c2c:user-1",
        data={"image_path": "/tmp/photo.jpg"},
    ))

    assert called_with["target_id"] == "user-1"
    assert called_with["image_path"] == "/tmp/photo.jpg"


# ── QQ Channel passive-reply window ──


def _make_qq_anchor(msg_id="msg-0", age=0.0, used=0):
    import time

    from agent_box.channels.qq import QQChannel

    channel = QQChannel.__new__(QQChannel)
    channel._last_msg_id = {"c2c:user-1": msg_id}
    channel._passive_received_at = {"c2c:user-1": time.time() - age}
    channel._passive_replies = {"c2c:user-1": used}
    return channel


def test_qq_passive_reply_stops_after_five():
    """QQ accepts at most 5 replies per inbound msg_id; the 6th goes proactive."""
    channel = _make_qq_anchor()

    replies = [channel._next_passive_reply("c2c:user-1") for _ in range(6)]

    assert [r[0] for r in replies[:5]] == ["msg-0"] * 5
    assert [r[1] for r in replies[:5]] == [1, 2, 3, 4, 5]
    assert replies[5][0] is None


def test_qq_passive_reply_expires_after_five_minutes():
    """A long-running turn outlives the 5-minute anchor; reply goes proactive."""
    channel = _make_qq_anchor(age=301)

    msg_id, _ = channel._next_passive_reply("c2c:user-1")

    assert msg_id is None


def test_qq_passive_reply_rejects_unknown_anchor():
    from agent_box.channels.qq import QQChannel

    channel = QQChannel.__new__(QQChannel)
    channel._last_msg_id = {}

    msg_id, msg_seq = channel._next_passive_reply("c2c:user-1")

    assert msg_id is None
    assert 0 <= msg_seq < 65536


# ── QQ Channel voice transcription (GLM ASR) ──


@pytest.mark.anyio
async def test_atts_text_with_voice_transcription():
    """A transcribed voice attachment renders its content instead of the file path."""
    from agent_box.channels.qq import QQChannel

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send

    text = channel._atts_text([("语音", "/path/voice.wav", "你好世界")])
    assert text == "用户发送了一段语音，内容: 你好世界"


@pytest.mark.anyio
async def test_atts_text_voice_without_transcription_falls_back_to_path():
    """When transcription is None, voice shows the file path (current behavior)."""
    from agent_box.channels.qq import QQChannel

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send

    text = channel._atts_text([("语音", "/path/voice.wav", None)])
    assert text == "用户发送了一个语音，文件路径: /path/voice.wav"


@pytest.mark.anyio
async def test_atts_text_mixed_image_and_voice():
    """Non-audio attachments keep the path format; voice uses transcription."""
    from agent_box.channels.qq import QQChannel

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send

    text = channel._atts_text([
        ("图片", "/path/img.jpg", None),
        ("语音", "/path/voice.wav", "转写文本"),
    ])
    assert "用户发送了一个图片，文件路径: /path/img.jpg" in text
    assert "用户发送了一段语音，内容: 转写文本" in text


@pytest.mark.anyio
async def test_download_atts_transcribes_audio_when_asr_configured(tmp_path):
    """Audio attachments get transcribed when self._asr is set."""
    from agent_box.channels.qq import QQChannel

    audio_path = tmp_path / "voice.wav"
    audio_path.write_bytes(b"audio")

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send
    channel._download_dir = tmp_path

    channel._asr = MagicMock()
    channel._asr.transcribe = AsyncMock(return_value="识别出的文字")

    channel._download_image = AsyncMock(return_value=str(audio_path))

    atts = [{"content_type": "audio/wav", "url": "https://x/voice.wav", "filename": "voice.wav"}]
    results = await channel._download_atts(atts)

    assert results == [("语音", str(audio_path), "识别出的文字")]
    channel._asr.transcribe.assert_awaited_once_with(str(audio_path))


@pytest.mark.anyio
async def test_download_atts_skips_transcription_when_asr_none(tmp_path):
    """When ASR is not configured, transcription stays None."""
    from agent_box.channels.qq import QQChannel

    audio_path = tmp_path / "voice.wav"
    audio_path.write_bytes(b"audio")

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send
    channel._download_dir = tmp_path
    channel._asr = None
    channel._download_image = AsyncMock(return_value=str(audio_path))

    atts = [{"content_type": "audio/wav", "url": "https://x/voice.wav", "filename": "voice.wav"}]
    results = await channel._download_atts(atts)

    assert results == [("语音", str(audio_path), None)]


@pytest.mark.anyio
async def test_download_atts_transcription_failure_falls_back(tmp_path):
    """When transcription returns None, the tuple keeps None (renders as path)."""
    from agent_box.channels.qq import QQChannel

    audio_path = tmp_path / "voice.wav"
    audio_path.write_bytes(b"audio")

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send
    channel._download_dir = tmp_path

    channel._asr = MagicMock()
    channel._asr.transcribe = AsyncMock(return_value=None)
    channel._download_image = AsyncMock(return_value=str(audio_path))

    atts = [{"content_type": "audio/wav", "url": "https://x/voice.wav", "filename": "voice.wav"}]
    results = await channel._download_atts(atts)

    assert results == [("语音", str(audio_path), None)]


@pytest.mark.anyio
async def test_download_atts_non_audio_not_transcribed(tmp_path):
    """Image/video attachments never trigger transcription."""
    from agent_box.channels.qq import QQChannel

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = QQChannel.__new__(QQChannel)
    channel.send_stream = send
    channel._download_dir = tmp_path

    channel._asr = MagicMock()
    channel._asr.transcribe = AsyncMock(return_value="should-not-be-called")
    channel._download_image = AsyncMock(return_value=str(tmp_path / "img.jpg"))

    atts = [{"content_type": "image/jpeg", "url": "https://x/img.jpg", "filename": "img.jpg"}]
    results = await channel._download_atts(atts)

    assert results == [("图片", str(tmp_path / "img.jpg"), None)]
    channel._asr.transcribe.assert_not_awaited()


@pytest.mark.anyio
async def test_qqchannel_asr_disabled_when_no_key():
    """QQChannel._asr is None when glm_api_key is empty."""
    from agent_box.channels.qq import QQChannel

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    with patch("agent_box.channels.qq.settings") as mock_settings:
        mock_settings.glm_api_key = ""
        mock_settings.glm_asr_model = "glm-asr-2512"
        channel = QQChannel(send)
    assert channel._asr is None


@pytest.mark.anyio
async def test_qqchannel_asr_enabled_when_key_set():
    """QQChannel._asr is a GlmASR instance when glm_api_key is set."""
    from agent_box.channels.qq import QQChannel
    from agent_box.asr.glm import GlmASR

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    with patch("agent_box.channels.qq.settings") as mock_settings:
        mock_settings.glm_api_key = "key-abc"
        mock_settings.glm_asr_model = "glm-asr-2512"
        channel = QQChannel(send)
    assert isinstance(channel._asr, GlmASR)


# ── WecomChannel (multi-instance) ──


def _make_wecom_spec(name="prod", **overrides):
    from agent_box.config import WecomBotConfig
    from agent_box.models import ChannelSpec

    kwargs = {"bot_id": "bid", "secret": "sec", **overrides}
    config = WecomBotConfig(name=name, **kwargs)
    return ChannelSpec(type="wecom", instance_id=f"wecom:{name}", config=config)


def _make_wecom_channel(tmp_path, name="prod", **overrides):
    from agent_box.channels.wecom import WecomChannel

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    spec = _make_wecom_spec(name, **overrides)
    with patch("agent_box.channels.wecom.settings") as mock_settings:
        mock_settings.config_dir = tmp_path
        channel = WecomChannel(send, spec=spec)
    return channel


def test_wecom_channel_uses_instance_id(tmp_path):
    channel = _make_wecom_channel(tmp_path, name="prod")
    assert channel.channel_id == "wecom:prod"
    assert channel._config.bot_id == "bid"
    assert channel._config.secret == "sec"


def test_wecom_download_dir_namespaced(tmp_path):
    a = _make_wecom_channel(tmp_path, name="prod")
    b = _make_wecom_channel(tmp_path, name="test")
    assert str(a._download_dir) != str(b._download_dir)
    assert a._download_dir.name == "downloads"
    assert a._download_dir.parent.name == "prod"
    assert b._download_dir.parent.name == "test"


@pytest.mark.anyio
async def test_wecom_client_constructed_with_full_config(tmp_path):
    from agent_box.channels.wecom import WecomChannel

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    spec = _make_wecom_spec(
        name="prod",
        ws_url="wss://custom",
        scene=3,
        heartbeat_interval=12345,
        request_timeout=9999,
    )

    with patch("agent_box.channels.wecom.WSClient") as MockWS:
        mock_client = MagicMock()
        mock_client.connect = AsyncMock(side_effect=RuntimeError("boom"))
        mock_client.disconnect = AsyncMock()
        MockWS.return_value = mock_client

        with patch("agent_box.channels.wecom.settings") as mock_settings:
            mock_settings.config_dir = tmp_path
            channel = WecomChannel(send, spec=spec)
        await channel.start()

    kwargs = MockWS.call_args.kwargs
    assert kwargs["bot_id"] == "bid"
    assert kwargs["secret"] == "sec"
    assert kwargs["ws_url"] == "wss://custom"
    assert kwargs["scene"] == 3
    assert kwargs["heartbeat_interval"] == 12345
    assert kwargs["request_timeout"] == 9999


@pytest.mark.anyio
async def test_wecom_registers_ws_client_by_instance(tmp_path):
    channel = _make_wecom_channel(tmp_path, name="prod")
    channel._client = MagicMock()

    with patch("agent_box.tools.wecom_mcp.set_ws_client") as mock_set:
        channel._on_authenticated()
        mock_set.assert_called_once_with("wecom:prod", channel._client)

    with patch("agent_box.tools.wecom_mcp.set_ws_client") as mock_set:
        channel._on_disconnected("some reason")
        mock_set.assert_called_once_with("wecom:prod", None)


@pytest.mark.anyio
async def test_wecom_retries_on_frequency_limit(tmp_path, monkeypatch):
    """errcode 846607 is retried with backoff instead of dropped."""
    import types

    channel = _make_wecom_channel(tmp_path)
    calls = {"n": 0}

    async def send_message(chat_id, body):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError(
                "Reply ack error: errcode=846607, errmsg=aibot send msg "
                "frequency limit exceeded"
            )

    fake_client = MagicMock()
    fake_client.send_message = send_message
    channel._client = fake_client
    # Don't actually wait between retries.
    monkeypatch.setattr(
        "agent_box.channels.wecom.asyncio",
        types.SimpleNamespace(sleep=AsyncMock()),
    )

    await channel._send_text("chat-1", "hello")

    assert calls["n"] == 3


@pytest.mark.anyio
async def test_wecom_does_not_retry_other_errors(tmp_path):
    """Non-rate-limit failures are permanent and must not be retried."""
    channel = _make_wecom_channel(tmp_path)
    calls = {"n": 0}

    async def send_message(chat_id, body):
        calls["n"] += 1
        raise RuntimeError("bad chat id")

    fake_client = MagicMock()
    fake_client.send_message = send_message
    channel._client = fake_client

    await channel._send_text("chat-1", "hello")

    assert calls["n"] == 1


def test_split_markdown_short_text_unchanged():
    from agent_box.channels.wecom import _split_markdown

    assert _split_markdown("hello") == ["hello"]


def test_split_markdown_respects_utf8_byte_limit():
    from agent_box.channels.wecom import _split_markdown

    text = "中" * 5000  # 15000 UTF-8 bytes
    chunks = _split_markdown(text, limit=1000)
    assert len(chunks) > 1
    assert all(len(c.encode("utf-8")) <= 1000 for c in chunks)
    assert "".join(chunks) == text


def test_split_markdown_prefers_newline():
    from agent_box.channels.wecom import _split_markdown

    text = "a" * 70 + "\n" + "b" * 50
    chunks = _split_markdown(text, limit=80)
    assert chunks[0].endswith("\n")
    assert "".join(chunks) == text


@pytest.mark.anyio
async def test_wecom_sends_long_text_in_chunks(tmp_path, monkeypatch):
    """A reply over WeCom's 20480-byte markdown cap is split, not rejected."""
    import types

    from agent_box.channels.wecom import _MARKDOWN_MAX_BYTES

    channel = _make_wecom_channel(tmp_path)
    sent: list[str] = []

    async def send_message(chat_id, body):
        sent.append(body["markdown"]["content"])

    fake_client = MagicMock()
    fake_client.send_message = send_message
    channel._client = fake_client
    monkeypatch.setattr(
        "agent_box.channels.wecom.asyncio",
        types.SimpleNamespace(sleep=AsyncMock()),
    )

    text = "x" * (_MARKDOWN_MAX_BYTES + 50)
    await channel._send_text("chat-1", text)

    assert len(sent) == 2
    assert "".join(sent) == text
    assert all(len(c.encode("utf-8")) <= _MARKDOWN_MAX_BYTES for c in sent)


# ── OdooChannel ──


def _make_odoo_channel(send_stream=None):
    from agent_box.channels.odoo import OdooChannel

    if send_stream is None:
        send_stream, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    with patch("agent_box.channels.odoo.settings") as mock_settings:
        mock_settings.odoo_url = "https://odoo.example.com"
        mock_settings.odoo_db = "mydb"
        mock_settings.odoo_login = "bot@example.com"
        mock_settings.odoo_api_key = "key"
        mock_settings.odoo_channel_id = 42
        channel = OdooChannel(send_stream)
    return channel


def test_html_to_text_strips_tags_and_entities():
    from agent_box.channels.odoo import _html_to_text

    assert _html_to_text("<p>Hello&nbsp;<b>world</b></p>") == "Hello world"
    assert _html_to_text(False) == ""
    assert _html_to_text(None) == ""
    assert _html_to_text("") == ""


@pytest.mark.anyio
async def test_odoo_authenticate_resolves_uid_and_partner():
    channel = _make_odoo_channel()
    channel._client = MagicMock()

    calls = []

    async def fake_jsonrpc(service, method, args):
        calls.append((service, method, args))
        if service == "common":
            assert method == "authenticate"
            assert args[:3] == ["mydb", "bot@example.com", "key"]
            return 5
        return [{"partner_id": [7, "Bot"]}]

    channel._jsonrpc = fake_jsonrpc
    await channel._authenticate()

    assert channel._uid == 5
    assert channel._self_partner_id == 7
    # second call is execute_kw reading res.users.partner_id
    assert calls[1][0] == "object" and calls[1][1] == "execute_kw"


@pytest.mark.anyio
async def test_odoo_authenticate_raises_on_failure():
    channel = _make_odoo_channel()

    async def fake_jsonrpc(service, method, args):
        return None

    channel._jsonrpc = fake_jsonrpc
    with pytest.raises(RuntimeError):
        await channel._authenticate()


@pytest.mark.anyio
async def test_odoo_handle_message_emits_incoming_message():
    send, recv = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = _make_odoo_channel(send)
    channel._self_partner_id = 99  # "our" account, should be filtered out

    await channel._handle_message(
        {"id": 1, "author_id": [7, "Alice"], "body": "<p>Hello there</p>", "message_type": "comment"}
    )

    msg = recv.receive_nowait()
    assert msg.text == "Hello there"
    assert msg.user_id == "7"
    assert msg.channel == "odoo"
    with pytest.raises((anyio.WouldBlock, anyio.EndOfStream)):
        recv.receive_nowait()


@pytest.mark.anyio
async def test_odoo_handle_message_skips_own_system_and_empty():
    send, recv = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = _make_odoo_channel(send)
    channel._self_partner_id = 99

    # our own echo
    await channel._handle_message({"id": 1, "author_id": 99, "body": "<p>mine</p>", "message_type": "comment"})
    # system chatter
    await channel._handle_message({"id": 2, "author_id": 7, "body": "<p>created</p>", "message_type": "notification"})
    # empty body
    await channel._handle_message({"id": 3, "author_id": 7, "body": False, "message_type": "comment"})

    with pytest.raises((anyio.WouldBlock, anyio.EndOfStream)):
        recv.receive_nowait()


@pytest.mark.anyio
async def test_odoo_poll_once_advances_cursor_and_dispatches():
    send, recv = anyio.create_memory_object_stream[IncomingMessage](4)
    channel = _make_odoo_channel(send)
    channel._self_partner_id = 99
    channel._last_message_id = 100

    async def fake_execute_kw(model, method, args, kwargs=None):
        assert model == "mail.message" and method == "search_read"
        assert ["id", ">", 100] in args[0]
        return [
            {"id": 101, "author_id": [7, "Alice"], "body": "<p>hi</p>", "message_type": "comment"},
            {"id": 102, "author_id": 99, "body": "<p>mine</p>", "message_type": "comment"},
        ]

    channel._execute_kw = fake_execute_kw
    await channel._poll_once()

    assert channel._last_message_id == 102
    msg = recv.receive_nowait()
    assert msg.text == "hi"
    with pytest.raises((anyio.WouldBlock, anyio.EndOfStream)):
        recv.receive_nowait()


@pytest.mark.anyio
async def test_odoo_send_reply_posts_message():
    channel = _make_odoo_channel()

    calls = []

    async def fake_execute_kw(model, method, args, kwargs=None):
        calls.append((model, method, args, kwargs))

    channel._client = MagicMock()  # just needs to be non-None
    channel._uid = 5
    channel._execute_kw = fake_execute_kw

    await channel.send_reply(OutgoingMessage(text="hello back", user_id="7"))

    assert calls == [
        ("discuss.channel", "message_post", [[42]], {"body": "hello back", "message_type": "comment"})
    ]


@pytest.mark.anyio
async def test_odoo_send_reply_skips_non_text_messages():
    from agent_box.models import MessageType

    channel = _make_odoo_channel()
    channel._client = MagicMock()
    channel._uid = 5
    channel._execute_kw = AsyncMock()

    await channel.send_reply(OutgoingMessage(text="x", user_id="7", type=MessageType.result))

    channel._execute_kw.assert_not_called()


@pytest.mark.anyio
async def test_odoo_send_reply_noop_when_not_authenticated():
    channel = _make_odoo_channel()
    channel._client = MagicMock()
    channel._uid = None
    channel._execute_kw = AsyncMock()

    await channel.send_reply(OutgoingMessage(text="x", user_id="7"))

    channel._execute_kw.assert_not_called()


@pytest.mark.anyio
async def test_odoo_start_noop_when_not_configured():
    """start() should warn and return immediately when required settings are missing."""
    from agent_box.channels.odoo import OdooChannel

    send, _ = anyio.create_memory_object_stream[IncomingMessage](4)
    with patch("agent_box.channels.odoo.settings") as mock_settings:
        mock_settings.odoo_url = ""
        mock_settings.odoo_db = ""
        mock_settings.odoo_login = ""
        mock_settings.odoo_api_key = ""
        mock_settings.odoo_channel_id = 0
        channel = OdooChannel(send)

    # Should return without ever creating an httpx client.
    await channel.start()
    assert channel._client is None

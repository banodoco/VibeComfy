"""ComfyUI's progress and preview events reach the run's observer.

The engine pushes its whole event stream to every subscriber: ``progress`` steps
as JSON text and latent previews as binary frames. The subscription opened
before the prompt is submitted decodes both, hands each one to the run's
observer as it arrives, and still ends on the prompt's own terminal event. The
clock in these tests fails on any sleep, so only an observer the engine's own
events drive can pass them.
"""

from __future__ import annotations

import asyncio
import json
import struct
import time

import pytest

from vibecomfy.runtime.client import ComfyClient, ComfyEventStream, decode_frame
from vibecomfy.runtime.watchdog import Watchdog

PROMPT_ID = "attempt-1"
ORIGIN = "http://127.0.0.1:8188"
CODE = {"1": {"class_type": "KSampler", "inputs": {}}}


@pytest.fixture
def no_sleep(monkeypatch):
    """Fail on any sleep or poll in the code under test."""

    def boom(*_args, **_kwargs):
        raise AssertionError("an event stream must not poll for what the engine pushes")

    monkeypatch.setattr(time, "sleep", boom)
    monkeypatch.setattr(asyncio, "sleep", boom)
    return boom


def _preview_frame(image: bytes, image_type: int = 2, metadata: dict | None = None) -> bytes:
    """One binary frame exactly as ComfyUI's ``server.send_bytes`` builds it."""
    if metadata is None:
        return struct.pack(">I", 1) + struct.pack(">I", image_type) + image
    blob = json.dumps(metadata).encode("utf-8")
    return struct.pack(">I", 4) + struct.pack(">I", len(blob)) + blob + image


class _PushedSocket:
    """The engine's socket, driven by the test rather than by a server."""

    def __init__(self, frames: list) -> None:
        self.frames = list(frames)
        self.reads = 0
        self.closed = False

    async def recv(self):
        assert self.frames, "the client read past the frames this test pushed"
        self.reads += 1
        frame = self.frames.pop(0)
        return json.dumps(frame) if isinstance(frame, dict) else frame

    async def close(self) -> None:
        self.closed = True


def test_every_step_and_preview_reaches_the_observer_before_the_prompt_ends(no_sleep):
    frames = [
        {"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 1}}}},
        {"type": "progress", "data": {"value": 1, "max": 4, "node": "1", "prompt_id": PROMPT_ID}},
        _preview_frame(b"\x89PNG\r\n\x1a\nfirst"),
        {"type": "progress", "data": {"value": 2, "max": 4, "node": "1", "prompt_id": PROMPT_ID}},
        {"type": "execution_success", "data": {"prompt_id": PROMPT_ID, "timestamp": 2}},
    ]
    seen: list[dict] = []
    unread: list[int] = []

    def observer(event: dict) -> None:
        seen.append(event)
        # The frames this test pushed after this one are still unread: the
        # observer is driven by the read, never by a poll after the wait.
        unread.append(len(socket.frames))

    socket = _PushedSocket(frames)

    async def connect(_url: str):
        return socket

    async def drive():
        stream = ComfyEventStream(ORIGIN, client_id=PROMPT_ID, connect=connect, on_event=observer)
        await stream.subscribe()
        await stream.wait_for_prompt(PROMPT_ID, deadline=time.monotonic() + 30)
        return stream

    stream = asyncio.run(drive())

    assert [event["type"] for event in seen] == [
        "status", "progress", "preview", "progress", "execution_success",
    ]
    assert seen[1]["data"] == {"value": 1, "max": 4, "node": "1", "prompt_id": PROMPT_ID}
    assert seen[3]["data"]["value"] == 2
    assert seen[2]["data"]["image"] == b"\x89PNG\r\n\x1a\nfirst"
    assert seen[2]["data"]["image_type"] == "image/png"
    # Each frame was observed while the frames after it were still pending, and
    # the terminal event was the last one read; nothing was read past it.
    assert unread == [4, 3, 2, 1, 0]
    assert socket.reads == 5 and socket.closed
    assert stream.subscribed is False


def test_a_preview_frame_is_an_event_carrying_its_metadata_and_image(no_sleep):
    image = b"\x89PNG\r\n\x1a\nsecond"
    event = decode_frame(
        _preview_frame(image, metadata={"prompt_id": PROMPT_ID, "node_id": "7", "image_type": "image/png"})
    )

    assert event["type"] == "preview"
    assert event["data"]["prompt_id"] == PROMPT_ID and event["data"]["node_id"] == "7"
    assert event["data"]["image"] == image and event["data"]["image_type"] == "image/png"


def test_a_frame_the_engine_never_sends_is_still_refused(no_sleep):
    with pytest.raises(ValueError, match="unsupported Comfy binary event type"):
        decode_frame(struct.pack(">I", 9) + b"payload")
    with pytest.raises(ValueError, match="truncated"):
        decode_frame(b"\x00\x00")


def test_the_observer_named_at_the_wait_wins_over_the_client_default(no_sleep):
    frames = [
        {"type": "progress", "data": {"value": 1, "max": 2, "prompt_id": PROMPT_ID}},
        {"type": "execution_success", "data": {"prompt_id": PROMPT_ID}},
    ]
    socket = _PushedSocket(frames)
    default: list[dict] = []
    named: list[dict] = []

    async def connect(_url: str):
        return socket

    async def drive():
        client = ComfyClient(ORIGIN, on_event=default.append)
        client.events = ComfyEventStream(ORIGIN, client_id=PROMPT_ID, connect=connect, on_event=client.on_event)
        await client.events.subscribe()
        await client.await_prompt_completion(PROMPT_ID, deadline=time.monotonic() + 30, on_event=named.append)

    asyncio.run(drive())

    assert [event["type"] for event in named] == ["progress", "execution_success"]
    assert default == []


def test_the_watchdog_hands_every_frame_to_its_observer_and_still_tracks_the_run(no_sleep):
    seen: list[dict] = []
    watchdog = Watchdog(
        server_url=ORIGIN, client_id="watchdog-1", api_dict=CODE, prompt_id=PROMPT_ID,
        on_event=seen.append,
    )
    watchdog._state.connection_state = "connected"

    asyncio.run(watchdog._handle_ws_message(json.dumps(
        {"type": "execution_start", "data": {"prompt_id": PROMPT_ID}}
    )))
    asyncio.run(watchdog._handle_ws_message(json.dumps(
        {"type": "progress", "data": {"value": 3, "max": 8, "node": "1", "prompt_id": PROMPT_ID}}
    )))
    asyncio.run(watchdog._handle_ws_message(_preview_frame(b"preview-bytes", metadata={"prompt_id": PROMPT_ID})))

    assert [event["type"] for event in seen] == ["execution_start", "progress", "preview"]
    assert seen[2]["data"]["image"] == b"preview-bytes"
    # The watchdog's own report still sees the run it observed.
    assert watchdog.state.current_node_progress == {"value": 3, "max": 8}
    assert [event.value for event in watchdog.recent_progress_events] == [3]

    asyncio.run(watchdog._handle_ws_message(json.dumps(
        {"type": "executing", "data": {"node": None, "prompt_id": PROMPT_ID}}
    )))

    assert [event["type"] for event in seen][-1] == "executing"
    assert watchdog.state.prompt_completed is True


def test_a_watchdog_without_an_observer_still_reads_preview_frames(no_sleep):
    watchdog = Watchdog(server_url=ORIGIN, client_id="watchdog-1", api_dict=CODE)

    asyncio.run(watchdog._handle_ws_message(_preview_frame(b"ignored-bytes")))
    asyncio.run(watchdog._handle_ws_message(json.dumps(
        {"type": "execution_start", "data": {"prompt_id": PROMPT_ID}}
    )))

    assert watchdog.state.prompt_id == PROMPT_ID

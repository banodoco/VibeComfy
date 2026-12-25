from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, Mapping
from urllib.parse import urlsplit

import httpx

# ComfyUI's one event route. Completion is pushed on it: the engine broadcasts
# every event to every subscriber, so an attempt subscribes here — its own
# client id in the query — before it posts a prompt, and filters what arrives
# by the prompt id the queue accepted.
EVENT_STREAM_PATH = "/ws"
EVENT_STREAM_OPEN_TIMEOUT_S = 10.0
MAX_EVENT_BYTES = 2**24
_TERMINAL_EVENT_TYPES = frozenset({"execution_success", "execution_error", "execution_interrupted"})
# ComfyUI's binary event frames (``protocol.py``): the leading four bytes are
# the event type, and everything after them is what that type carries.
_PREVIEW_IMAGE = 1
_PREVIEW_IMAGE_WITH_METADATA = 4
_PREVIEW_MIME_TYPES = {1: "image/jpeg", 2: "image/png"}


class PushUnavailable(RuntimeError):
    """Completion cannot be pushed for this attempt, so the caller polls history.

    An engine route with no socket — or a subscription that failed to open —
    leaves the engine's own history as the only source of the terminal entry.
    """


def _decode_event(raw: object) -> dict[str, Any]:
    """One Comfy event frame as an object; a malformed frame is a failure."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Comfy event frame is not UTF-8") from None
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_EVENT_BYTES:
        raise ValueError("Comfy event frame is not a bounded text frame")
    try:
        event = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError("Comfy event frame is not JSON") from None
    if not isinstance(event, dict):
        raise ValueError("Comfy event frame is not an object")
    return event


def _decode_preview_frame(raw: bytes) -> dict[str, Any]:
    """One ComfyUI binary frame as the preview event it carries.

    The engine sends a latent preview as a binary frame rather than JSON, so a
    reader that only parses text drops every preview. ``PREVIEW_IMAGE`` carries
    an image format then the encoded image; ``PREVIEW_IMAGE_WITH_METADATA``
    carries a JSON metadata blob (which names the prompt when the engine knows
    it) then the encoded image.
    """
    if len(raw) < 4:
        raise ValueError("Comfy binary event frame is truncated")
    event_type = int.from_bytes(raw[:4], "big")
    if event_type == _PREVIEW_IMAGE:
        if len(raw) < 8:
            raise ValueError("Comfy preview frame is truncated")
        image_type = int.from_bytes(raw[4:8], "big")
        return {
            "type": "preview",
            "data": {"image": raw[8:], "image_type": _PREVIEW_MIME_TYPES.get(image_type, "application/octet-stream")},
        }
    if event_type == _PREVIEW_IMAGE_WITH_METADATA:
        if len(raw) < 8:
            raise ValueError("Comfy preview frame is truncated")
        length = int.from_bytes(raw[4:8], "big")
        if len(raw) < 8 + length:
            raise ValueError("Comfy preview frame metadata is truncated")
        try:
            metadata = json.loads(raw[8:8 + length].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("Comfy preview frame metadata is not JSON") from None
        if not isinstance(metadata, dict):
            raise ValueError("Comfy preview frame metadata is not an object")
        return {"type": "preview", "data": {**metadata, "image": raw[8 + length:]}}
    raise ValueError(f"unsupported Comfy binary event type {event_type}")


def decode_frame(raw: object) -> dict[str, Any]:
    """One engine frame as an event: JSON text, or the preview a binary frame carries.

    Every frame the engine sends is one of these two, so a reader that decodes
    through here never mistakes a preview for a malformed frame — and never
    drops it either; whoever reads the stream decides what to do with it.
    """
    if isinstance(raw, (bytes, bytearray)):
        return _decode_preview_frame(bytes(raw))
    return _decode_event(raw)


def attach_observer(target: Any, on_event: Any) -> Any:
    """Name a run's observer on a runtime object that follows the engine.

    Every object on the run's path — the client that owns the subscription, the
    watchdog that reads the same frames — carries the observer as ``on_event``.
    Naming it after construction is what keeps the run's own callers (and the
    stand-ins tests put in their place) working unchanged.
    """
    if on_event is not None and target is not None and hasattr(target, "__dict__"):
        target.on_event = on_event
    return target


def _is_terminal_event(event: Mapping[str, Any], prompt_id: str) -> bool:
    """Whether this event says the attempt's prompt reached its end.

    ComfyUI announces the end as ``execution_success``, ``execution_error`` or
    ``execution_interrupted``; an ``executing`` event with no node is the
    legacy end-of-queue marker for the same prompt.
    """
    data = event.get("data")
    if not isinstance(data, Mapping) or data.get("prompt_id") != prompt_id:
        return False
    kind = event.get("type")
    if kind in _TERMINAL_EVENT_TYPES:
        return True
    return kind == "executing" and data.get("node") is None


async def _connect_event_socket(url: str) -> Any:
    """Open the engine's socket route with a bounded handshake."""
    import websockets  # type: ignore[import-not-found]

    return await websockets.connect(url, max_size=MAX_EVENT_BYTES, open_timeout=EVENT_STREAM_OPEN_TIMEOUT_S)


class ComfyEventStream:
    """One attempt's subscription to ComfyUI's event stream.

    ``subscribe`` runs before the attempt posts its prompt, and every read is
    bounded by the caller's deadline: an engine that stops answering is a
    transport failure, never a hang.
    """

    def __init__(self, server_url: str, *, client_id: str | None = None, connect: Any = None,
                 on_event: Any = None) -> None:
        self.server_url = server_url.rstrip("/")
        self.client_id = client_id or uuid.uuid4().hex
        self._connect = connect or _connect_event_socket
        # Every event read on this subscription is handed to the observer as it
        # arrives, so a caller sees each step and each preview while the prompt
        # runs instead of only its end.
        self.on_event = on_event
        self._socket: Any = None

    @property
    def url(self) -> str:
        parsed = urlsplit(self.server_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        return f"{scheme}://{parsed.netloc}{EVENT_STREAM_PATH}?clientId={self.client_id}"

    @property
    def subscribed(self) -> bool:
        return self._socket is not None

    async def subscribe(self) -> None:
        """Open the socket once; a later call is a no-op."""
        if self._socket is None:
            self._socket = await self._connect(self.url)

    async def wait_for_prompt(self, prompt_id: str, *, deadline: float, on_event: Any = None) -> None:
        """Return once the engine announces this prompt's terminal event.

        Every event read on the way — a progress step, a preview — is delivered
        to ``on_event`` as it arrives, so the caller follows the prompt instead
        of hearing only that it ended.
        """
        if self._socket is None:
            raise PushUnavailable("the event stream was not subscribed")
        observer = on_event if on_event is not None else self.on_event
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Comfy prompt {prompt_id!r} reached no outcome before the deadline")
            try:
                raw = await asyncio.wait_for(self._socket.recv(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise TimeoutError(
                    f"Comfy prompt {prompt_id!r} reached no outcome before the deadline"
                ) from exc
            event = decode_frame(raw)
            if observer is not None:
                observer(event)
            if _is_terminal_event(event, prompt_id):
                # The subscription lives exactly as long as the prompt it was
                # opened for: nothing waits on this socket again.
                await self.aclose()
                return

    async def aclose(self) -> None:
        socket, self._socket = self._socket, None
        if socket is None:
            return
        try:
            await socket.close()
        except Exception:  # noqa: BLE001 -- closing a socket is best effort
            pass


def _format_response_body(body: str, *, max_chars: int = 20000) -> str:
    body = body.strip()
    if len(body) <= max_chars:
        return body
    if max_chars < 2080:
        return body[:max_chars - 3] + "..."
    head_chars = 2000
    tail_chars = max_chars - head_chars - 80
    return (
        body[:head_chars]
        + f"\n... response body truncated; omitted {len(body) - head_chars - tail_chars} chars ...\n"
        + body[-tail_chars:]
    )


def _raise_for_status_with_body(response: httpx.Response, *, max_chars: int = 20000) -> None:
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        body = _format_response_body(response.text, max_chars=max_chars)
        if body:
            raise RuntimeError(f"{exc}; response body: {body}") from exc
        raise


class ComfyClient:
    def __init__(self, server_url: str, *, on_event: Any = None) -> None:
        self.server_url = server_url.rstrip("/")
        # Completion by push: the subscription opened before this client posts a
        # prompt, and read by whoever waits for that prompt's outcome.
        self.events: ComfyEventStream | None = None
        # The observer every event on this client's subscription is delivered
        # to, so a caller sees the prompt's steps and previews as they arrive.
        self.on_event = on_event

    async def ready(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                response = await client.get(f"{self.server_url}/system_stats")
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    async def _post_prompt(self, prompt: dict[str, Any]) -> dict[str, Any]:
        await self._subscribe_before_submit()
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(f"{self.server_url}/prompt", json={"prompt": prompt})
                _raise_for_status_with_body(response, max_chars=600)
                return response.json()
        except Exception:
            # No accepted prompt can be awaited on this subscription.
            await self.aclose()
            raise

    async def _subscribe_before_submit(self) -> None:
        """Open the event socket, or leave this attempt on the history poll."""
        stream = ComfyEventStream(self.server_url, on_event=self.on_event)
        try:
            await stream.subscribe()
        except Exception:  # noqa: BLE001 -- a route with no socket keeps the history poll
            self.events = None
            return
        self.events = stream

    async def await_prompt_completion(self, prompt_id: str, *, deadline: float, on_event: Any = None) -> None:
        """Return once this engine announces the prompt's terminal event.

        Each event read on the way is delivered to ``on_event`` — this call's
        observer, else the one this client was opened with — so the caller
        follows the prompt instead of hearing only that it ended.

        Raises :class:`PushUnavailable` when no subscription was opened before
        the prompt was submitted; the caller then polls the engine's history.
        """
        stream = self.events
        if stream is None:
            raise PushUnavailable("no event subscription was opened before this prompt was submitted")
        await stream.wait_for_prompt(prompt_id, deadline=deadline, on_event=on_event)

    async def aclose(self) -> None:
        stream, self.events = self.events, None
        if stream is not None:
            await stream.aclose()

    async def free(self, *, unload_models: bool = True, free_memory: bool = True) -> dict[str, Any]:
        """Queue an async Comfy free request; effects apply at a prompt boundary."""
        payload = {"unload_models": unload_models, "free_memory": free_memory}
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(f"{self.server_url}/api/free", json=payload)
            _raise_for_status_with_body(response)
            if not getattr(response, "content", b""):
                return {}
            return response.json()

    async def object_info(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(f"{self.server_url}/object_info")
            _raise_for_status_with_body(response)
            return response.json()

    async def history(self, prompt_id: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(f"{self.server_url}/history/{prompt_id}")
            _raise_for_status_with_body(response)
            return response.json()

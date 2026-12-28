"""A reusable Comfy transport and isolated, single-submit attempts.

A target keeps one HTTP pool and one event socket per live generation: the
transport is held for as long as the target is, while every queue attempt is
its own :class:`ComfyAttempt` that posts exactly one prompt and reads only
that prompt's events. Keeping the two apart is what lets a session reuse its
transport without ever reusing an attempt.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
import websockets

from .client import (
    EVENT_STREAM_OPEN_TIMEOUT_S,
    EVENT_STREAM_PATH,
    MAX_EVENT_BYTES,
    _raise_for_status_with_body,
    decode_frame,
)


class _HTTPGeneration:
    """A pool retired on socket loss after its in-flight requests finish."""

    def __init__(self, context: Any, client: Any) -> None:
        self.context = context
        self.client = client
        self.inflight = 0
        self.retired = False
        self.closing: asyncio.Task[Any] | None = None
        self.closed = asyncio.Event()

    def retire(self) -> None:
        self.retired = True
        self._close_when_idle()

    def _close_when_idle(self) -> None:
        if self.retired and not self.inflight and self.closing is None:
            self.closing = asyncio.create_task(self._close())

    async def _close(self) -> None:
        try:
            await self.context.__aexit__(None, None, None)
        finally:
            self.closed.set()

    @asynccontextmanager
    async def request(self):
        self.inflight += 1
        try:
            yield self.client
        finally:
            self.inflight -= 1
            self._close_when_idle()

    async def close(self) -> None:
        self.retire()
        await self.closed.wait()
        if self.closing is not None:
            await self.closing


class ComfyTransport:
    """Hold one HTTP pool and push route per live target generation.

    Socket loss retires that pair and wakes outstanding attempts to reconcile.
    An in-flight POST retains its retired pool until its response is known; it
    is never repeated. Reconciliation uses separate HTTP connections and does
    not establish that a restarted listener is the same server incarnation.

    A target whose route carries no socket keeps the engine's own history, the
    same fallback ``ComfyClient`` takes; a caller that injects its own
    ``websocket_connect`` owns the target decision instead, so its refusal ends
    the attempt before any prompt is posted.
    """

    def __init__(self, server_url: str, *, http_factory: Any = None,
                 websocket_connect: Any = None, on_event: Any = None) -> None:
        """Factories provide async HTTP contexts and websocket connections.

        HTTP contexts yield clients with async post/get; responses implement
        raise_for_status, json and (for errors) text. The websocket connector
        receives the clientId URL. Callers enforce their own target/redirect
        policy in both factories; defaults preserve standalone behavior.

        ``on_event`` receives every frame read on the held route — each step
        and each preview as it arrives — exactly as a client's own observer
        does; the transport names it after construction too.
        """
        self._http_factory = http_factory if http_factory is not None else lambda: httpx.AsyncClient(timeout=30)
        self._websocket_connect = websocket_connect
        self.on_event = on_event
        self.server_url = server_url.rstrip('/')
        self.client_id: str | None = None
        self.generation = 0
        self._http: _HTTPGeneration | None = None
        self._pools: list[_HTTPGeneration] = []
        self._socket: Any = None
        self._reader: asyncio.Task[Any] | None = None
        self._lock = asyncio.Lock()
        self._submit_lock = asyncio.Lock()
        self._waiters: dict[str, asyncio.Future[bool]] = {}
        self._event_queues: dict[str, asyncio.Queue[Any]] = {}
        self._early: set[str] = set()
        self._posting = 0
        self.progress: dict[str, Any] = {}
        self.unattributed_preview: dict[str, Any] | None = None

    def _open_socket(self, url: str) -> Any:
        """Open the push route: the caller's own connector, else this target's."""
        if self._websocket_connect is not None:
            return self._websocket_connect(url)
        return websockets.connect(
            url, max_size=MAX_EVENT_BYTES, open_timeout=EVENT_STREAM_OPEN_TIMEOUT_S
        )

    async def _connect(self) -> None:
        """Hold this target's pool and push route; a later call is a no-op."""
        async with self._lock:
            if self._socket is not None:
                return
            pool = self._http if self._http is not None and not self._http.retired else None
            if pool is None:
                context = self._http_factory()
                client = await context.__aenter__()
                pool = _HTTPGeneration(context, client)
                self.client_id = uuid.uuid4().hex
                self._http = pool
                self._pools = [old for old in self._pools if not old.closed.is_set()]
                self._pools.append(pool)
            client_id = self.client_id
            assert client_id is not None
            parts = urlsplit(self.server_url)
            url = urlunsplit((
                'wss' if parts.scheme == 'https' else 'ws', parts.netloc,
                parts.path.rstrip('/') + EVENT_STREAM_PATH,
                urlencode({'clientId': client_id}), '',
            ))
            socket = None
            try:
                socket = await self._open_socket(url)
                first = json.loads(await asyncio.wait_for(socket.recv(), timeout=EVENT_STREAM_OPEN_TIMEOUT_S))
                if not isinstance(first, dict) or first.get('type') != 'status':
                    raise RuntimeError('Comfy websocket did not send its initial status')
            except BaseException as exc:
                if socket is not None:
                    await socket.close()
                if self._websocket_connect is not None or isinstance(exc, asyncio.CancelledError):
                    # A caller's connector is that caller's target decision.
                    await pool.close()
                    self._http = None
                    raise
                # The target keeps no push route: this attempt reconciles from
                # the engine's own history, and the pool is reused by the next.
                return
            self._socket = socket
            self._reader = asyncio.create_task(self._read(socket, pool))

    async def _read(self, socket: Any, pool: _HTTPGeneration) -> None:
        try:
            async for raw in socket:
                try:
                    event = decode_frame(raw)
                except ValueError:
                    # A frame the engine never sends announces no attempt.
                    continue
                if self.on_event is not None:
                    self.on_event(event)
                if isinstance(raw, (bytes, bytearray)):
                    # Standard binary previews do not identify their prompt.
                    self.unattributed_preview = event
                    self.progress['_preview'] = event
                    continue
                data = event.get('data')
                if not isinstance(data, dict):
                    continue
                prompt_id = data.get('prompt_id')
                if prompt_id is None:
                    continue
                prompt_id = str(prompt_id)
                if (event.get('type') == 'executing' and
                        'node' in data and data['node'] is None):
                    waiter = self._waiters.get(prompt_id)
                    if waiter is not None and not waiter.done():
                        waiter.set_result(True)
                    elif self._posting and len(self._early) < 256:
                        self._early.add(prompt_id)
                elif prompt_id in self._event_queues:
                    self.progress[prompt_id] = event
                    queue = self._event_queues[prompt_id]
                    if queue.full():
                        queue.get_nowait()
                    queue.put_nowait(event)
        except Exception:
            pass
        finally:
            self.generation += 1
            self._socket = None
            self._http = None
            pool.retire()
            self._early.clear()
            for waiter in self._waiters.values():
                if not waiter.done():
                    waiter.set_result(False)

    def attempt(self) -> 'ComfyAttempt':
        return ComfyAttempt(self)

    async def close(self) -> None:
        if self._socket is not None:
            await self._socket.close()
        if self._reader is not None:
            await asyncio.gather(self._reader, return_exceptions=True)
            self._reader = None
        for pool in self._pools:
            await pool.close()
        self._pools.clear()
        self._http = None


class ComfyAttempt:
    """One prompt, one POST, and only that prompt's events."""

    def __init__(self, transport: ComfyTransport) -> None:
        self.transport = transport
        self.server_url = transport.server_url
        self._posted = False
        self._prompt_id: str | None = None
        self._waiter: asyncio.Future[bool] | None = None
        self._generation: int | None = None
        self._pool: _HTTPGeneration | None = None
        self._events: asyncio.Queue[Any] = asyncio.Queue(maxsize=1)
        self._released = False

    async def _post_prompt(self, prompt: dict[str, Any]) -> dict[str, Any]:
        if self._released:
            raise RuntimeError('attempt is released')
        if self._posted:
            raise RuntimeError('an attempt may submit only one prompt')
        self._posted = True
        t = self.transport
        async with t._submit_lock:
            await t._connect()
            generation, pool, client_id = t.generation, t._http, t.client_id
            assert pool is not None and client_id is not None
            self._generation, self._pool = generation, pool
            t._posting += 1
            try:
                async with pool.request() as client:
                    response = await client.post(
                        f'{self.server_url}/prompt',
                        json={'prompt': prompt, 'client_id': client_id},
                    )
                _raise_for_status_with_body(response, max_chars=600)
                result = response.json()
                raw_prompt_id = result.get('prompt_id')
                prompt_id = str(raw_prompt_id) if raw_prompt_id is not None else None
                if prompt_id and prompt_id.strip() and not self._released:
                    self._prompt_id = prompt_id
                    self._waiter = asyncio.get_running_loop().create_future()
                    if generation != t.generation or t._socket is None:
                        # Nothing will announce this prompt: the caller reads
                        # the engine's own history for its terminal entry.
                        self._waiter.set_result(False)
                    elif prompt_id in t._early:
                        t._early.discard(prompt_id)
                        self._waiter.set_result(True)
                    t._waiters[prompt_id] = self._waiter
                    t._event_queues[prompt_id] = self._events
                return result
            finally:
                t._posting -= 1
                if not t._posting:
                    t._early.clear()

    async def history_ready(self, prompt_id: str) -> bool:
        """Whether this attempt's prompt was announced on the held route.

        ``False`` means the attempt has no push route for its prompt — lost
        since it was submitted, or never held — so the caller reconciles from
        the engine's own history instead of waiting on the transport.
        """
        if prompt_id != self._prompt_id or self._waiter is None:
            raise RuntimeError('prompt does not belong to this attempt')
        return await self._waiter

    async def history(self, prompt_id: str) -> dict[str, Any]:
        if prompt_id != self._prompt_id:
            raise RuntimeError('prompt does not belong to this attempt')
        t = self.transport
        if self._generation == t.generation and self._pool is not None and not self._pool.retired:
            async with self._pool.request() as client:
                response = await client.get(f'{self.server_url}/history/{prompt_id}')
        else:
            # Old-generation, known-ID reconciliation is independent of the
            # new live pool. The caller bounds each request by the job deadline.
            async with t._http_factory() as client:
                response = await client.get(f'{self.server_url}/history/{prompt_id}')
        _raise_for_status_with_body(response)
        return response.json()

    async def next_event(self) -> dict[str, Any] | None:
        """Return the latest owned event, or None once this attempt is released.

        A single consumer receives a single-slot queue; events are coalesced
        and never block dispatch. Binary
        previews have no prompt identity and are only on the transport's
        ``unattributed_preview``; they are never delivered here.
        """
        if self._released:
            return None
        return await self._events.get()

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._waiter is not None and not self._waiter.done():
            self._waiter.set_result(False)
        if self._prompt_id is not None:
            self.transport._waiters.pop(self._prompt_id, None)
            self.transport._event_queues.pop(self._prompt_id, None)
            self.transport.progress.pop(self._prompt_id, None)
        if self._events.full():
            self._events.get_nowait()
        self._events.put_nowait(None)

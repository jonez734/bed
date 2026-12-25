"""Single shared WebSocket connection to a bed daemon.

A :class:`BedConnection` is the only thing in the bed client that
talks to ``websockets``. It is opened lazily on the first
:meth:`send` call. A single connection is held for the lifetime of
the Python process (or until :meth:`force_close` is invoked, e.g.
from a test).

Threading: ``send`` is async and uses an :class:`asyncio.Lock` so
multiple coroutines on the same loop serialise their writes.

Subscriptions: :meth:`subscribe` starts a background ``asyncio``
task that consumes server-pushed messages (no matching ``request_id``)
and dispatches them to a caller-supplied callback. The recv loop runs
in parallel with :meth:`send` and reuses the same underlying
WebSocket connection.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any, Callable, Dict, List, Optional

from bbsengine6 import io

from bed.client.exceptions import BedUnavailable

try:
    import websockets
    from websockets.exceptions import WebSocketException
except ImportError as _exc:
    raise ImportError(
        "bed.client requires the 'websockets' package. "
        "Install it via `pip install websockets`."
    ) from _exc

logger = logging.getLogger(__name__)

PushHandler = Callable[[Dict[str, Any]], None]


class _RequestId:
    """Monotonic request id counter, scoped per connection."""

    def __init__(self) -> None:
        self._n = 0
        self._lock = threading.Lock()

    def next(self) -> str:
        with self._lock:
            self._n += 1
            return f"r{self._n}"


class BedConnection:
    """Single shared WebSocket connection to a bed daemon."""

    def __init__(self, args: Any, probe_terminal: Optional[bool] = None) -> None:
        self._args = args
        # Report this process's terminal to bed on connect. ``None`` reads
        # ``args.probe_terminal``; only a real bool enables it, so a mock or a
        # namespace without the attribute never triggers a terminal query.
        if probe_terminal is None:
            probe_terminal = getattr(args, "probe_terminal", False)
        self._probe_terminal = probe_terminal is True
        # The terminal probe is cached on a session. Each connection has its own, so every
        # connected client's terminal is probed for itself, not reused from another connection.
        from bbsengine6.interaction import new_session

        self._session = new_session(name="bed-connection")
        self._ws: Optional[Any] = None
        self._lock: Optional[asyncio.Lock] = None
        self._request_ids = _RequestId()
        self._push_handlers: List[PushHandler] = []
        self._reconnect_hooks: List[Callable[[], Any]] = []
        self._recv_task: Optional[asyncio.Task] = None
        self._recv_stop: Optional[asyncio.Event] = None

    @property
    def host(self) -> str:
        return getattr(self._args, "bed_host", "localhost")

    @property
    def port(self) -> int:
        return int(getattr(self._args, "bed_port", 8765))

    @property
    def path(self) -> str:
        return getattr(self._args, "bed_path", "/")

    @property
    def call_timeout(self) -> float:
        return float(getattr(self._args, "bed_call_timeout", 5.0))

    def _ws_url(self) -> str:
        return f"ws://{self.host}:{self.port}{self.path}"

    async def _connect(self) -> Any:
        try:
            return await asyncio.wait_for(
                websockets.connect(self._ws_url()),
                timeout=self.call_timeout,
            )
        except (
            ConnectionRefusedError,
            OSError,
            asyncio.TimeoutError,
            WebSocketException,
        ) as exc:
            raise BedUnavailable(
                f"cannot connect to {self._ws_url()}: {exc}"
            ) from exc

    async def _report_terminal(self) -> None:
        """Send this process's terminal capabilities to bed, once per connection.

        Runs the blocking probe in a worker thread so the event loop keeps running. A
        failure is logged and dropped: the terminal report is advisory and must never break
        the connection.
        """
        if not self._probe_terminal or self._ws is None:
            return
        try:
            from bbsengine6.interaction import use_session
            from bbsengine6.io.terminal import report

            def _probe() -> dict:
                with use_session(self._session):
                    return report()

            terminal = await asyncio.to_thread(_probe)
            caps = {k: terminal[k] for k in ("term", "color", "source", "ansi") if k in terminal}
            reply = await self.send({"type": "terminal_caps", "caps": caps})
            if reply.get("stored") is not True:
                io.echo(
                    f"bed.client: terminal_caps not stored: {reply.get('error')}",
                    level="warning",
                )
        except Exception as exc:  # advisory: never break the connection
            io.echo(f"bed.client: terminal report skipped ({exc})", level="debug")

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _is_closed(self) -> bool:
        ws = self._ws
        if ws is None:
            return True
        closed = getattr(ws, "closed", None)
        if closed is not None:
            return bool(closed)
        state = getattr(ws, "state", None)
        if state is not None:
            # websockets' State is an enum. str() of it is "State.OPEN" in some releases and "1"
            # in others, so compare the enum member's name, not its string. Matching the string
            # misread a live socket as closed and redialed on every call.
            name = getattr(state, "name", None)
            if name is None:
                name = str(state).split(".")[-1]
            return name not in ("OPEN", "CONNECTING")
        return False

    async def send(self, message: Dict[str, Any]) -> Dict[str, Any]:
        """Send ``message`` (dict) to bed and await the reply.

        Awaits a reply whose ``type`` ends with ``_result`` and whose
        ``request_id`` matches the one we injected (if we injected
        one). For ``ping`` requests the reply is matched on ``type``
        ``pong``.

        Raises :class:`BedUnavailable` on any transport failure.
        """
        if "request_id" not in message:
            message = dict(message)
            message["request_id"] = self._request_ids.next()

        request_id = message["request_id"]

        async with self._get_lock():
            try:
                if self._ws is None or self._is_closed():
                    # Close the stale socket before dialing, so the replaced one is not left open.
                    stale, self._ws = self._ws, None
                    await self._close_socket(stale)
                    self._ws = await self._connect()
                ws = self._ws
                if ws is None:
                    raise BedUnavailable("bed connection is None after connect")
                await ws.send(json.dumps(message))
                raw = await self._recv_match(
                    ws,
                    match=lambda m: m.get("request_id") == request_id,
                    timeout=self.call_timeout,
                )
            except (
                ConnectionRefusedError,
                OSError,
                asyncio.TimeoutError,
                WebSocketException,
            ) as exc:
                # Close the socket on this loop before dropping it. Clearing the reference alone
                # leaves an open socket for garbage collection to report as a ResourceWarning.
                await self._close_socket(self._ws)
                self._ws = None
                self._stop_recv_loop()
                raise BedUnavailable(
                    f"bed send/receive failed: {exc}"
                ) from exc

        try:
            reply = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise BedUnavailable(f"bed reply was not JSON: {exc}") from exc

        if request_id and reply.get("request_id") != request_id:
            io.echo(
                f"bed.client: mismatched request_id "
                f"sent={request_id} got={reply.get('request_id')!r}",
                level="warning",
            )
        return reply

    async def _recv_match(
        self,
        ws: Any,
        match: Callable[[Dict[str, Any]], bool],
        timeout: float,
    ) -> str:
        """Receive messages until ``match`` returns True for a parsed message.

        Non-matching messages (e.g. server-pushed notifications) are
        delivered to any registered push handlers and then dropped.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if match(msg):
                return raw
            await self._dispatch_push(msg)

    async def _dispatch_push(self, msg: Dict[str, Any]) -> None:
        """Deliver a non-matching message to all registered push handlers."""
        handlers: List[PushHandler] = list(self._push_handlers)

        def _call() -> None:
            for h in handlers:
                try:
                    h(msg)
                except Exception as e:
                    logger.warning("bed.client push handler error: %s", e)

        await asyncio.get_running_loop().run_in_executor(None, _call)

    async def subscribe(self, handler: PushHandler) -> None:
        """Register a push handler for server-pushed messages.

        Starts a background recv loop if not already running. Multiple
        handlers may be registered; each receives every push. Use
        :meth:`unsubscribe` to remove a handler.
        """
        if not any(h is handler for h in self._push_handlers):
            self._push_handlers.append(handler)
        await self._ensure_recv_loop()

    async def unsubscribe(self, handler: PushHandler) -> None:
        """Remove a previously-registered push handler."""
        try:
            self._push_handlers.remove(handler)
        except ValueError:
            return
        if not self._push_handlers:
            self._stop_recv_loop()

    async def _ensure_recv_loop(self) -> None:
        """Make sure the background recv loop is running."""
        if self._recv_task is not None and not self._recv_task.done():
            return
        if self._ws is None or self._is_closed():
            # Close the stale socket before dialing, so the replaced one is not left open.
            stale, self._ws = self._ws, None
            await self._close_socket(stale)
            self._ws = await self._connect()
            # The recv loop is not running yet, so send() can read the reply itself.
            await self._report_terminal()
        self._recv_stop = asyncio.Event()
        self._recv_task = asyncio.create_task(
            self._recv_loop(), name="bed-client-recv"
        )

    def _stop_recv_loop(self) -> None:
        if self._recv_task is None:
            return
        if not self._recv_task.done():
            self._recv_task.cancel()
        self._recv_task = None

    async def _recv_loop(self) -> None:
        """Background loop that consumes server-pushed messages.

        When the socket closes, the loop redials (bounded backoff) and calls
        every reconnect hook registered with :meth:`add_reconnect_hook` so the
        owner can re-subscribe and recount. Pushes missed while disconnected
        are covered by that recount, not replayed here.
        """
        backoff = 0.5
        try:
            while not self._recv_stop.is_set():
                ws = self._ws
                if ws is None or self._is_closed():
                    try:
                        dialed = await self._connect()
                    except BedUnavailable:
                        await asyncio.sleep(min(backoff, 10.0))
                        backoff = min(backoff * 2, 10.0)
                        continue
                    if self._recv_stop.is_set():
                        # A close started while this redial was in flight: do not keep the socket.
                        await self._close_socket(dialed)
                        return
                    # Close whatever this replaces, so no dead socket is left for GC to report.
                    replaced, self._ws = self._ws, dialed
                    if replaced is not None and replaced is not dialed:
                        await self._close_socket(replaced)
                    backoff = 0.5
                    # Reporting uses send(), which needs the recv loop to stay free: run it as a
                    # separate task. The server cleared the old caps when the socket closed.
                    asyncio.create_task(self._report_terminal(), name="bed-client-terminal")
                    for hook in list(self._reconnect_hooks):
                        try:
                            await hook()
                        except Exception as e:
                            logger.warning("bed.client reconnect hook error: %s", e)
                    continue
                try:
                    raw = await asyncio.wait_for(self._ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                except Exception:
                    # Socket error or closed: close it, then drop it and redial on next pass.
                    dropped, self._ws = self._ws, None
                    await self._close_socket(dropped)
                    continue
                try:
                    msg = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                await self._dispatch_push(msg)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.warning("bed.client recv loop error: %s", e)

    def add_reconnect_hook(self, hook: Callable[[], Any]) -> None:
        """Register an async callable run after every successful redial."""
        if not any(h is hook for h in self._reconnect_hooks):
            self._reconnect_hooks.append(hook)

    def remove_reconnect_hook(self, hook: Callable[[], Any]) -> None:
        try:
            self._reconnect_hooks.remove(hook)
        except ValueError:
            pass

    async def aclose(self) -> None:
        """Stop the receive loop and close the websocket on the current event loop.

        The receive task is cancelled and awaited to completion before the socket is closed, so
        nothing it does (including a redial) runs after this returns. Safe to call more than once,
        and when no socket is open. The socket is cleared, so a later send dials again. Push
        handlers are kept, so a later subscribe reopens with them. Use it from the loop that opened
        the socket; :meth:`force_close` is for tests and runs the close on a new loop.
        """
        if self._recv_stop is not None:
            self._recv_stop.set()
        task = self._recv_task
        self._recv_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                io.echo(f"bed.client: receive task error on close: {e}", level="debug")
        ws = self._ws
        self._ws = None
        await self._close_socket(ws)

    async def _close_socket(self, ws: Any) -> None:
        """Close one websocket on the current loop. A None socket is a no-op; errors are logged."""
        if ws is None:
            return
        close = getattr(ws, "close", None)
        if close is None:
            return
        try:
            result = close()
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                await result
        except Exception as e:
            io.echo(f"bed.client: close error: {e}", level="debug")

    async def __aenter__(self) -> "BedConnection":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        await self.aclose()
        return False

    def force_close(self) -> None:
        """Close the current connection so the next send redials.

        Used by tests to simulate ``bed went down`` between calls. If
        the underlying websocket's ``close()`` is async, we schedule
        the close on a fresh event loop in a daemon thread.
        """
        self._stop_recv_loop()
        ws = self._ws
        self._ws = None
        if ws is None:
            return
        try:
            close = getattr(ws, "close", None)
            if close is None:
                return
            result = close()
            if asyncio.iscoroutine(result):

                def _runner(coro):
                    try:
                        loop = asyncio.new_event_loop()
                        try:
                            loop.run_until_complete(coro)
                        finally:
                            loop.close()
                    except Exception as e:
                        io.echo(
                            f"bed.client: force_close error: {e}",
                            level="debug",
                        )

                threading.Thread(target=_runner, args=(result,)).start()
        except Exception as e:
            io.echo(
                f"bed.client: force_close error: {e}",
                level="debug",
            )


def _expected_result_type(request_type: str) -> Optional[str]:
    """Map a request type to the conventional result type.

    ``ping`` → ``pong`` (special case). Otherwise: ``foo_bar`` → ``foo_bar_result``.
    """
    if not request_type:
        return None
    if request_type == "ping":
        return "pong"
    if request_type.endswith("_result"):
        return request_type
    return f"{request_type}_result"


def run_with_connection(connection: "BedConnection", factory: Any) -> Any:
    """Run one bed call on its own event loop, and close the connection on that same loop.

    ``factory`` is a zero-argument callable returning the coroutine to run (for example
    ``lambda: client.reconnect(token)``). The socket is closed when the call ends, whether it
    returns or raises, so one-shot commands do not leave a websocket open after the loop ends.
    """

    async def _run() -> Any:
        async with connection:
            return await factory()

    try:
        return asyncio.run(_run())
    finally:
        # A BedConnection owns asyncio locks/tasks as well as a websocket.
        # Even after aclose(), those primitives may remain bound to the loop
        # that just ended; never hand that object to a later asyncio.run().
        from bed.client.singleton import forget_bed_connection

        forget_bed_connection(connection)

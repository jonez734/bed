# bed/api/message.py
# MessageService: server-push notifications via PostgreSQL LISTEN/NOTIFY.
#
# Subscribes to the `engine_message_recipient` channel (populated by
# AFTER INSERT/UPDATE triggers on engine.__message_recipient) and fans
# out to connected WebSocket clients by recipient_moniker.
#
# Wire protocol:
#   Request:  {"type": "message_subscribe",    "moniker": "<user>"}
#             {"type": "message_unsubscribe",  "moniker": "<user>"}
#             {"type": "message_list_pending", "moniker": "<user>"}
#             {"type": "message_commit", "moniker": "<user>", "batch_id": "<id>", "operations": [...]}
#   Response: {"type": "message_subscribe_result",    "moniker": ..., "ok": true}
#             {"type": "message_unsubscribe_result",  "moniker": ..., "ok": true}
#             {"type": "message_list_pending_result", "moniker": ..., "messages": [...]}
#             {"type": "message_commit_result", "batch_id": ..., "results": [...]}
#   Push:     {"type": "message", "channel": "engine_message_recipient",
#              "message_id": N, "recipient_id": N, "status": ...,
#              "urgency": "...", "datestamp": "...",
#              "reply_required": bool, "reply_options": [{"key", "label", "aliases"}]}
#   Channel:  {"type": "channel_subscribe" | "channel_unsubscribe" | "channel_mute" | "channel_unmute",
#              "channel": "<name>"}  -> "<type>_result" with ok, channel, changed
#   Reply:    {"type": "message_reply", "message_id": N, "text": "..."}  -> "message_reply_result"
#   Commit:   authenticated atomic batch for status, send, reply, and sysop operations.
#   The push carries the notify's channel, so a muted channel is skipped by the live push only.
#
# Authentication / authorization:
#   Every handler delegates its per-op policy decision to
#   ``bbsengine6.message.access(args, op, session=live_state,
#   message=msg)``. The bbsengine6.message package owns the op
#   vocabulary (including "subscribe", "list_pending", and "commit") and the
#   per-op policy; this module is the bed-side consumer, parallel to
#   bed/api/bank.py for bank and bed/api/auth.py for auth.
#
#   Handlers perform FIVE gates in order, mirroring the bank/auth
#   standard:
#     1. Session resolve via :func:`_get_or_bind_session_for` -- looks
#        up the WS-bound :class:`SessionState`, or lazily binds one
#        from a valid wire token's claims when no session is bound yet
#        (the CLI's per-subcommand ``asyncio.run`` cycle closes its
#        event loop and forces a fresh WebSocket on the next call).
#        Returns ``not_authenticated`` only when both lookups miss.
#     2. Wire-token validation -- when ``message["token"]`` is present,
#        decode + HMAC verify + store check + expiry + instance match
#        (else ``token_invalid`` / ``token_revoked`` /
#        ``bed_instance_mismatch`` / ``token_expired``). The wire
#        token is preferred over the session-bound snapshot because it
#        is read from the token file on the client just before the WS
#        send and catches the case where the session-bound snapshot has
#        been revoked since WS open. Decoded claims are stashed on
#        ``message["claims"]`` so :func:`bbsengine6.message.access`
#        can prefer claim-derived ``moniker`` / ``is_sysop`` over the
#        in-memory session.
#     3. Session-token validation -- only when the wire token is
#        absent. Reads ``state.auth_service_token`` (set by the auth
#        flow at WS bind time, or by the lazy-bind fallback above).
#     4. Wire-shape validation -- moniker present (else
#        ``missing_moniker``). Stays in the handler because envelope
#        codes are a wire-protocol concern.
#     5. ``bbsengine6.message.access()`` authorization (else
#        ``forbidden``). The access rule is "self-moniker-or-sysop",
#        which closes the prior authorization gap where anyone could
#        subscribe to anyone's NOTIFY stream or read anyone's pending
#        queue.
#
#   When the service is constructed without ``secret`` /
#   ``token_store`` / ``instance_id`` the token gates become no-ops
#   (legacy callers and ``--token-persistence=none`` mode); the
#   per-op policy still runs and authorization falls back to the
#   session attributes directly.
#
#   :func:`bbsengine6.message.access` never reads the raw token or the
#   websocket id; it only sees the wire-shaped payload (and the
#   ``message["claims"]`` sub-dict the handler stashed there).

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

try:
    import psycopg
except ImportError:
    psycopg = None  # type: ignore[assignment]

from bbsengine6 import io
from bbsengine6.database import (
    DatabaseConfigurationError,
    DatabaseConnectionError,
    make_dsn,
    require_database_name,
)
from bbsengine6.message import access as _message_access
from bbsengine6.message import get_pending_messages  # noqa: F401 - compatibility patch seam
from bbsengine6.message import get_pending_page

from .auth import TokenError, _decode_token
from .errors import (
    unrouted_claim,
    check_claims_routable,
    CODE_DATABASE_ERROR,
    CODE_INSTANCE_MISMATCH,
    CODE_TOKEN_EXPIRED,
    CODE_TOKEN_REVOKED,
    error_envelope,
    forbidden,
    not_authenticated,
)
from .handler import BaseService
from .session import SessionState
from .token_store import TokenStore

logger = logging.getLogger(__name__)


NOTIFY_CHANNEL = "engine_message_recipient"


def _wire_timestamp(value: Any) -> Any:
    """Convert PostgreSQL datetime values to the ISO strings the wire uses."""
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else value


CODE_MISSING_MONIKER = "missing_moniker"
CODE_MISSING_RECIPIENTS = "missing_recipients"
CODE_MISSING_CONTENT = "missing_content"


# Map from WS ``type`` field to the domain verb understood by
# ``bbsengine6.message.access``. The message module owns the verb
# vocabulary; this dict is the only place bed-side code needs to
# maintain the translation.

def _channel_muted(channel: str, moniker: str) -> bool:
    """True when ``moniker`` has muted ``channel`` (bbsengine6 mute table). Only the live push asks this."""
    from bbsengine6.services import channel as bb_channel

    return bool(bb_channel.mutes.is_muted(channel, moniker, args=None))


def should_push(channel, moniker: str) -> bool:
    """Whether the live push should reach ``moniker`` for ``channel``. A muted channel is not pushed. If the mute
    lookup fails, the push goes ahead: a failed lookup must never hide a message."""
    if not channel:
        return True
    try:
        return not _channel_muted(channel, moniker)
    except Exception:
        return True

_TYPE_TO_OP: Dict[str, str] = {
    "message_subscribe": "subscribe",
    "message_unsubscribe": "unsubscribe",
    "message_list_pending": "list_pending",
    "message_send": "send",
    "message_reply": "reply",
    "message_commit": "commit",
    "channel_subscribe": "channel_subscribe",
    "channel_unsubscribe": "channel_unsubscribe",
    "channel_mute": "channel_mute",
    "channel_unmute": "channel_unmute",
}


def _validate_token_against_store(
    self_ref: "MessageService", token: str
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Decode ``token`` and check it against the token store + instance.

    Shared core for :func:`_validate_session_token` and
    :func:`_validate_wire_token`. Returns the same ``(claims, None)``
    / ``(None, error_envelope)`` tuple shape.

    A ``token`` of ``""`` / ``None`` returns ``(None, None)`` (no
    token was supplied). An unset ``secret`` / ``token_store`` /
    ``instance_id`` also returns ``(None, None)`` so legacy /
    unit-test callers that constructed the service without token
    wiring degrade gracefully to session-bound authorization.

    Expiry is checked BEFORE the store lookup so a token whose clock
    has run out surfaces as ``token_expired`` even when the
    in-memory store's lazy-GC has already purged the record (which
    would otherwise mask the expiry as ``token_revoked``).
    """
    token = (token or "").strip()
    if not token:
        return None, None

    secret = getattr(self_ref, "secret", None)
    token_store = getattr(self_ref, "token_store", None)
    instance_id = getattr(self_ref, "instance_id", None)
    if not secret or token_store is None or not instance_id:
        return None, None

    try:
        claims = _decode_token(token, secret)
    except TokenError as e:
        return None, error_envelope(e.code, str(e), recoverable=False)

    now_fn = getattr(self_ref, "_now", None)
    now = float(now_fn()) if callable(now_fn) else None
    expires_at_claim = float(claims.get("expires_at") or 0.0)
    if now is not None and expires_at_claim <= now:
        try:
            token_store.delete(token)
        except Exception:
            pass
        return None, error_envelope(
            CODE_TOKEN_EXPIRED,
            "Token has expired",
            recoverable=True,
        )

    store_record = token_store.get(token)
    if store_record is None:
        return None, error_envelope(
            CODE_TOKEN_REVOKED,
            "Token is no longer valid",
            recoverable=False,
        )
    if store_record.bed_instance_id != instance_id:
        token_store.delete(token)
        return None, error_envelope(
            CODE_INSTANCE_MISMATCH,
            "Token was issued by a different bed instance",
            recoverable=False,
        )

    return claims, None


def _validate_session_token(
    self_ref: "MessageService", state: SessionState
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Validate ``state.auth_service_token`` if it is set.

    Returns ``(claims, None)`` on success -- ``claims`` is the decoded
    token claims dict, ready to be stashed on ``message["claims"]`` so
    :func:`bbsengine6.message.access` can prefer claim-derived
    ``moniker`` / ``is_sysop`` over the in-memory session state.

    Returns ``(None, None)`` when the session has no token (e.g. it
    was created outside the auth flow); the caller falls back to the
    existing session-based authorization.

    Returns ``(None, error_envelope)`` on any token failure: the
    caller surfaces the envelope and stops processing. Envelope codes
    mirror the auth service so clients can reuse their reconnect
    logic: ``token_invalid`` for HMAC / shape failures,
    ``token_revoked`` for store misses, ``bed_instance_mismatch``
    for tokens minted by a different bed instance, ``token_expired``
    for stale tokens.
    """
    return _validate_token_against_store(
        self_ref, getattr(state, "auth_service_token", None)
    )


def _validate_wire_token(
    self_ref: "MessageService", message: Dict[str, Any]
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Validate ``message["token"]`` if it is present.

    Companion to :func:`_validate_session_token`. The CLI sends the
    bearer token it read from its ``--token-file`` on every wire
    call; the server validates it independently of (and in
    preference to) the WS-bound session token. This is the
    defense-in-depth path: a token revoked since the WS opened
    cannot drive a NOTIFY subscription even if the session-bound
    snapshot is stale.

    Returns ``(None, None)`` when ``message["token"]`` is empty or
    absent so legacy callers (and tests that don't care about the
    wire token) fall through to the session-bound path.
    """
    return _validate_token_against_store(
        self_ref, message.get("token") or ""
    )


def _get_session_for(
    self_ref: "MessageService", websocket: Any
) -> Tuple[Optional[SessionState], Optional[Dict[str, Any]]]:
    """Look up the SessionState bound to ``websocket``.

    Returns ``(state, None)`` on success or ``(None, error_envelope)``
    when no session is bound (the websocket has not completed
    ``auth``/``reconnect``/``auth_refresh``). The lazy-bind fallback
    from a wire token lives in :func:`_get_or_bind_session_for`,
    which is what :meth:`MessageService._check_access` calls.
    """
    if websocket is None:
        return None, not_authenticated()
    try:
        ws_id = str(websocket.id)
    except Exception:
        return None, not_authenticated()
    state = self_ref.sessions.get_by_websocket(ws_id)
    if state is None:
        return None, not_authenticated()
    return state, None


def _get_or_bind_session_for(
    self_ref: "MessageService",
    websocket: Any,
    message: Dict[str, Any],
) -> Tuple[Optional[SessionState], Optional[Dict[str, Any]]]:
    """Return the session for ``websocket``, lazily binding from a
    valid wire token when no session is bound yet.

    The CLI's ``message`` tool runs each per-op call under a fresh
    ``asyncio.run`` (one per subcommand) which closes its event
    loop and forces :class:`BedConnection` to open a new WebSocket
    on the next call. Each new WebSocket is a fresh ``websocket.id``
    in the server's eyes, so without this fallback the session
    registered by the prior ``auth reconnect`` is no longer
    reachable and every message op returns ``not_authenticated``.

    The fallback mirrors the ``auth reconnect`` handshake: when a
    valid wire token is present, its ``session_id`` / ``moniker`` /
    ``is_sysop`` / ``loginid`` claims are used to either re-bind an
    existing :class:`SessionState` (its WS mapping is updated) or
    synthesize a fresh one if the server's session registry has
    lost the entry (e.g. after a process restart). The wire token
    becomes the new ``state.auth_service_token`` so subsequent
    defense-in-depth checks see a consistent snapshot. The
    validated claims are stashed on ``message["claims"]`` so the
    downstream :func:`bbsengine6.message.access` call can prefer
    claim-derived ``moniker`` / ``is_sysop`` over the in-memory
    session attributes.

    Returns the same ``(state, err)`` tuple shape as
    :func:`_get_session_for`. ``err`` is set on:

    * No bound session AND no wire token: ``not_authenticated``
      (a caller that never sent ``auth`` / ``reconnect`` AND
      never sent a token -- the legacy unauthenticated case).
    * Bound session absent, wire token present but invalid:
      the envelope from :func:`_validate_wire_token`
      (``token_invalid`` / ``token_revoked`` /
      ``bed_instance_mismatch`` / ``token_expired``).
    """
    state, err = _get_session_for(self_ref, websocket)
    if state is not None:
        return state, None

    wire_token = (message.get("token") or "").strip()
    if not wire_token:
        return None, not_authenticated()

    claims, token_err = _validate_wire_token(self_ref, message)
    if token_err is not None:
        return None, token_err
    if claims is None:
        return None, not_authenticated()

    session_id = (claims.get("session_id") or "").strip()
    if not session_id:
        return None, not_authenticated()

    try:
        ws_id = str(websocket.id)
    except Exception:
        return None, not_authenticated()

    existing = self_ref.sessions.get_by_session(session_id)
    moniker = (claims.get("moniker") or "").strip()
    is_sysop = bool(claims.get("is_sysop", False))
    loginid = claims.get("loginid")

    if existing is not None:
        state = self_ref.sessions.bind(
            session_id,
            ws_id,
            existing.moniker or moniker,
            bool(existing.is_sysop) or is_sysop,
            loginid=existing.loginid or loginid,
        )
    else:
        state = self_ref.sessions.bind(
            session_id,
            ws_id,
            moniker,
            is_sysop,
            loginid=loginid,
        )

    state.auth_service_token = wire_token
    message["claims"] = claims
    return state, None


def _validate_shape(
    op: str, message: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Validate the wire-shape invariants ``bbsengine6.message.access``
    intentionally does not check.

    The moniker ops (subscribe, unsubscribe, list_pending) require a
    non-empty ``moniker``. ``send`` identifies the member by the token,
    so it needs non-empty ``recipients`` and ``content`` instead.
    Returns ``None`` on success or an error envelope on failure.
    """
    if op == "send":
        if not [r for r in (message.get("recipients") or []) if str(r).strip()]:
            return error_envelope(
                CODE_MISSING_RECIPIENTS, "at least one recipient is required"
            )
        if not (message.get("content") or "").strip():
            return error_envelope(CODE_MISSING_CONTENT, "content is required")
        return None
    moniker = (message.get("moniker") or "").strip()
    if not moniker:
        return error_envelope(
            CODE_MISSING_MONIKER, "moniker is required"
        )
    return None


class MessageService(BaseService):
    """Server-push message notifications.

    Subscribes to PostgreSQL NOTIFY on `engine_message_recipient` and
    pushes each notification to the connected WebSocket client whose
    moniker matches the recipient_moniker in the payload.

    The service maintains a per-moniker subscription map. Clients
    register via `message_subscribe` and can query their pending
    messages on reconnect via `message_list_pending`.

    Token-aware wiring: when the constructor receives ``secret``,
    ``token_store``, and ``instance_id`` (the same values the auth
    service uses), every ``_handle_*`` re-verifies the session's
    bearer token against the HMAC scheme and the token store. The
    decoded claims are stashed on ``message["claims"]`` so the
    downstream policy call prefers claim-derived ``moniker`` /
    ``is_sysop`` over the in-memory session attributes (defense in
    depth against stale or compromised sessions).
    """

    HANDLED_TYPES = tuple(_TYPE_TO_OP.keys())

    def __init__(
        self,
        args: Any,
        session_manager: Any,
        *,
        secret: Optional[bytes] = None,
        token_store: Optional[TokenStore] = None,
        instance_id: Optional[str] = None,
        clock: Optional[Any] = None,
    ) -> None:
        """Construct a MessageService.

        ``secret``, ``token_store``, and ``instance_id`` are the
        token-aware wiring that lets :meth:`_check_access` re-verify
        ``state.auth_service_token`` on every message op. They are
        all optional; if any is missing, the service falls back to
        session-based authorization without token re-verification
        (legacy / ``--token-persistence=none`` mode). ``clock`` is
        the injectable time source used by AuthService for
        deterministic expiry tests.
        """
        super().__init__(args, session_manager)
        self.server: Any = None
        # ``_subscribed`` keeps the most recent websocket per moniker (legacy
        # shape, relied on by callers and tests). ``_sessions`` holds every
        # websocket subscribed for a moniker, so a member with two clients
        # open gets each DM on all of them. Delivery uses ``_sessions``.
        self._subscribed: Dict[str, Any] = {}
        self._sessions: Dict[str, set] = {}
        self._subscribed_lock = asyncio.Lock()
        self._listener_task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self._async_conn: Any = None
        self._seq = 0
        self.secret = bytes(secret) if secret else None
        self.token_store = token_store
        self.instance_id = str(instance_id) if instance_id else None
        self._clock = clock

    def register_all(self, server: Any) -> None:
        self.server = server
        check_claims_routable("MessageService", self.HANDLED_TYPES, _TYPE_TO_OP)
        server.register_service(self, list(self.HANDLED_TYPES))

    def _now(self) -> float:
        """Return the current UNIX timestamp, honoring ``clock`` if set."""
        if self._clock is not None:
            return float(self._clock())
        import time as _time

        return _time.time()

    def _check_access(
        self, websocket: Any, op: str, message: Dict[str, Any]
    ) -> Tuple[Optional[SessionState], Optional[Dict[str, Any]]]:
        """Run the five access gates in order: session, wire-token, session-token, shape, authz.

        Returns ``(state, None)`` on success or ``(state_or_None,
        error_envelope)`` on failure. The caller uses the returned
        envelope as the wire response and stops processing. Mirrors
        ``bed.api.bank.BankService._check_access`` so a token minted
        by ``bed.api.auth.AuthService`` is consumable here without
        any re-implementation.

        Session resolution: :func:`_get_or_bind_session_for` looks
        up the WS-bound session first. When none is bound (the CLI
        just opened a fresh WebSocket after an ``asyncio.run`` cycle
        closed the previous loop) it falls back to validating the
        wire token and lazily binding the session from the token's
        claims -- mirroring the ``auth reconnect`` handshake. This
        keeps the per-call token path (``defense-in-depth``) and the
        WS-bound session in sync without requiring the CLI to drive
        a single persistent event loop.

        Two token gates, ordered by preference:

        1. ``_validate_wire_token`` reads ``message["token"]`` (the
           bearer token the CLI sent on this call). When non-empty,
           its claims are stashed on ``message["claims"]`` and the
           session-bound gate is skipped -- the wire token is more
           recently captured (read from the token file on the client
           just before the WS send) and catches the case where the
           session-bound snapshot is stale (e.g. revoked since
           ``auth reconnect``). This is the defense-in-depth path.
        2. ``_validate_session_token`` reads
           ``state.auth_service_token`` (set by the auth flow at WS
           bind time, or by the lazy-bind fallback above). Used
           only when the wire token is absent -- legacy callers
           and tests that don't supply a per-call token still get
           session-bound authorization.

        Both gates share
        :func:`_validate_token_against_store`. When the service was
        constructed without token-aware wiring (legacy / unit-test
        usage), both gates are no-ops and authorization falls back
        to the session attributes directly.
        """
        state, err = _get_or_bind_session_for(self, websocket, message)
        if err is not None:
            return None, err

        if "claims" not in message:
            claims, err = _validate_wire_token(self, message)
            if err is not None:
                return state, err
            if claims is not None:
                message["claims"] = claims
            else:
                claims, err = _validate_session_token(self, state)
                if err is not None:
                    return state, err
                if claims is not None:
                    message["claims"] = claims

        if op == "send":
            # The member is the validated token's moniker. A plain send names no sender, so the
            # gate fills it in here and access() authorises the member as themselves.
            claims = message.get("claims") or {}
            session_member = (claims.get("moniker") or getattr(state, "moniker", "") or "").strip()
            if not (message.get("sender") or "").strip():
                message["sender"] = session_member

        err = _validate_shape(op, message)
        if err is not None:
            return state, err

        if not _message_access(
            self.args, op, session=state, message=message
        ):
            return state, forbidden(
                "Operation not permitted for this account"
            )

        return state, None

    async def start_listener(self) -> None:
        """Start the LISTEN background task.

        Idempotent: a second call while already running is a no-op.
        """
        if self._listener_task is not None and not self._listener_task.done():
            return
        self._stop_event.clear()
        self._listener_task = asyncio.create_task(
            self._listen_loop(), name="bed-message-listener"
        )
        logger.info("MessageService: listener started")

    async def stop_listener(self) -> None:
        """Stop the LISTEN background task and release the async connection."""
        self._stop_event.set()
        if self._listener_task is not None:
            self._listener_task.cancel()
            try:
                await self._listener_task
            except (asyncio.CancelledError, Exception):
                pass
            self._listener_task = None
        await self._close_async_conn()
        logger.info("MessageService: listener stopped")

    async def _close_async_conn(self) -> None:
        """Close the async connection if one is open. Idempotent."""
        conn = self._async_conn
        if conn is None:
            return
        self._async_conn = None
        try:
            await conn.close()
        except Exception as e:
            logger.warning("MessageService: error closing async conn: %s", e)

    async def _listen_loop(self) -> None:
        """Long-lived LISTEN loop on the engine_message_recipient channel.

        Holds a dedicated psycopg AsyncConnection (bypassing the
        ConnectionPool) because LISTEN registrations are per-connection.
        """
        if psycopg is None:
            logger.error("MessageService: psycopg not installed; listener disabled")
            return

        try:
            dbname = require_database_name(
                self.args, setting="Bed message-service database"
            )
        except DatabaseConfigurationError as exc:
            logger.error("MessageService: %s", exc)
            return

        dsn = make_dsn(self.args, dbname=dbname)
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                self._async_conn = await psycopg.AsyncConnection.connect(
                    dsn, autocommit=True
                )
                async with self._async_conn.cursor() as cur:
                    await cur.execute(f"LISTEN {NOTIFY_CHANNEL}")
                logger.info(
                    "MessageService: LISTEN %s established", NOTIFY_CHANNEL
                )
                backoff = 1.0

                while not self._stop_event.is_set():
                    notifies = await self._async_conn.notifies(timeout=1.0)
                    for n in notifies:
                        await self._dispatch_notification(n.payload)
            except asyncio.CancelledError:
                raise
            except (psycopg.Error, OSError) as e:
                logger.warning(
                    "MessageService: listener error for database %r "
                    "(will retry in %.1fs): %s",
                    dbname,
                    backoff,
                    e,
                )
                await self._close_async_conn()
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=backoff
                    )
                    return
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 30.0)
            finally:
                await self._close_async_conn()

    async def _dispatch_notification(self, payload: str) -> None:
        """Parse a NOTIFY payload and push to the matching websocket."""
        try:
            data = json.loads(payload)
        except (TypeError, ValueError) as e:
            logger.warning("MessageService: bad payload %r: %s", payload, e)
            return
        if not isinstance(data, dict):
            logger.warning(
                "MessageService: payload not a JSON object: %r", payload
            )
            return

        recipient = data.get("recipient_moniker")
        if not recipient:
            return
        # Mute is push-only: a muted channel gets no live push, but the stored message stays pending and in history.
        if not should_push(channel=data.get("channel"), moniker=recipient):
            return
        async with self._subscribed_lock:
            targets = list(self._sessions.get(recipient, ()))
            if not targets and recipient in self._subscribed:
                targets = [self._subscribed[recipient]]
        if not targets or self.server is None:
            return

        self._seq += 1
        envelope = {
            "type": "message",
            "channel": NOTIFY_CHANNEL,
            "message_id": data.get("message_id"),
            "recipient_id": data.get("recipient_id"),
            "recipient_moniker": recipient,
            "status": data.get("status"),
            "urgency": data.get("urgency"),
            "datestamp": data.get("datestamp"),
            # A reply-required message carries its options, so a terminal can show the choices.
            "reply_required": bool(data.get("reply_required", False)),
            "reply_options": data.get("reply_options") or [],
            "request_id": f"server:msg:{self._seq}",
        }
        for ws in targets:
            try:
                await self.server.send_to(ws, envelope)
            except Exception as e:
                logger.warning(
                    "MessageService: send_to failed for %s: %s", recipient, e
                )
                await self._drop_session(recipient, ws)

    async def _drop_session(self, moniker: str, websocket: Any) -> None:
        """Remove one websocket from a moniker's subscriptions (dead socket)."""
        async with self._subscribed_lock:
            sessions = self._sessions.get(moniker)
            if sessions is not None:
                sessions.discard(websocket)
                if not sessions:
                    self._sessions.pop(moniker, None)
            if self._subscribed.get(moniker) is websocket:
                remaining = self._sessions.get(moniker)
                if remaining:
                    self._subscribed[moniker] = next(iter(remaining))
                else:
                    self._subscribed.pop(moniker, None)

    async def handle_message(
        self, server: Any, websocket: Any, path: str, message: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        msg_type = message.get("type")
        op = _TYPE_TO_OP.get(msg_type)
        if op is None:
            if msg_type in self.HANDLED_TYPES:
                return unrouted_claim("MessageService", msg_type)
            return None
        handler = _OP_TO_HANDLER[op]
        return await handler(self, websocket, message)

    async def _handle_subscribe(
        self, websocket: Any, message: Dict[str, Any]
    ) -> Dict[str, Any]:
        state, err = self._check_access(websocket, "subscribe", message)
        if err is not None:
            return {
                "type": "message_subscribe_result",
                "ok": False,
                "code": err.get("code"),
                "message": err.get("message"),
                "recoverable": err.get("recoverable", False),
            }
        moniker = (message.get("moniker") or "").strip()
        async with self._subscribed_lock:
            self._sessions.setdefault(moniker, set()).add(websocket)
            self._subscribed[moniker] = websocket
        logger.info(
            "MessageService: subscribed moniker=%s by=%s",
            moniker,
            getattr(state, "moniker", "<unknown>"),
        )
        return {
            "type": "message_subscribe_result",
            "ok": True,
            "moniker": moniker,
        }

    async def _handle_unsubscribe(
        self, websocket: Any, message: Dict[str, Any]
    ) -> Dict[str, Any]:
        state, err = self._check_access(websocket, "unsubscribe", message)
        if err is not None:
            return {
                "type": "message_unsubscribe_result",
                "ok": False,
                "code": err.get("code"),
                "message": err.get("message"),
                "recoverable": err.get("recoverable", False),
            }
        moniker = (message.get("moniker") or "").strip()
        # Unsubscribe only the calling socket. Other sessions of the same
        # member keep receiving DMs.
        await self._drop_session(moniker, websocket)
        return {
            "type": "message_unsubscribe_result",
            "ok": True,
            "moniker": moniker,
        }

    async def _handle_list_pending(
        self, websocket: Any, message: Dict[str, Any]
    ) -> Dict[str, Any]:
        state, err = self._check_access(websocket, "list_pending", message)
        if err is not None:
            return {
                "type": "message_list_pending_result",
                "ok": False,
                "messages": [],
                "code": err.get("code"),
                "message": err.get("message"),
                "recoverable": err.get("recoverable", False),
            }
        moniker = (message.get("moniker") or "").strip()

        try:
            dbname = require_database_name(
                self.args, setting="Bed inbox database"
            )
        except DatabaseConfigurationError as e:
            logger.error("MessageService: %s", e)
            return {
                "type": "message_list_pending_result",
                "ok": False,
                "code": "database_not_configured",
                "message": str(e),
                "messages": [],
                "recoverable": False,
            }

        # Pagination: ``limit`` is clamped by bbsengine6 (1..PENDING_PAGE_MAX).
        # ``before`` is the cursor from a previous page's ``next_cursor``,
        # a ``[datestamp, id]`` pair. A malformed cursor is a client error.
        try:
            limit = int(message.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        before = None
        raw_before = message.get("before")
        if raw_before is not None:
            if (
                not isinstance(raw_before, (list, tuple))
                or len(raw_before) != 2
                or not isinstance(raw_before[1], int)
            ):
                return {
                    "type": "message_list_pending_result",
                    "ok": False,
                    "code": "invalid_cursor",
                    "message": "before must be [datestamp, id]",
                    "messages": [],
                    "recoverable": True,
                }
            raw_stamp = raw_before[0]
            if isinstance(raw_stamp, datetime):
                before_stamp = raw_stamp
            elif isinstance(raw_stamp, str):
                try:
                    before_stamp = datetime.fromisoformat(
                        raw_stamp.replace("Z", "+00:00")
                    )
                except ValueError:
                    return {
                        "type": "message_list_pending_result",
                        "ok": False,
                        "code": "invalid_cursor",
                        "message": "before datestamp must be an ISO timestamp",
                        "messages": [],
                        "recoverable": True,
                    }
            else:
                return {
                    "type": "message_list_pending_result",
                    "ok": False,
                    "code": "invalid_cursor",
                    "message": "before datestamp must be an ISO timestamp",
                    "messages": [],
                    "recoverable": True,
                }
            before = (before_stamp, raw_before[1])

        # A previous Save may have committed the reply row but lost its
        # post-commit handler (for example, the Bed process restarted). Claim
        # and retry pending outbox work when the member opens/refreshes the
        # inbox; the SQL row claim prevents concurrent duplicate dispatch.
        try:
            from bed.store.token_store import token_hash

            token = message.get("token") or getattr(state, "auth_service_token", None) or ""
            if isinstance(token, str) and token.strip():
                self._dispatch_commit_outbox(token_hash(token))
        except Exception:
            logger.exception("MessageService: could not retry pending reply handlers")

        try:
            messages = get_pending_page(
                moniker,
                limit=limit,
                before=before,
                database=dbname,
                connection_args=self.args,
            )
        except DatabaseConfigurationError as e:
            logger.error("MessageService: pending inbox DB configuration: %s", e)
            return {
                "type": "message_list_pending_result",
                "ok": False,
                "code": "database_not_configured",
                "message": str(e),
                "messages": [],
                "recoverable": False,
            }
        except DatabaseConnectionError as e:
            logger.error("MessageService: pending inbox DB connection failed: %s", e)
            return {
                "type": "message_list_pending_result",
                "ok": False,
                "code": "database_unavailable",
                "message": str(e),
                "messages": [],
                "recoverable": True,
            }
        except Exception as e:
            io.echo_traceback("bed.api.message._handle_list_pending:")
            return {
                "type": "message_list_pending_result",
                "ok": False,
                "code": CODE_DATABASE_ERROR,
                "message": str(e),
                "messages": [],
            }

        wire_messages = []
        for item in messages:
            row = dict(item)
            for key in ("datestamp", "datedelivered", "dateread"):
                if key in row:
                    row[key] = _wire_timestamp(row[key])
            wire_messages.append(row)

        next_cursor = None
        if wire_messages and len(wire_messages) >= max(1, min(limit, 100)):
            last = wire_messages[-1]
            next_cursor = [last["datestamp"], last["id"]]
        return {
            "type": "message_list_pending_result",
            "ok": True,
            "moniker": moniker,
            "messages": wire_messages,
            "next_cursor": next_cursor,
        }


    def _message_conn(self) -> Any:
        """A database connection for the bed_message_send definer function (bed's own role)."""
        from bbsengine6 import database

        return database.connect(
            self.args, pool=getattr(self, "_pool", None), set_role=False
        )

    async def _handle_send(
        self, websocket: Any, message: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Send a message through engine.bed_message_send.

        The sender is the authenticated session's member, read by the SQL from the token
        hash. The wire ``sender`` is only used for the access gate; it must match the session.
        """
        state, err = self._check_access(websocket, "send", message)
        if err is not None:
            return {
                "type": "message_send_result",
                "ok": False,
                "code": err.get("code"),
                "message": err.get("message"),
                "recoverable": err.get("recoverable", False),
            }
        recipients = [str(r).strip() for r in (message.get("recipients") or []) if str(r).strip()]
        if not recipients:
            return {
                "type": "message_send_result",
                "ok": False,
                "code": "missing_recipients",
                "message": "at least one recipient is required",
                "recoverable": True,
            }
        content = (message.get("content") or "").strip()
        if not content:
            return {
                "type": "message_send_result",
                "ok": False,
                "code": "missing_content",
                "message": "content is required",
                "recoverable": True,
            }
        session_member = (getattr(state, "moniker", None) or "").strip()
        wire_sender = (message.get("sender") or "").strip()
        if wire_sender and wire_sender.lower() != session_member.lower():
            if not getattr(state, "is_sysop", False):
                return {
                    "type": "message_send_result",
                    "ok": False,
                    "code": "forbidden",
                    "message": "you may only send as yourself",
                    "recoverable": False,
                }
        channel = (message.get("channel") or "member:direct").strip()
        urgency = (message.get("urgency") or "ROUTINE").strip().upper()
        token = getattr(state, "auth_service_token", None) or ""
        try:
            from bed.store.token_store import token_hash

            with self._message_conn() as conn, conn.cursor() as cur:
                # A sysop may name another sender; anyone else passes NULL, so the SQL uses the
                # session member. The SQL checks the sysop flag again before it writes.
                chosen = wire_sender if wire_sender and wire_sender.lower() != session_member.lower() else None
                cur.execute(
                    "SELECT engine.bed_message_send(%s, %s, %s, %s, %s::citext[], %s::citext)",
                    (token_hash(token), channel, content, urgency, recipients, chosen),
                )
                row = cur.fetchone()
        except Exception as e:
            io.echo_traceback("bed.api.message._handle_send:")
            return {
                "type": "message_send_result",
                "ok": False,
                "code": CODE_DATABASE_ERROR,
                "message": str(e),
                "recoverable": False,
            }
        message_id = int(row[0]) if row and row[0] else 0
        if message_id == 0:
            return {
                "type": "message_send_result",
                "ok": False,
                "code": "not_sent",
                "message": "no recipient survived expansion or blocking, or the rate limit was reached",
                "recoverable": True,
            }
        return {
            "type": "message_send_result",
            "ok": True,
            "message_id": message_id,
            "channel": channel,
        }


    async def _handle_reply(
        self, websocket: Any, message: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Reply to a message as the authenticated member (bbsengine6.message.reply_to).

        The replier is the session member, never a name taken from the wire. ``message_id`` and ``text`` are the
        reply target and the reply body; the text is sent as typed so free-text replies reach the handler.
        """
        state, err = self._check_access(websocket, "reply", message)
        if err is not None:
            return {
                "type": "message_reply_result",
                "ok": False,
                "code": err.get("code"),
                "message": err.get("message"),
                "recoverable": err.get("recoverable", False),
            }
        try:
            message_id = int(message.get("message_id"))
        except (TypeError, ValueError):
            return {
                "type": "message_reply_result",
                "ok": False,
                "code": "missing_message_id",
                "message": "message_id is required",
                "recoverable": True,
            }
        text = message.get("text")
        if not isinstance(text, str):
            return {
                "type": "message_reply_result",
                "ok": False,
                "code": "missing_text",
                "message": "text is required",
                "recoverable": True,
            }
        replier = (getattr(state, "moniker", None) or "").strip()
        from bbsengine6 import message as bb_message

        try:
            with self._message_conn() as conn:
                result = bb_message.reply_to(conn, message_id, replier, text)
        except Exception as e:
            io.echo_traceback("bed.api.message._handle_reply:")
            return {
                "type": "message_reply_result",
                "ok": False,
                "code": CODE_DATABASE_ERROR,
                "message": str(e),
                "recoverable": False,
            }
        if not result.get("ok"):
            return {
                "type": "message_reply_result",
                "ok": False,
                "code": result.get("code"),
                "message": result.get("code"),
                "recoverable": result.get("code") in ("reply_too_long", "invalid_choice"),
            }
        return {
            "type": "message_reply_result",
            "ok": True,
            "message_id": result["message_id"],
            "choice": result.get("choice"),
            "body": result.get("body"),
        }


    async def _handle_commit(
        self, websocket: Any, message: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Apply a staged message batch atomically through the Bed-owned SQL API."""
        state, err = self._check_access(websocket, "commit", message)
        if err is not None:
            return {
                "type": "message_commit_result",
                "ok": False,
                "code": err.get("code"),
                "message": err.get("message"),
                "recoverable": err.get("recoverable", False),
            }
        batch_id = (message.get("batch_id") or "").strip()
        operations = message.get("operations")
        if not batch_id or not isinstance(operations, list) or not operations:
            return {
                "type": "message_commit_result",
                "ok": False,
                "code": "invalid_batch",
                "message": "batch_id and a non-empty operations list are required",
                "recoverable": True,
            }
        if len(operations) > 100:
            return {
                "type": "message_commit_result",
                "ok": False,
                "code": "batch_too_large",
                "message": "a message batch may contain at most 100 operations",
                "recoverable": True,
            }

        from bed.store.token_store import token_hash

        token = message.get("token") or getattr(state, "auth_service_token", None) or ""
        if not token:
            return {
                "type": "message_commit_result",
                "ok": False,
                "code": "not_authenticated",
                "message": "a live Bed token is required",
                "recoverable": False,
            }

        digest = token_hash(token)
        try:
            from bbsengine6.message.reply import reply_max_length

            with self._message_conn() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT engine.bed_message_commit(%s, %s, %s::jsonb, %s)",
                    (digest, batch_id, json.dumps(operations), reply_max_length()),
                )
                result = cur.fetchone()[0]
        except Exception as exc:
            io.echo_traceback("bed.api.message._handle_commit:")
            detail = str(exc)
            prefix = "message_commit:"
            code = detail.split(prefix, 1)[1].strip().split()[0] if prefix in detail else CODE_DATABASE_ERROR
            return {
                "type": "message_commit_result",
                "ok": False,
                "code": code or CODE_DATABASE_ERROR,
                "message": detail,
                "recoverable": code in {"invalid_choice", "reply_too_long", "forbidden"},
            }

        if not isinstance(result, dict) or result.get("ok") is not True:
            return {
                "type": "message_commit_result",
                "ok": False,
                "code": "invalid_commit_result",
                "message": "the message commit function returned an invalid result",
                "recoverable": False,
            }
        handler_errors = self._dispatch_commit_outbox(digest)
        return {
            "type": "message_commit_result",
            **result,
            "handler_errors": handler_errors,
        }

    def _dispatch_commit_outbox(
        self, token_digest: bytes, batch_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Run claimed reply handlers while holding the outbox row transaction."""
        errors: List[Dict[str, Any]] = []
        from bbsengine6.message.reply import get_reply_handler

        try:
            # Keep the transaction open until the handlers and finish writes
            # complete. bed_message_commit_outbox_get updates claim_token under
            # a row lock; concurrent requests skip claimed rows. Commit clears
            # the claim, while rollback/connection loss restores it as pending.
            with self._message_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT engine.bed_message_commit_outbox_get(%s, %s)",
                        (token_digest, batch_id),
                    )
                    rows = cur.fetchone()[0] or []

                for row in rows:
                    op_index = int(row["op_index"])
                    row_batch_id = row.get("batch_id") or batch_id
                    claim_token = row.get("claim_token") or ""
                    payload = row.get("payload") or {}
                    error = None
                    try:
                        handler = get_reply_handler(row.get("handler_name"))
                        if handler is None:
                            raise RuntimeError(
                                f"reply handler {row.get('handler_name')!r} is not registered"
                            )
                        handler(
                            self.args,
                            {
                                "id": payload.get("parent_message_id"),
                                "commit_batch_id": row_batch_id,
                                "commit_op_index": op_index,
                            },
                            payload.get("replier"),
                            payload.get("choice"),
                            payload.get("body", ""),
                            payload.get("reason", "no_match"),
                        )
                    except Exception as exc:
                        error = str(exc)
                        logger.exception("MessageService: post-commit reply handler failed")
                        errors.append(
                            {"op_index": op_index, "code": "reply_handler_failed", "message": error}
                        )
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT engine.bed_message_commit_outbox_finish(%s, %s, %s, %s, %s)",
                            (token_digest, row_batch_id, op_index, claim_token, error),
                        )
                        finished = cur.fetchone()[0]
                    if not finished:
                        errors.append(
                            {"op_index": op_index, "code": "outbox_claim_lost"}
                        )
        except Exception:
            logger.exception("MessageService: could not drain reply handler outbox")
            errors.append({"code": "outbox_unavailable"})
        return errors


    def _channel_request(self, websocket, message, kind, action):
        """Shared body for the four channel ops. The member is always the session member; a wire name is never used."""
        state, err = self._check_access(websocket, kind, message)
        if err is not None:
            return {"type": f"{kind}_result", "ok": False, "code": err.get("code"),
                    "message": err.get("message"), "recoverable": err.get("recoverable", False)}
        channel = (message.get("channel") or "").strip()
        if not channel:
            return {"type": f"{kind}_result", "ok": False, "code": "missing_channel",
                    "message": "channel is required", "recoverable": True}
        member = (getattr(state, "moniker", None) or "").strip()
        try:
            from bbsengine6.services import channel as bb_channel

            with self._message_conn() as conn:
                result = action(bb_channel, channel, member, conn)
        except Exception as e:
            io.echo_traceback(f"bed.api.message._handle_{kind}:")
            return {"type": f"{kind}_result", "ok": False, "code": CODE_DATABASE_ERROR,
                    "message": str(e), "recoverable": False}
        if not result.get("ok"):
            return {"type": f"{kind}_result", "ok": False, "code": result.get("code"),
                    "message": result.get("message"), "recoverable": False}
        return {"type": f"{kind}_result", "ok": True, "channel": channel, "changed": result.get("changed")}

    async def _handle_channel_subscribe(self, websocket, message):
        return self._channel_request(websocket, message, "channel_subscribe",
            lambda ch, name, member, conn: ch.subscriptions.subscribe(member, name, acting=member, conn=conn))

    async def _handle_channel_unsubscribe(self, websocket, message):
        return self._channel_request(websocket, message, "channel_unsubscribe",
            lambda ch, name, member, conn: ch.subscriptions.unsubscribe(member, name, acting=member, conn=conn))

    async def _handle_channel_mute(self, websocket, message):
        return self._channel_request(websocket, message, "channel_mute",
            lambda ch, name, member, conn: ch.mutes.mute(member, name, acting=member, conn=conn))

    async def _handle_channel_unmute(self, websocket, message):
        return self._channel_request(websocket, message, "channel_unmute",
            lambda ch, name, member, conn: ch.mutes.unmute(member, name, acting=member, conn=conn))


# Op -> handler dispatch. Keeps handle_message() a flat dict lookup and
# makes it obvious at import time that every op has exactly one
# handler. Mirrors bed/api/bank.py:831-841.
_OP_TO_HANDLER = {
    "subscribe": MessageService._handle_subscribe,
    "unsubscribe": MessageService._handle_unsubscribe,
    "list_pending": MessageService._handle_list_pending,
    "send": MessageService._handle_send,
    "reply": MessageService._handle_reply,
    "commit": MessageService._handle_commit,
    "channel_subscribe": MessageService._handle_channel_subscribe,
    "channel_unsubscribe": MessageService._handle_channel_unsubscribe,
    "channel_mute": MessageService._handle_channel_mute,
    "channel_unmute": MessageService._handle_channel_unmute,
}

"""Bed's staged inbox commit is one token-checked, idempotent SQL transaction."""

import asyncio
import argparse
import inspect
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import bed
from bed.api.message import MessageService, _TYPE_TO_OP
from bed.client.exceptions import BedUnavailable
from bed.client.messageservice import BedMessageServiceClient
from bed.tools import message as message_tool
from test_message_send_integration import _rig, _send


SQL_DIR = Path(bed.__file__).parent / "sql"
SQL = SQL_DIR / "bed_message_commit.sql"


def _text(path=SQL):
    return "\n".join(
        line for line in path.read_text().splitlines()
        if not line.lstrip().startswith("--")
    )


def test_batch_sql_is_installed_before_service_grants():
    import bed.startup as startup

    source = inspect.getsource(startup._ensure_bed_token_table)
    assert '"bed_message_commit.sql"' in source
    assert source.index('"bed_message_send.sql"') < source.index('"bed_message_commit.sql"')
    assert source.index('"bed_message_commit.sql"') < source.index('"bed_service_grants.sql"')


def test_batch_sql_uses_security_definer_and_bed_execute_only():
    text = _text()
    assert re.search(
        r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+engine\.bed_message_commit\s*\(.*?\)\s*"
        r"RETURNS\s+jsonb.*?SECURITY\s+DEFINER.*?SET\s+search_path\s*=\s*engine\s*,\s*public\s*,\s*pg_temp",
        text,
        re.I | re.S,
    )
    assert re.search(
        r"REVOKE\s+ALL\s+ON\s+FUNCTION\s+engine\.bed_message_commit\(.*?\)\s+FROM\s+PUBLIC",
        text,
        re.I | re.S,
    )
    assert re.search(
        r"GRANT\s+EXECUTE\s+ON\s+FUNCTION\s+engine\.bed_message_commit\(.*?\)\s+TO\s+bed",
        text,
        re.I | re.S,
    )
    assert re.search(
        r"GRANT\s+EXECUTE\s+ON\s+FUNCTION\s+engine\.bed_message_commit\(.*?\)\s+TO\s+bed_zoid6",
        text,
        re.I | re.S,
    )
    assert re.search(
        r"GRANT\s+EXECUTE\s+ON\s+FUNCTION\s+engine\.bed_message_commit_outbox_get\(.*?\)\s+TO\s+bed_zoid6",
        text,
        re.I | re.S,
    )
    assert re.search(
        r"GRANT\s+EXECUTE\s+ON\s+FUNCTION\s+engine\.bed_message_commit_outbox_finish\(.*?\)\s+TO\s+bed_zoid6",
        text,
        re.I | re.S,
    )
    assert "GRANT ALL ON engine.__message" not in text


def test_batch_is_bounded_idempotent_and_rolls_back_by_function_transaction():
    text = _text()
    assert "jsonb_array_length(p_operations) > 100" in text
    assert "PRIMARY KEY (actor, batch_id)" in text
    assert "ON CONFLICT (actor, batch_id) DO NOTHING" in text
    assert "operations jsonb" in text
    assert "v_cached_operations IS DISTINCT FROM p_operations" in text
    assert "idempotency_key_reused" in text
    assert "RETURN v_cached || jsonb_build_object('replayed', true)" in text
    assert "UPDATE engine.__bed_message_commit" in text
    # The function must not issue its own COMMIT; caller's SQL statement is the transaction.
    assert not re.search(r"\bCOMMIT\s*;", text, re.I)


def test_batch_supports_all_staged_mutation_types_and_sysop_checks():
    text = _text()
    for action in ("mark_read", "mark_delivered", "send", "reply", "expunge", "register_type"):
        assert f"'{action}'" in text
    assert "engine.bed_is_sysop(v_actor) IS TRUE" in text
    assert "engine.bed_message_send(" in text
    assert "reply_required" in text and "reply_options" in text
    assert "message_commit_outbox" in text


def test_reply_outbox_claims_are_exclusive_and_finish_requires_claim_token():
    text = _text()
    assert "FOR UPDATE SKIP LOCKED" in text
    assert "claim_token" in text
    assert re.search(
        r"bed_message_commit_outbox_finish\s*\(\s*p_token_hash\s+bytea\s*,\s*"
        r"p_batch_id\s+text\s*,\s*p_op_index\s+integer\s*,\s*p_claim_token\s+text",
        text,
        re.I,
    )
    assert "SET claim_token = NULL" in text


def test_commit_protocol_is_registered():
    assert _TYPE_TO_OP["message_commit"] == "commit"
    assert MessageService._handle_commit is not None


def test_message_parser_has_inbox_subcommand():
    parser = argparse.ArgumentParser(prog="message")
    message_tool.buildargs(parser)
    assert parser.parse_args(["inbox"]).subcommand == "inbox"


def test_message_inbox_authenticates_then_uses_shared_module(monkeypatch):
    parser = argparse.ArgumentParser(prog="message")
    message_tool.buildargs(parser)
    args = parser.parse_args(["inbox"])

    def authenticate(args):
        args._session_moniker = "jam"
        args._session_is_sysop = True
        return True

    monkeypatch.setattr(message_tool._routing, "select_backend", lambda _args: "bed")
    monkeypatch.setattr(message_tool, "_authenticate_ws", authenticate)
    monkeypatch.setattr(message_tool, "_resolve_moniker", lambda _args: "jam")
    with patch("bbsengine6.message.cli.run_inbox_cli", return_value=True) as run_inbox:
        assert message_tool.main_with_args(args) is True

    run_inbox.assert_called_once_with(args, authenticated=True, moniker="jam")


def test_message_inbox_rejects_direct_mode_without_auth(monkeypatch):
    parser = argparse.ArgumentParser(prog="message")
    message_tool.buildargs(parser)
    args = parser.parse_args(["--direct", "inbox"])
    monkeypatch.setattr(message_tool._routing, "select_backend", lambda _args: "direct")
    with patch.object(message_tool, "_authenticate_ws") as authenticate:
        assert message_tool.main_with_args(args) is False
    authenticate.assert_not_called()


def test_client_sends_commit_with_batch_and_bearer_token():
    conn = MagicMock(name="conn")
    conn.send = AsyncMock(return_value={"type": "message_commit_result", "ok": True})
    client = BedMessageServiceClient(conn, token="token-alice")
    operations = [{"op": "mark_read", "message_id": 9}]

    response = asyncio.run(client.commit(moniker="alice", batch_id="batch-1", operations=operations))

    assert response["ok"] is True
    request = conn.send.await_args.args[0]
    assert request["type"] == "message_commit"
    assert request["moniker"] == "alice"
    assert request["batch_id"] == "batch-1"
    assert request["operations"] == operations
    assert request["token"] == "token-alice"


def test_client_converts_bed_unavailable_to_soft_failure():
    conn = MagicMock(name="conn")
    conn.send = AsyncMock(side_effect=BedUnavailable("offline"))
    client = BedMessageServiceClient(conn, token="token-alice")

    response = asyncio.run(
        client.commit(
            moniker="alice",
            batch_id="batch-2",
            operations=[{"op": "mark_read", "message_id": 1}],
        )
    )

    assert response["ok"] is False
    assert response["code"] == "bed_unavailable"


def test_pending_read_function_includes_reply_metadata():
    text = _text(SQL_DIR / "bed_message_read_functions.sql")
    assert re.search(r"reply_required\s+boolean", text, re.I)
    assert re.search(r"reply_options\s+jsonb", text, re.I)
    assert re.search(r"m\.reply_required\s*,\s*m\.reply_options", text, re.I)


def test_listing_inbox_retries_pending_reply_outbox_after_cursor_validation():
    service = object.__new__(MessageService)
    state = SimpleNamespace(auth_service_token="token-alice")
    service._check_access = MagicMock(return_value=(state, None))
    service._dispatch_commit_outbox = MagicMock(return_value=[])
    message = {"moniker": "alice", "token": "token-alice"}

    async def run():
        with patch("bed.api.message.get_pending_page", return_value=[]):
            return await service._handle_list_pending(MagicMock(), message)

    response = asyncio.run(run())
    assert response["ok"] is True
    service._dispatch_commit_outbox.assert_called_once()
    digest = service._dispatch_commit_outbox.call_args.args[0]
    from bed.store.token_store import token_hash

    assert digest == token_hash("token-alice")


def test_authenticated_member_batch_reaches_one_commit_function():
    service, websocket, token, _unused_cursor = _rig("alice")
    commit_cursor = MagicMock()
    commit_cursor.fetchone.return_value = ({
        "ok": True,
        "batch_id": "batch-1",
        "replayed": False,
        "results": [{"op": "mark_read", "ok": True}],
    },)
    outbox_cursor = MagicMock()
    outbox_cursor.fetchone.return_value = ([],)

    def connection_for(cursor):
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.cursor.return_value.__enter__.return_value = cursor
        return conn

    service._message_conn = MagicMock(side_effect=[
        connection_for(commit_cursor),
        connection_for(outbox_cursor),
    ])
    operations = [{"op": "mark_read", "message_id": 7}]
    with patch("bbsengine6.message.reply.reply_max_length", return_value=1024):
        result = _send(
            service,
            websocket,
            {
                "type": "message_commit",
                "moniker": "alice",
                "token": token,
                "batch_id": "batch-1",
                "operations": operations,
            },
        )

    assert result["ok"] is True
    assert result["batch_id"] == "batch-1"
    assert result["handler_errors"] == []
    assert commit_cursor.execute.call_args.args[0].startswith("SELECT engine.bed_message_commit")


def test_non_sysop_batch_admin_operation_is_denied_before_database_write():
    service, websocket, token, _unused_cursor = _rig("alice")
    service._message_conn = MagicMock()
    result = _send(
        service,
        websocket,
        {
            "type": "message_commit",
            "moniker": "alice",
            "token": token,
            "batch_id": "batch-admin",
            "operations": [{"op": "register_type", "type_name": "x"}],
        },
    )

    assert result["ok"] is False
    assert result["code"] == "forbidden"
    service._message_conn.assert_not_called()


def test_pending_response_serializes_timestamps_and_accepts_iso_cursor():
    service = object.__new__(MessageService)
    state = SimpleNamespace(auth_service_token=None)
    service._check_access = MagicMock(return_value=(state, None))
    service._dispatch_commit_outbox = MagicMock(return_value=[])
    stamp = datetime(2026, 12, 22, 1, 2, 3, tzinfo=timezone.utc)
    row = {
        "id": 17,
        "channel": "member:direct",
        "sender_moniker": "bob",
        "content": "hello",
        "datestamp": stamp,
        "datedelivered": stamp,
        "dateread": None,
        "reply_required": False,
        "reply_options": [],
    }
    seen_before = []

    def fake_page(_moniker, *, limit, before):
        seen_before.append(before)
        return [row] if before is None else []

    with patch("bed.api.message.get_pending_page", side_effect=fake_page):
        first = asyncio.run(
            service._handle_list_pending(
                MagicMock(), {"moniker": "alice", "limit": 1}
            )
        )
        second = asyncio.run(
            service._handle_list_pending(
                MagicMock(),
                {"moniker": "alice", "limit": 1, "before": first["next_cursor"]},
            )
        )

    assert first["messages"][0]["datestamp"] == stamp.isoformat()
    assert first["messages"][0]["datedelivered"] == stamp.isoformat()
    assert first["next_cursor"] == [stamp.isoformat(), 17]
    assert seen_before[1] == (stamp, 17)
    assert second["messages"] == []
    json.dumps(first)


class TestTransportSerializationErrors(IsolatedAsyncioTestCase):
    async def test_unserializable_service_reply_echoes_request_id(self):
        import socket
        import websockets

        from bbsengine6.net.transport import WebSocketServer

        async def handler(_server, _websocket, _path, _message):
            return {"type": "probe_result", "when": datetime.now(timezone.utc)}

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = WebSocketServer(host="127.0.0.1", port=port, handler=handler)
        await server.start()
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}/") as ws:
                await ws.send(json.dumps({"type": "probe", "request_id": "r-date"}))
                reply = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            self.assertEqual(reply["code"], "handler_error")
            self.assertEqual(reply["request_id"], "r-date")
        finally:
            await server.stop()

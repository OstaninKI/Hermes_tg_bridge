"""End-to-end checks of the auth + extended-API middleware, driven over real HTTP."""

import importlib
import unittest
from unittest.mock import patch

try:
    from fastapi.testclient import TestClient
except ModuleNotFoundError:  # pragma: no cover
    TestClient = None


CONFIG = {
    "api_token": "secret-token",
    "reply_delay_sec": 0.0,
    "reply_delay_max_sec": None,
    "allow_chat_ids": [],
    "deny_chat_ids": [],
    "write_allow_chat_ids": [],
    "write_deny_chat_ids": [],
    "policy_default_profile": None,
    "dm_inbox_backfill": "unread",
}


def _client(extended_disabled: bool) -> "TestClient":
    """Build an app whose module-level extended-API flag reflects the env var."""
    import hermes_tg_bridge.server as server

    with patch.dict(
        "os.environ",
        {"TELEGRAM_DISABLE_EXTENDED_API": "1" if extended_disabled else "0"},
        clear=False,
    ):
        server = importlib.reload(server)
    # Bypass lifespan: these tests exercise middleware, not the Telegram client.
    server._config = dict(CONFIG)
    return TestClient(server.app), server


@unittest.skipIf(TestClient is None, "fastapi is not installed in this test environment")
class TestAuthMiddleware(unittest.TestCase):
    def tearDown(self) -> None:
        import hermes_tg_bridge.server as server

        with patch.dict("os.environ", {"TELEGRAM_DISABLE_EXTENDED_API": "0"}, clear=False):
            importlib.reload(server)

    def test_missing_token_is_rejected(self) -> None:
        client, _ = _client(extended_disabled=False)
        response = client.post("/send_message", json={"peer": "1", "text": "hi"})
        self.assertEqual(response.status_code, 401)

    def test_wrong_token_is_rejected(self) -> None:
        client, _ = _client(extended_disabled=False)
        response = client.post(
            "/send_message",
            json={"peer": "1", "text": "hi"},
            headers={"Authorization": "Bearer nope"},
        )
        self.assertEqual(response.status_code, 401)

    def test_health_needs_no_token(self) -> None:
        client, _ = _client(extended_disabled=False)
        # No bridge is connected, so health reports 503 — but never 401.
        self.assertNotEqual(client.get("/health").status_code, 401)

    def test_unauthenticated_caller_cannot_probe_the_extended_api_flag(self) -> None:
        """Both disabled-extended and enabled-extended must answer 401 without a token."""
        for disabled in (True, False):
            client, _ = _client(extended_disabled=disabled)
            response = client.post("/create_group", json={"title": "x", "users": []})
            self.assertEqual(response.status_code, 401, f"extended_disabled={disabled}")


@unittest.skipIf(TestClient is None, "fastapi is not installed in this test environment")
class TestExtendedApiGate(unittest.TestCase):
    def tearDown(self) -> None:
        import hermes_tg_bridge.server as server

        with patch.dict("os.environ", {"TELEGRAM_DISABLE_EXTENDED_API": "0"}, clear=False):
            importlib.reload(server)

    def test_voice_rejects_bad_uploads_and_denied_peers(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        client, server = _client(extended_disabled=True)
        url = "/dm/voice?peer=77"
        auth = {"Authorization": f"Bearer {CONFIG['api_token']}", "Content-Type": "audio/ogg"}
        audio = b"OggS" + bytes(22) + b"\x01\x13OpusHead" + bytes(11)
        self.assertEqual(client.post(url, content=audio).status_code, 401)
        self.assertEqual(client.post(url, headers=auth, content=b"/tmp/file").status_code, 415)
        with patch.object(server, "MAX_VOICE_BYTES", 8):
            self.assertEqual(client.post(url, headers=auth, content=audio).status_code, 413)
        server._config["write_allow_chat_ids"] = ["42"]
        server._policy_store = server.PolicyStore(None)
        telegram = AsyncMock()
        server._bridge = server.BridgeClient(telegram, reply_delay_sec=0)
        server._bridge._resolve_entity = AsyncMock(return_value=SimpleNamespace(id=77))
        self.assertEqual(client.post(url, headers=auth, content=audio).status_code, 403)
        telegram.send_file.assert_not_awaited()

    def test_concurrent_inline_voice_duplicate(self):
        import asyncio
        from unittest.mock import AsyncMock

        import httpx

        _, server = _client(extended_disabled=True)
        server._policy_store = server.PolicyStore(None)
        server._bridge = AsyncMock()
        headers = {"Authorization": "Bearer secret-token", "Content-Type": "audio/ogg",
                   "Idempotency-Key": "concurrent-voice"}
        audio = b"OggS" + bytes(22) + b"\x01\x13OpusHead" + bytes(11)

        async def exercise():
            started, release = asyncio.Event(), asyncio.Event()

            async def send(*args, **kwargs):
                if not started.is_set():
                    started.set()
                    await release.wait()
                return {"message_id": 12}

            server._bridge.send_voice.side_effect = send
            transport = httpx.ASGITransport(app=server.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as client:
                url = "/dm/voice?peer=42"
                first = asyncio.create_task(client.post(url, content=audio))
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    duplicate = await asyncio.wait_for(client.post(url, content=audio), 2)
                finally:
                    release.set()
                    original = await first
                self.assertEqual(duplicate.status_code, 429)
                self.assertGreater(int(duplicate.headers["Retry-After"]), 0)
                self.assertEqual(original.status_code, 200)
                self.assertEqual((await client.post(url, content=audio)).json(), original.json())
                server._bridge.send_voice.assert_awaited_once()

        asyncio.run(exercise())

    def test_inline_voice_with_extended_api_disabled(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        client, server = _client(extended_disabled=True)
        auth = {"Authorization": f"Bearer {CONFIG['api_token']}", "Content-Type": "audio/ogg",
                "Idempotency-Key": "voice-test", "X-Voice-Caption": "hello%20world"}
        audio = b"OggS" + bytes(22) + b"\x01\x13OpusHead" + bytes(11)
        server._config["write_allow_chat_ids"] = ["42"]
        server._policy_store = server.PolicyStore(None)
        telegram = AsyncMock()
        telegram.send_file.return_value = SimpleNamespace(id=12)
        server._bridge = server.BridgeClient(telegram, reply_delay_sec=0)
        server._bridge._resolve_entity = AsyncMock(return_value=SimpleNamespace(id=42))
        url = "/dm/voice?peer=42&reply_to=8"
        for _ in range(2):
            response = client.post(url, headers=auth, content=audio)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["message_id"], 12)
        telegram.send_file.assert_awaited_once()
        args, kwargs = telegram.send_file.call_args
        self.assertEqual(args[1].getvalue(), audio)
        self.assertTrue(kwargs["voice_note"])
        self.assertEqual(kwargs["caption"], "hello world")
        self.assertEqual(kwargs["reply_to"], 8)
        self.assertEqual(client.post("/send_voice", headers=auth, json={}).status_code, 404)

    def test_privileged_endpoints_are_gone_when_disabled(self) -> None:
        client, _ = _client(extended_disabled=True)
        auth = {"Authorization": "Bearer secret-token"}
        for path, payload in (
            ("/create_group", {"title": "x", "users": []}),
            ("/create_channel", {"title": "x"}),
            ("/promote_admin", {"peer": "1", "user_peer": "2"}),
            ("/ban_user", {"peer": "1", "user_peer": "2"}),
            ("/join_chat_by_link", {"link": "t.me/x"}),
        ):
            response = client.post(path, json=payload, headers=auth)
            self.assertEqual(response.status_code, 404, path)
            self.assertEqual(response.json()["detail"], "Extended API disabled")

    def test_gateway_endpoints_survive_when_disabled(self) -> None:
        client, _ = _client(extended_disabled=True)
        auth = {"Authorization": "Bearer secret-token"}
        # No Telegram client is wired up, so these reach the handler and fail with
        # 503 "bridge not ready" — the point is that they are not gated to 404.
        for path in ("/dm/inbox/poll", "/me"):
            self.assertNotEqual(client.get(path, headers=auth).status_code, 404, path)
        response = client.post("/send_message", json={"peer": "1", "text": "hi"}, headers=auth)
        self.assertNotEqual(response.status_code, 404)

    def test_transcribe_voice_works_when_disabled_and_keeps_auth_and_read_scope(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from hermes_tg_bridge.client import BridgeClient
        from hermes_tg_bridge.config import PolicyStore

        client, server = _client(extended_disabled=True)
        telegram = AsyncMock(return_value=SimpleNamespace(pending=False, text="hello"))
        telegram.is_connected = MagicMock(return_value=True)
        telegram.get_entity = AsyncMock(side_effect=lambda peer: SimpleNamespace(id=int(peer)))
        bridge = BridgeClient(telegram, reply_delay_sec=0, rpc_timeout_sec=5, flood_wait_max_sleep_sec=0)
        bridge._is_premium = True
        server._bridge = bridge
        server._policy_store = PolicyStore(None)
        headers = {"Authorization": "Bearer secret-token", "X-Hermes-Allow-From": "111"}

        allowed = client.post("/transcribe_voice", json={"peer": "111", "message_id": 5}, headers=headers)
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(allowed.json(), {"ok": True, "text": "hello"})

        no_auth = client.post("/transcribe_voice", json={"peer": "111", "message_id": 5})
        self.assertEqual(no_auth.status_code, 401)

        foreign = client.post("/transcribe_voice", json={"peer": "222", "message_id": 5}, headers=headers)
        self.assertEqual(foreign.status_code, 403, foreign.text)
        self.assertEqual(telegram.await_count, 1)  # only the allowed peer reached Telegram

    def test_privileged_endpoints_reachable_when_extended_api_is_on(self) -> None:
        client, _ = _client(extended_disabled=False)
        auth = {"Authorization": "Bearer secret-token"}
        response = client.post("/create_group", json={"title": "x", "users": []}, headers=auth)
        self.assertNotEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(TestClient is None, "fastapi is not installed in this test environment")
class TestProfileTokenBinding(unittest.TestCase):
    def tearDown(self) -> None:
        import hermes_tg_bridge.server as server

        with patch.dict("os.environ", {"TELEGRAM_DISABLE_EXTENDED_API": "0"}, clear=False):
            importlib.reload(server)

    def _setup(self):
        import json
        import tempfile
        from pathlib import Path

        from hermes_tg_bridge.config import PolicyStore, token_sha256

        client, server = _client(extended_disabled=False)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "policy.json"
        path.write_text(json.dumps({"profiles": {"shared": {"tokenSha256": token_sha256("profile-tok")}, "other": {}}}))
        server._policy_store = PolicyStore(str(path))
        return client, server

    def test_profile_token_is_pinned_to_its_profile(self) -> None:
        from types import SimpleNamespace

        client, server = self._setup()
        seen = {}

        async def fake_policy(request):
            seen["pinned"] = request.state.pinned_profile
            return {}

        # /sources would need Telegram; capture pinning through request.state instead.
        server.resolve_request_policy = fake_policy
        h = {"Authorization": "Bearer profile-tok"}
        client.get("/sources", headers=h)
        self.assertEqual(seen.get("pinned"), "shared")
        self.assertEqual(client.get("/me", headers={**h, "X-Hermes-Policy-Profile": "other"}).status_code, 403)
        self.assertEqual(client.get("/me", headers={"Authorization": "Bearer wrong"}).status_code, 401)
        operator = {"Authorization": "Bearer secret-token", "X-Hermes-Policy-Profile": "other"}
        self.assertNotEqual(client.get("/me", headers=operator).status_code, 403)

    def test_profile_token_cannot_reach_auth_endpoints(self) -> None:
        client, _ = self._setup()
        h = {"Authorization": "Bearer profile-tok"}
        for path in ("/auth/qr", "/auth/qr/status"):
            self.assertEqual(client.get(path, headers=h).status_code, 403)
        for path in ("/auth/qr/start", "/auth/qr/2fa"):
            self.assertEqual(client.post(path, headers=h, json={}).status_code, 403)


@unittest.skipIf(TestClient is None, "fastapi is not installed in this test environment")
class TestPolicyUnavailable(unittest.TestCase):
    def tearDown(self) -> None:
        import hermes_tg_bridge.server as server

        with patch.dict("os.environ", {"TELEGRAM_DISABLE_EXTENDED_API": "0"}, clear=False):
            importlib.reload(server)

    def test_unreadable_policy_is_503_but_operator_can_still_reach_auth(self) -> None:
        import tempfile

        from hermes_tg_bridge.config import PolicyStore

        client, server = _client(extended_disabled=False)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server._policy_store = PolicyStore(tmp.name)  # a directory: exists() but read fails
        h = {"Authorization": "Bearer secret-token"}
        self.assertEqual(client.get("/me", headers=h).status_code, 503)
        self.assertNotEqual(client.get("/auth/qr/status", headers=h).status_code, 503)
        self.assertEqual(client.get("/me", headers={"Authorization": "Bearer other"}).status_code, 503)

    def test_no_token_mode_requires_a_token_once_profiles_declare_one(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        from hermes_tg_bridge.config import PolicyStore, token_sha256

        client, server = _client(extended_disabled=False)
        server._config["api_token"] = None
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "policy.json"
        path.write_text(json.dumps({"profiles": {"p": {"tokenSha256": token_sha256("t")}}}))
        server._policy_store = PolicyStore(str(path))
        # Omitting the token must not bypass profile pinning.
        self.assertEqual(client.get("/me").status_code, 401)
        server._policy_store = PolicyStore(None)
        self.assertNotEqual(client.get("/me").status_code, 401)

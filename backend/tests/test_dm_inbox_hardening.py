"""Regression tests for the DM inbox hardening: cursor seeding, buffer overflow,
media retention, and the extended-API gate."""

import asyncio
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from hermes_tg_bridge.state import DmCursorStore

try:
    from hermes_tg_bridge.server import (
        CORE_API_PATHS,
        AllowedDmSender,
        DmInboxBroker,
        SendRateLimiter,
        _merge_dm_events,
        _prune_dm_media,
        _seed_dm_cursors,
        _text_send_cost,
    )
except ModuleNotFoundError as exc:  # pragma: no cover - mirrors test_server.py
    if exc.name != "fastapi":
        raise
    CORE_API_PATHS = None
    AllowedDmSender = None
    DmInboxBroker = None
    SendRateLimiter = None
    _merge_dm_events = None
    _prune_dm_media = None
    _seed_dm_cursors = None
    _text_send_cost = None


def _sender(peer: str) -> "AllowedDmSender":
    return AllowedDmSender(peer_ref=peer, cursor_key=peer, match_keys=frozenset({peer}))


class TestCursorStoreBaseline(unittest.TestCase):
    def test_has_cursor_distinguishes_absent_from_zero(self) -> None:
        store = DmCursorStore(None)

        self.assertFalse(store.has_cursor("dm_inbox", "123"))
        store.ensure_cursor("dm_inbox", "123", 0)
        self.assertTrue(store.has_cursor("dm_inbox", "123"))
        self.assertEqual(store.get_cursor("dm_inbox", "123"), 0)

    def test_ensure_cursor_does_not_overwrite_existing_progress(self) -> None:
        store = DmCursorStore(None)
        store.ack("dm_inbox", "123", 50)

        self.assertEqual(store.ensure_cursor("dm_inbox", "123", 10), 50)
        self.assertEqual(store.get_cursor("dm_inbox", "123"), 50)

    def test_save_is_atomic_and_leaves_no_temp_files(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "cursors.json"
            store = DmCursorStore(path)
            store.ack("dm_inbox", "123", 7)

            self.assertEqual(store.get_cursor("dm_inbox", "123"), 7)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["cursors.json"])


@unittest.skipIf(_seed_dm_cursors is None, "fastapi is not installed in this test environment")
class TestCursorSeeding(unittest.IsolatedAsyncioTestCase):
    async def _seed(self, mode: str, read_state: dict) -> DmCursorStore:
        store = DmCursorStore(None)
        bridge = AsyncMock()
        bridge.get_dm_read_state = AsyncMock(return_value=read_state)
        with patch("hermes_tg_bridge.server.get_config", return_value={"dm_inbox_backfill": mode}):
            await _seed_dm_cursors(
                bridge=bridge,
                policy={},
                allowed_senders=[_sender("123")],
                consumer_id="dm_inbox",
                cursor_store=store,
            )
        return store

    async def test_unread_mode_starts_at_the_telegram_read_pointer(self) -> None:
        store = await self._seed(
            "unread", {"read_inbox_max_id": 100, "top_message_id": 120, "unread_count": 2}
        )
        # Messages 101..120 are unread and will still be delivered.
        self.assertEqual(store.get_cursor("dm_inbox", "123"), 100)

    async def test_none_mode_skips_everything_that_already_exists(self) -> None:
        store = await self._seed(
            "none", {"read_inbox_max_id": 100, "top_message_id": 120, "unread_count": 2}
        )
        self.assertEqual(store.get_cursor("dm_inbox", "123"), 120)

    async def test_all_mode_leaves_the_cursor_unseeded(self) -> None:
        store = await self._seed(
            "all", {"read_inbox_max_id": 100, "top_message_id": 120, "unread_count": 2}
        )
        self.assertFalse(store.has_cursor("dm_inbox", "123"))

    async def test_seeding_runs_once_per_sender(self) -> None:
        store = DmCursorStore(None)
        bridge = AsyncMock()
        bridge.get_dm_read_state = AsyncMock(
            return_value={"read_inbox_max_id": 5, "top_message_id": 9, "unread_count": 1}
        )
        with patch("hermes_tg_bridge.server.get_config", return_value={"dm_inbox_backfill": "unread"}):
            for _ in range(3):
                await _seed_dm_cursors(
                    bridge=bridge,
                    policy={},
                    allowed_senders=[_sender("123")],
                    consumer_id="dm_inbox",
                    cursor_store=store,
                )
        self.assertEqual(bridge.get_dm_read_state.await_count, 1)


@unittest.skipIf(DmInboxBroker is None, "fastapi is not installed in this test environment")
class TestBrokerOverflow(unittest.IsolatedAsyncioTestCase):
    async def test_overflow_is_reported_once_then_cleared(self) -> None:
        broker = DmInboxBroker(max_events=2)
        for message_id in (1, 2):
            await broker.push({"sender_id": "123", "id": message_id})
        self.assertFalse(broker.take_dropped_flag())

        await broker.push({"sender_id": "123", "id": 3})
        self.assertTrue(broker.take_dropped_flag())
        self.assertFalse(broker.take_dropped_flag())


@unittest.skipIf(_merge_dm_events is None, "fastapi is not installed in this test environment")
class TestMergeDmEvents(unittest.TestCase):
    def test_duplicates_are_dropped_and_order_is_oldest_first(self) -> None:
        buffered = [{"sender_id": "123", "id": 2, "date_unix": 20}]
        recovered = [
            {"sender_id": "123", "id": 2, "date_unix": 20},
            {"sender_id": "123", "id": 1, "date_unix": 10},
        ]

        merged = _merge_dm_events(buffered, recovered, limit=10)

        self.assertEqual([event["id"] for event in merged], [1, 2])

    def test_limit_is_respected(self) -> None:
        events = [{"sender_id": "123", "id": i, "date_unix": i} for i in range(1, 6)]
        self.assertEqual(len(_merge_dm_events(events, [], limit=2)), 2)


@unittest.skipIf(_prune_dm_media is None, "fastapi is not installed in this test environment")
class TestMediaRetention(unittest.TestCase):
    def test_expired_files_are_removed_and_fresh_ones_kept(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_file = root / "123" / "1_old.jpg"
            new_file = root / "123" / "2_new.jpg"
            old_file.parent.mkdir(parents=True)
            old_file.write_bytes(b"old")
            new_file.write_bytes(b"new")
            stale = time.time() - 30 * 86400
            import os

            os.utime(old_file, (stale, stale))

            _prune_dm_media(root, retention_days=7.0)

            self.assertFalse(old_file.exists())
            self.assertTrue(new_file.exists())

    def test_zero_retention_disables_pruning(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ancient = root / "old.bin"
            ancient.write_bytes(b"x")
            stale = time.time() - 400 * 86400
            import os

            os.utime(ancient, (stale, stale))

            _prune_dm_media(root, retention_days=0.0)

            self.assertTrue(ancient.exists())


@unittest.skipIf(_text_send_cost is None, "fastapi is not installed in this test environment")
class TestSendCost(unittest.TestCase):
    def test_cost_tracks_the_number_of_telegram_messages(self) -> None:
        self.assertEqual(_text_send_cost("hi"), 1)
        self.assertEqual(_text_send_cost("x" * 4096), 1)
        self.assertEqual(_text_send_cost("x" * 4097), 2)
        self.assertEqual(_text_send_cost("x" * 12289), 4)

    def test_limiter_charges_the_full_cost_of_a_split_message(self) -> None:
        limiter = SendRateLimiter(max_per_min=5)

        self.assertIsNone(limiter.check(cost=4))
        # Only one slot left, so a 2-message send must be refused.
        self.assertIsNotNone(limiter.check(cost=2))
        self.assertIsNone(limiter.check(cost=1))


@unittest.skipIf(CORE_API_PATHS is None, "fastapi is not installed in this test environment")
class TestExtendedApiGate(unittest.TestCase):
    def test_gateway_endpoints_stay_available_when_extended_api_is_off(self) -> None:
        for path in ("/health", "/send_message", "/dm/inbox/poll", "/dm/inbox/ack", "/dm/read", "/dm/typing"):
            self.assertIn(path, CORE_API_PATHS)

    def test_privileged_endpoints_are_not_core(self) -> None:
        for path in (
            "/create_group",
            "/create_channel",
            "/promote_admin",
            "/ban_user",
            "/join_chat_by_link",
            "/invite_to_group",
            "/download_media",
            "/messages",
        ):
            self.assertNotIn(path, CORE_API_PATHS)


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(DmInboxBroker is None, "fastapi is not installed in this test environment")
class TestInboundDmPremiumFlag(unittest.IsolatedAsyncioTestCase):
    async def test_premium_reaches_serializer(self):
        from types import SimpleNamespace

        from hermes_tg_bridge import server

        bridge = SimpleNamespace(_is_premium=True, observe_peer_entity=lambda *a, **k: None)
        broker = SimpleNamespace(push=AsyncMock())
        message = SimpleNamespace(out=False, sender=SimpleNamespace(id=1))
        event = SimpleNamespace(is_private=True, message=message)
        with patch.object(server, "_bridge", bridge), patch.object(server, "_dm_broker", broker), \
                patch.object(server, "_serialize_message", return_value={"sender_id": 1}) as serialize:
            await server._on_new_dm(event)
        self.assertIs(serialize.call_args.kwargs["premium"], True)
        broker.push.assert_awaited_once()


@unittest.skipIf(DmInboxBroker is None, "fastapi is not installed in this test environment")
class TestSharedBrokerConsumers(unittest.IsolatedAsyncioTestCase):
    async def test_overflow_flag_is_per_consumer_and_events_are_kept(self) -> None:
        broker = DmInboxBroker(max_events=2)
        for message_id in (1, 2, 3):
            await broker.push({"sender_id": "123", "id": message_id})
        self.assertTrue(broker.take_dropped_flag("a"))
        self.assertTrue(broker.take_dropped_flag("b"))
        self.assertFalse(broker.take_dropped_flag("a"))
        pending = broker.list_pending(allowed_senders=[_sender("123")], cursor_map={"123": 2}, limit=10)
        self.assertEqual([e["id"] for e in pending], [3])
        other = broker.list_pending(allowed_senders=[_sender("123")], cursor_map={}, limit=10)
        self.assertEqual([e["id"] for e in other], [2, 3])


@unittest.skipIf(DmInboxBroker is None, "fastapi is not installed in this test environment")
class TestDenyAndRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_read_deny_removes_allowed_dm_sender(self) -> None:
        from hermes_tg_bridge.server import _resolve_allowed_dm_senders

        class Cache:
            async def resolve(self, bridge, value):
                return {"id": str(value), "username": f"u{value}", "peer": str(value)}

        policy = {"read_allow_chat_ids": ["1", "2"], "read_deny_chat_ids": ["u2"]}
        with patch("hermes_tg_bridge.server.get_resolved_peer_cache", return_value=Cache()):
            senders = await _resolve_allowed_dm_senders(AsyncMock(), policy)
            self.assertEqual([s.cursor_key for s in senders], ["1"])
            policy["read_deny_chat_ids"] = ["*"]
            self.assertEqual(await _resolve_allowed_dm_senders(AsyncMock(), policy), [])

    async def test_recovery_drops_messages_from_other_senders(self) -> None:
        from hermes_tg_bridge.server import _recover_dm_events

        bridge = AsyncMock()
        bridge.get_incoming_direct_messages.return_value = [
            {"id": 5, "sender_id": "123", "date_unix": 1},
            {"id": 6, "sender_id": "999", "date_unix": 2},
        ]
        out = await _recover_dm_events(
            bridge=bridge, policy={}, allowed_senders=[_sender("123")], cursor_map={}, limit=10
        )
        self.assertEqual([m["id"] for m in out], [5])

    def test_cost_uses_the_clients_splitter(self) -> None:
        text = ("a" * 4000 + "\n\n") * 2
        self.assertEqual(_text_send_cost(text), 2)


@unittest.skipIf(DmInboxBroker is None, "fastapi is not installed in this test environment")
class TestReactionRateLimitAndIdempotencyScope(unittest.IsolatedAsyncioTestCase):
    async def test_reaction_and_delete_hit_rate_limit(self) -> None:
        from fastapi import HTTPException
        from hermes_tg_bridge.server import delete_message, remove_reaction, send_reaction

        from types import SimpleNamespace

        operator = SimpleNamespace(state=SimpleNamespace(pinned_profile=None))
        limiter = SendRateLimiter(max_per_min=1)
        limiter.check()
        with patch("hermes_tg_bridge.server._send_rate_limiter", limiter):
            for fn in (send_reaction, remove_reaction, delete_message):
                with self.assertRaises(HTTPException) as ctx:
                    await fn(operator, None)
                self.assertEqual(ctx.exception.status_code, 429)

    def test_profile_token_does_not_spend_the_operator_budget(self) -> None:
        from types import SimpleNamespace

        from fastapi import HTTPException
        from hermes_tg_bridge.server import _check_send_rate_limit

        def req(pinned):
            return SimpleNamespace(state=SimpleNamespace(pinned_profile=pinned))

        with patch("hermes_tg_bridge.server._send_rate_limiter", SendRateLimiter(max_per_min=2)), patch(
            "hermes_tg_bridge.server._profile_rate_limiters", {}
        ), patch("hermes_tg_bridge.server._MAX_SENDS_PER_MIN", 2):
            with self.assertRaises(HTTPException):
                _check_send_rate_limit(req("p1"), cost=25)
            _check_send_rate_limit(req("p1"), cost=2)
            with self.assertRaises(HTTPException):
                _check_send_rate_limit(req("p1"))
            _check_send_rate_limit(req(None), cost=2)  # operator budget untouched
            _check_send_rate_limit(req("p2"), cost=2)

    def test_idempotency_key_scoped_by_path_and_profile(self) -> None:
        from unittest.mock import Mock
        from hermes_tg_bridge.server import _check_send_idempotency, _idempotency_cache

        def req(path, profile, pinned=None):
            r = Mock()
            r.url.path = path
            r.state.pinned_profile = pinned
            hdrs = {"Idempotency-Key": "k"}
            if profile is not None:
                hdrs["x-hermes-policy-profile"] = profile
            r.headers.get = lambda name, default=None: hdrs.get(name, default)
            return r

        key, _ = _check_send_idempotency(req("/send_message", "p1"))
        _idempotency_cache.put(key, {"ok": 1})
        self.assertEqual(_check_send_idempotency(req("/send_message", "p1"))[1], {"ok": 1})
        self.assertEqual(_check_send_idempotency(req("/send_message", "p2"))[0] == key, False)
        self.assertNotEqual(_check_send_idempotency(req("/send_file", "p1"))[1], {"ok": 1})
        # Profile tokens may omit the header: the pinned profile still separates cache entries.
        pinned_key, _ = _check_send_idempotency(req("/send_message", None, pinned="p1"))
        self.assertEqual(pinned_key, key)
        self.assertNotEqual(_check_send_idempotency(req("/send_message", None, pinned="p2"))[0], key)



@unittest.skipIf(DmInboxBroker is None, "fastapi is not installed in this test environment")
class TestSecondReviewFixes(unittest.IsolatedAsyncioTestCase):
    async def test_username_deny_on_numeric_allow_is_checked_per_event(self) -> None:
        from hermes_tg_bridge.server import (
            ResolvedPeerCache,
            _dm_deny_keys,
            _match_allowed_dm_sender,
            _resolve_allowed_dm_senders,
        )

        bridge = AsyncMock()
        policy = {"read_allow_chat_ids": ["123", "456"], "read_deny_chat_ids": ["@alice"]}
        with patch("hermes_tg_bridge.server.get_resolved_peer_cache", return_value=ResolvedPeerCache()):
            senders = await _resolve_allowed_dm_senders(bridge, policy)
        # No RPC per allowed id just because deny has a username (header-driven amplification).
        bridge.resolve_peer_identifiers.assert_not_awaited()
        deny = _dm_deny_keys(policy)
        self.assertIsNone(_match_allowed_dm_sender(senders, "123", "alice", deny_keys=deny))
        self.assertIsNotNone(_match_allowed_dm_sender(senders, "456", "bob", deny_keys=deny))

    async def test_username_deny_still_filters_events_when_resolution_fails(self) -> None:
        from hermes_tg_bridge.server import _match_allowed_dm_sender

        broker = DmInboxBroker()
        await broker.push({"sender_id": "123", "sender_username": "alice", "id": 7})
        deny = frozenset({"alice"})
        pending = broker.list_pending(allowed_senders=[_sender("123")], cursor_map={}, limit=10, deny_keys=deny)
        self.assertEqual(pending, [])
        self.assertIsNone(_match_allowed_dm_sender([_sender("123")], "123", "alice", deny_keys=deny))

    async def test_buffer_prunes_only_when_every_consumer_acked(self) -> None:
        broker = DmInboxBroker(max_events=2)
        await broker.push({"sender_id": "123", "id": 1})
        await broker.push({"sender_id": "123", "id": 2})
        broker.prune_acked({"a": {"123": 2}, "b": {"123": 1}})
        other = broker.list_pending(allowed_senders=[_sender("123")], cursor_map={"123": 1}, limit=10)
        self.assertEqual([e["id"] for e in other], [2])  # b has not acked 2 yet
        broker.prune_acked({"a": {"123": 2}, "b": {"123": 2}})
        await broker.push({"sender_id": "123", "id": 3})
        await broker.push({"sender_id": "123", "id": 4})
        self.assertFalse(broker.take_dropped_flag("a"))  # acked events freed the room

    async def test_recovery_fills_missing_sender_id(self) -> None:
        from hermes_tg_bridge.server import _recover_dm_events

        bridge = AsyncMock()
        bridge.get_incoming_direct_messages.return_value = [{"id": 5, "sender_id": None, "date_unix": 1}]
        out = await _recover_dm_events(
            bridge=bridge, policy={}, allowed_senders=[_sender("123")], cursor_map={}, limit=10
        )
        self.assertEqual([(m["id"], m["sender_id"]) for m in out], [(5, "123")])


@unittest.skipIf(DmInboxBroker is None, "fastapi is not installed in this test environment")
class TestThirdReviewFixes(unittest.IsolatedAsyncioTestCase):
    async def test_events_without_any_cursor_are_pruned_after_grace(self) -> None:
        from hermes_tg_bridge.server import UNSERVED_DM_EVENT_GRACE_SEC

        broker = DmInboxBroker(max_events=3)
        await broker.push({"sender_id": "999", "id": 1})  # stranger: no consumer serves 999
        await broker.push({"sender_id": "123", "id": 2})  # served, unacked
        start = broker._events[0].received_at
        broker.prune_acked({"a": {"123": 0}}, now=start + 1)
        self.assertEqual(len(broker._events), 2)  # still inside the grace period
        broker.prune_acked({"a": {"123": 0}}, now=start + UNSERVED_DM_EVENT_GRACE_SEC + 1)
        self.assertEqual([e.message_id for e in broker._events], [2])

    async def test_numeric_allow_never_triggers_a_lookup(self) -> None:
        from hermes_tg_bridge.server import ResolvedPeerCache

        bridge = AsyncMock()
        out = await ResolvedPeerCache().resolve(bridge, "123")
        self.assertEqual(out["id"], "123")
        bridge.resolve_peer_identifiers.assert_not_awaited()

    async def test_prune_keeps_unseeded_senders_of_the_current_request(self) -> None:
        from hermes_tg_bridge.server import UNSERVED_DM_EVENT_GRACE_SEC

        broker = DmInboxBroker()
        await broker.push({"id": 7, "sender_id": "555"})
        later = time.monotonic() + UNSERVED_DM_EVENT_GRACE_SEC + 1
        broker.prune_acked({}, now=later, keep_senders={"555"})
        self.assertEqual([e.message_id for e in broker._events], [7])
        broker.prune_acked({}, now=later)
        self.assertEqual(len(broker._events), 0)


@unittest.skipIf(DmInboxBroker is None, "fastapi is not installed in this test environment")
class TestFourthReviewFixes(unittest.IsolatedAsyncioTestCase):
    async def test_reply_delay_does_not_hold_the_send_lock(self) -> None:
        from types import SimpleNamespace

        from hermes_tg_bridge.client import BridgeClient

        bridge = BridgeClient(AsyncMock(), reply_delay_sec=0)
        bridge.ensure_connected = AsyncMock(return_value=True)
        bridge._get_delay = lambda policy: 0.2
        async with bridge._send_lock:
            sleeper = asyncio.ensure_future(bridge._delay_before_write(SimpleNamespace()))
            await asyncio.sleep(0.05)
            self.assertFalse(bridge._send_lock.locked())  # others may send meanwhile
            await sleeper
            self.assertTrue(bridge._send_lock.locked())  # held again for the caller's exit

    async def test_media_none_or_oversized_leftover_is_never_attached(self) -> None:
        from hermes_tg_bridge.server import (
            AllowedDmSender,
            _enrich_dm_events_with_downloaded_media,
            _resolve_dm_media_output_path,
        )

        sender = AllowedDmSender(peer_ref="1", cursor_key="1", match_keys=frozenset({"1"}))
        event = {"id": 5, "sender_id": "1", "has_media": True, "media_type": "MessageMediaDocument",
                 "file_name": "a.bin", "mime_type": "application/octet-stream"}
        with TemporaryDirectory() as root, patch(
            "hermes_tg_bridge.server.get_config",
            return_value={"dm_auto_download_media": True, "dm_media_path": root},
        ), patch.dict("os.environ", {"TELEGRAM_DM_MEDIA_MAX_BYTES": "3"}):
            out_path = _resolve_dm_media_output_path(dict(event), Path(root).resolve())
            out_path.parent.mkdir(parents=True, exist_ok=True)
            bridge = AsyncMock()

            async def leave_file(*args, **kwargs):  # oversized download whose unlink failed
                out_path.write_bytes(b"x" * 10)
                return None

            bridge.download_media_for_inbox.side_effect = leave_file
            first = await _enrich_dm_events_with_downloaded_media(
                bridge=bridge, policy={}, allowed_senders=[sender], events=[dict(event)]
            )
            self.assertNotIn("media_path", first[0])
            # Next poll finds the leftover: the cap is re-checked instead of trusting exists().
            second = await _enrich_dm_events_with_downloaded_media(
                bridge=bridge, policy={}, allowed_senders=[sender], events=[dict(event)]
            )
            self.assertNotIn("media_path", second[0])
            self.assertFalse(out_path.exists())

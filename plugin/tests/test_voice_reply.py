import asyncio
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

from adapter import AdapterConfig, BridgeClient, TelegramUserAdapter, _read_voice, _voice_roots


AUDIO = b"OggS" + bytes(22) + b"\x01\x13OpusHead" + bytes(11)


def test_only_cache_voice_files(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    outside = tmp_path / "other.ogg"
    outside.write_bytes(AUDIO)
    (root / "link.ogg").symlink_to(outside)
    (root / "bad.ogg").write_bytes(b"not audio")
    for path in (outside, root / "link.ogg", root / "bad.ogg", root / ".." / outside.name):
        with pytest.raises((OSError, ValueError)):
            _read_voice(path, (root,))


def test_reads_every_directory_hermes_writes_audio_to(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path / "tmp"))
    home = tmp_path / "home"
    (tmp_path / "link").symlink_to(home)
    for directory in (home / "cache" / "audio", home / "audio_cache", tmp_path / "tmp" / "hermes_voice"):
        directory.mkdir(parents=True)
        path = directory / "tts.ogg"
        path.write_bytes(AUDIO)
        assert _read_voice(path.resolve(), _voice_roots(tmp_path / "link")) == AUDIO


def test_hermes_tts_is_asked_for_opus():
    registry = pytest.importorskip("gateway.platform_registry")
    if "opus_voice" not in registry.PlatformEntry.__dataclass_fields__:
        pytest.skip("Hermes before 1.0")
    from tools.tts_tool import wants_opus_voice

    assert wants_opus_voice("telegram_user")


def test_auto_tts_file_is_accepted(monkeypatch):
    base = pytest.importorskip("gateway.platforms.base")
    if not hasattr(base, "build_auto_tts_output_path"):
        pytest.skip("not a real Hermes")
    path = Path(base.build_auto_tts_output_path("telegram_user"))
    path.write_bytes(AUDIO)
    try:
        assert _read_voice(path, _voice_roots(Path("/nonexistent"))) == AUDIO
    finally:
        path.unlink()


def test_routed_voice_uses_destination_profile(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    audio = tmp_path / "cache" / "scratch" / "test.ogg"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(AUDIO)
    bridge = AsyncMock()
    bridge.send_voice.return_value = {"ok": True, "message_id": 9}
    adapter = TelegramUserAdapter(AdapterConfig(), bridge=bridge)
    monkeypatch.setattr(adapter, "build_source", lambda **kw: SimpleNamespace(**kw))
    runner = SimpleNamespace(_resolve_profile_home_for_source=lambda src: tmp_path if src.user_id == "42" else tmp_path / "other")
    monkeypatch.setattr(adapter, "gateway_runner", runner, raising=False)
    assert asyncio.run(adapter.send_voice("42", str(audio))).success
    assert not asyncio.run(adapter.send_voice("43", str(audio))).success
    bridge.send_voice.assert_awaited_once()


def test_voice_reply(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    monkeypatch.setitem(sys.modules, "hermes_constants", SimpleNamespace(get_hermes_home=lambda: tmp_path))
    path = tmp_path / "cache" / "reply.ogg"
    path.parent.mkdir()
    path.write_bytes(AUDIO)
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "message_id": 55})

    async def send():
        config = AdapterConfig(bridge_url="http://bridge.test", api_token="test", write_to=["42"])
        bridge = BridgeClient(config)
        await bridge.close()
        async with httpx.AsyncClient(base_url=config.bridge_url, transport=httpx.MockTransport(handle)) as client:
            bridge.client = client
            adapter = TelegramUserAdapter(config, bridge=bridge)
            result = await adapter.send_voice("42", str(path), caption="Привет", reply_to="8")
            assert result.success and result.message_id == "55"

    asyncio.run(send())
    request, = requests
    assert request.url.path == "/dm/voice"
    assert request.url.params["peer"] == "42" and request.url.params["reply_to"] == "8"
    assert request.content == AUDIO and request.headers["Idempotency-Key"]
    assert request.headers["Authorization"] == "Bearer test"
    assert unquote(request.headers["X-Voice-Caption"]) == "Привет"

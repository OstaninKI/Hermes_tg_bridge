from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import os
import re
import stat
import tempfile
import unicodedata
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

try:
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.base import (
        BasePlatformAdapter,
        MessageEvent,
        MessageType,
        SendResult,
        cache_media_bytes,
        classify_send_error,
    )
except ImportError as _gateway_error:  # pragma: no cover - exercised only outside a Hermes install
    # Only a missing ``gateway`` package means "not inside Hermes". A missing name
    # or submodule in an installed gateway means a Hermes update changed the API:
    # fail the plugin load instead of running on the shim below.
    if _gateway_error.name != "gateway":
        raise ImportError(
            f"[telegram_user] Hermes gateway API changed, plugin needs an update: {_gateway_error}"
        ) from _gateway_error
    # Test/standalone shim. Mirrors the real gateway API (NousResearch/hermes-agent,
    # gateway/platforms/base.py) closely enough to exercise adapter logic; anything
    # added here must match the upstream signature it stands in for.
    cache_media_bytes = None  # type: ignore[assignment]

    def classify_send_error(exc: BaseException | None, error_text: str = "") -> str:
        blob = f"{exc or ''} {error_text}".lower()
        if "429" in blob or "too many requests" in blob or "rate limit" in blob:
            return "rate_limited"
        if "403" in blob or "forbidden" in blob:
            return "forbidden"
        if "404" in blob or "not found" in blob:
            return "not_found"
        if "timeout" in blob or "connect" in blob:
            return "transient"
        return "unknown"

    class Platform(str):
        def __new__(cls, value: str) -> "Platform":
            return str.__new__(cls, value)

    @dataclass
    class PlatformConfig:
        extra: dict[str, Any] = field(default_factory=dict)

    class MessageType(Enum):
        TEXT = "text"
        LOCATION = "location"
        PHOTO = "photo"
        VIDEO = "video"
        AUDIO = "audio"
        VOICE = "voice"
        DOCUMENT = "document"
        STICKER = "sticker"
        COMMAND = "command"

    @dataclass
    class MessageEvent:
        text: str
        message_type: MessageType = MessageType.TEXT
        source: Any = None
        raw_message: Any = None
        message_id: str | None = None
        media_urls: list[str] = field(default_factory=list)
        media_types: list[str] = field(default_factory=list)
        reply_to_message_id: str | None = None
        metadata: dict[str, Any] = field(default_factory=dict)

    @dataclass
    class SendResult:
        success: bool
        message_id: str | None = None
        error: str | None = None
        raw_response: Any = None
        retryable: bool = False
        retry_after: float | None = None
        continuation_message_ids: tuple = ()
        error_kind: str | None = None

    class BasePlatformAdapter:
        def __init__(self, config: Any, platform: Any) -> None:
            self.config = config
            self.platform = platform
            self._running = False
            self._message_handler = None

        @property
        def name(self) -> str:
            return str(self.platform)

        @property
        def is_connected(self) -> bool:
            return self._running

        def _mark_connected(self) -> None:
            self._running = True

        def _mark_disconnected(self) -> None:
            self._running = False

        def _set_fatal_error(self, code: str, message: str, *, retryable: bool) -> None:
            self._running = False
            self._fatal_error_code = code
            self._fatal_error_message = message
            self._fatal_error_retryable = retryable

        def build_source(
            self,
            chat_id: str,
            chat_name: str | None = None,
            chat_type: str = "dm",
            user_id: str | None = None,
            user_name: str | None = None,
            thread_id: str | None = None,
            chat_topic: str | None = None,
            user_id_alt: str | None = None,
            chat_id_alt: str | None = None,
            is_bot: bool = False,
            scope_id: str | None = None,
            guild_id: str | None = None,
            parent_chat_id: str | None = None,
            message_id: str | None = None,
            role_authorized: bool = False,
            auto_thread_created: bool = False,
            auto_thread_initial_name: str | None = None,
        ) -> Any:
            return SimpleNamespace(
                platform=self.platform,
                chat_id=str(chat_id),
                chat_name=chat_name,
                chat_type=chat_type,
                user_id=str(user_id) if user_id else None,
                user_name=user_name,
                thread_id=str(thread_id) if thread_id else None,
                chat_topic=chat_topic,
                user_id_alt=user_id_alt,
                chat_id_alt=chat_id_alt,
                is_bot=is_bot,
                scope_id=str(scope_id) if scope_id else None,
                guild_id=str(guild_id) if guild_id else None,
                parent_chat_id=str(parent_chat_id) if parent_chat_id else None,
                message_id=str(message_id) if message_id else None,
            )

        async def handle_message(self, event: MessageEvent) -> None:
            if self._message_handler is None:
                return
            result = self._message_handler(event)
            if inspect.isawaitable(result):
                await result


# Give up on an inbound event after this many failed dispatch attempts and ack it
# anyway, so one poison message cannot wedge the whole inbox behind it.
MAX_EVENT_ATTEMPTS = 10

# Bound the failure bookkeeping so a long-lived gateway cannot grow it without limit.
MAX_TRACKED_FAILURES = 256

# Reuse one Idempotency-Key for retries of the same logical send within this window.
SEND_KEY_TTL_SEC = 120.0
MAX_TRACKED_SEND_KEYS = 256

# Skip inline media larger than this; the agent still gets the text and a marker.
DEFAULT_MEDIA_ROOT = "/var/lib/hermes-tg-bridge-media"
MAX_INLINE_MEDIA_BYTES = 100 * 1024 * 1024
MEDIA_PLACEHOLDER_PREFIX = "[Telegram media: "

MAX_POLL_BACKOFF_SEC = 60.0

# Telegram media class name -> Hermes message type, for media whose kind is not
# derivable from the MIME type alone.
_GEO_MEDIA_TYPES = frozenset({"MessageMediaGeo", "MessageMediaGeoLive", "MessageMediaVenue"})


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _int(value: Any, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    if not text:
        return []
    for separator in (",", ";"):
        if separator in text:
            return [item.strip() for item in text.split(separator) if item.strip()]
    return [text]


_FAKE_HINT_RE = re.compile(r"\[\s*(Telegram|The user)\b", re.IGNORECASE)


def _sanitize_inbound_text(text: str) -> str:
    """Defuse sender-typed "[Telegram ...]" / "[The user ...]" fake hints.

    NFKC folds fullwidth/compatibility lookalikes (and NBSP) to plain forms and
    category-Cf characters (zero-width space/joiner, BOM, ...) are dropped first,
    so those tricks cannot slip a hint past the match. Text without a fake hint is
    returned untouched: stripping Cf everywhere would break ZWJ emoji sequences.
    """
    folded = unicodedata.normalize("NFKC", text)
    folded = "".join(ch for ch in folded if unicodedata.category(ch) != "Cf")
    if not _FAKE_HINT_RE.search(folded):
        return text
    return _FAKE_HINT_RE.sub("[TG", folded)


def _media_roots() -> list[Path]:
    configured = os.environ.get("HERMES_TG_MEDIA_ROOT", "").strip()
    if configured:
        return [Path(configured).expanduser()]
    # Unset: only the systemd layout, which the backend owns. A Hermes-writable default
    # (~/.hermes/...) would let a compromised backend name any file planted there, so a
    # same-user local run sets HERMES_TG_MEDIA_ROOT explicitly.
    return [Path(DEFAULT_MEDIA_ROOT)]


def _inside_media_root(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False
    for root in _media_roots():
        try:
            resolved.relative_to(root.resolve())
            return True
        except (ValueError, OSError, RuntimeError):
            continue
    return False


def _normalize_peer_key(value: Any) -> str:
    """Match the backend's peer normalization so plugin and backend agree.

    Mirrors ``hermes_tg_bridge.client._normalize_peer``: numeric ids stay canonical
    integers, usernames lose a leading ``@`` and fold to lowercase.
    """
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    if text == "*":
        return "*"
    if text.lower() == "me":
        return "me"
    if text.startswith("@"):
        text = text[1:]
    if text.lstrip("-").isdigit():
        try:
            return str(int(text))
        except ValueError:
            return text
    return text.lower()


def _hint_value(value: Any) -> str:
    """Keep a sender-controlled value from breaking out of its ``[... | ...]`` hint."""
    if value is None:
        return ""
    return " ".join(str(value).replace("|", "/").replace("[", "(").replace("]", ")").split())


def _inbound_hints(event: dict[str, Any]) -> list[str]:
    """Location, contact and hidden-link details the message text alone does not carry."""
    hints: list[str] = []
    lat, lon = event.get("latitude"), event.get("longitude")
    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
        # Hermes' native Telegram location text (plugins/platforms/telegram/adapter.py,
        # _handle_location_message), minus its "ask what to find nearby" prompt: in a
        # personal DM a pin usually means "I'm here", not a search request.
        geo = ["[The user shared a location pin.]"]
        geo += [f"{label}: {v}" for key, label in (("venue_title", "Venue"), ("venue_address", "Address"))
                if (v := _hint_value(event.get(key)))]
        geo += [f"latitude: {lat}", f"longitude: {lon}",
                f"Map: https://www.google.com/maps/search/?api=1&query={lat},{lon}"]
        hints.append("\n".join(geo))

    name = _hint_value(f"{event.get('contact_first_name') or ''} {event.get('contact_last_name') or ''}")
    contact = [f"{label}:{v}" for label, v in (
        ("phone", _hint_value(event.get("contact_phone"))),
        ("name", name),
        ("user_id", _hint_value(event.get("contact_user_id"))),
    ) if v]
    if contact:
        hints.append("[Telegram contact | " + " | ".join(contact) + "]")

    entities = event.get("entities")
    for entity in entities if isinstance(entities, list) else []:
        if isinstance(entity, dict) and entity.get("type") == "MessageEntityTextUrl":
            if url := _hint_value(entity.get("url")):
                hints.append(f"[Telegram link | text:{_hint_value(entity.get('text'))} | url:{url}]")
    return hints


@dataclass(frozen=True)
class AdapterConfig:
    bridge_url: str = "http://127.0.0.1:8765"
    api_token: str = ""
    policy_profile: str = "dm_inbox"
    # None = unset (no narrowing); [] = set but empty (no one).
    allow_from: list[str] | None = None
    deny_from: list[str] = field(default_factory=list)
    write_to: list[str] | None = None
    deny_write_to: list[str] = field(default_factory=list)
    allow_all_users: bool = False
    mark_read_on_inbound: bool = True
    typing_while_replying: bool = True
    poll_timeout_ms: int = 25000
    poll_interval_ms: int = 1500

    @classmethod
    def from_env_and_extra(cls, extra: dict[str, Any] | None = None) -> "AdapterConfig":
        extra = extra or {}

        def pick(env_suffix: str, extra_key: str, fallback: Any = None) -> Any:
            env_name = f"HERMES_TG_{env_suffix}"
            if env_name in os.environ:
                return os.environ[env_name]
            if extra_key in extra:
                return extra[extra_key]
            return fallback

        def pick_any(env_suffix: str, extra_keys: list[str], fallback: Any = None) -> Any:
            env_name = f"HERMES_TG_{env_suffix}"
            if env_name in os.environ:
                return os.environ[env_name]
            for key in extra_keys:
                if key in extra:
                    return extra[key]
            return fallback

        def pick_token(fallback: Any = None) -> Any:
            if "HERMES_TG_BRIDGE_API_TOKEN" in os.environ:
                return os.environ["HERMES_TG_BRIDGE_API_TOKEN"]
            if "api_token" in extra:
                return extra["api_token"]
            return fallback

        allow_raw = pick_any("ALLOWED_USERS", ["allow_from", "allowed_users"])
        allow_from = _list(allow_raw) if allow_raw is not None else None
        # An explicitly configured (even empty) write_to means "these peers and no
        # others" — only an absent one falls back to mirroring the read allowlist.
        write_to_raw = pick("WRITE_TO", "write_to")
        write_to = _list(write_to_raw) if write_to_raw is not None else allow_from

        return cls(
            bridge_url=str(pick("BRIDGE_URL", "bridge_url", cls.bridge_url)).rstrip("/"),
            api_token=str(pick_token(cls.api_token)),
            policy_profile=str(pick("POLICY_PROFILE", "policy_profile", cls.policy_profile)),
            allow_from=allow_from,
            deny_from=_list(pick("DENY_FROM", "deny_from")),
            write_to=write_to,
            deny_write_to=_list(pick("DENY_WRITE_TO", "deny_write_to")),
            allow_all_users=_bool(pick("ALLOW_ALL_USERS", "allow_all_users"), cls.allow_all_users),
            mark_read_on_inbound=_bool(
                pick("MARK_READ_ON_INBOUND", "mark_read_on_inbound"),
                cls.mark_read_on_inbound,
            ),
            typing_while_replying=_bool(
                pick("TYPING_WHILE_REPLYING", "typing_while_replying"),
                cls.typing_while_replying,
            ),
            poll_timeout_ms=_int(pick("POLL_TIMEOUT_MS", "poll_timeout_ms"), cls.poll_timeout_ms),
            poll_interval_ms=_int(pick("POLL_INTERVAL_MS", "poll_interval_ms"), cls.poll_interval_ms),
        )


def _parse_retry_after(value: str | None, default: float) -> float:
    if value is None:
        return default
    try:
        seconds = float(value.strip())
        return min(max(seconds, 0), 60)
    except (ValueError, AttributeError):
        return default


def build_policy_headers(config: AdapterConfig) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {config.api_token}",
        "X-Hermes-Policy-Profile": config.policy_profile,
    }
    # The backend intersects these with its own policy, so they can only narrow it.
    # Set-but-empty is sent as an empty value: the backend parses it to [] = no one.
    if config.allow_from is not None:
        headers["X-Hermes-Allow-From"] = ",".join(config.allow_from)
    if config.deny_from:
        headers["X-Hermes-Deny-From"] = ",".join(config.deny_from)
    if config.write_to is not None:
        headers["X-Hermes-Write-To"] = ",".join(config.write_to)
    if config.deny_write_to:
        headers["X-Hermes-Deny-Write-To"] = ",".join(config.deny_write_to)
    return headers


def _voice_roots(home: Path) -> tuple[Path, ...]:
    """Where Hermes leaves audio meant for delivery."""
    return (
        home / "cache",
        home / "audio_cache",  # get_hermes_dir() keeps using a populated legacy directory
        Path(tempfile.gettempdir()) / "hermes_voice",  # auto-TTS: build_auto_tts_output_path()
    )


def _read_voice(path: Path, roots: tuple[Path, ...]) -> bytes:
    # Hermes hands over resolved paths, so a symlinked home must be resolved as well.
    path = path.resolve()
    root = next((r for r in (item.resolve() for item in roots) if path.is_relative_to(r)), None)
    if root is None:
        raise ValueError("Voice file outside the Hermes audio directories")
    parts = path.relative_to(root).parts
    if not parts or path.suffix.lower() not in {".ogg", ".opus", ".oga"}:
        raise ValueError("Expected an Ogg Opus voice file")
    # Walk relative to pinned directories; never follow links or block on a FIFO.
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(root, flags | os.O_DIRECTORY)
    try:
        for name in parts[:-1]:
            child = os.open(name, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    limit = 8 * 1024 * 1024
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise ValueError("Expected a regular voice file up to 8 MiB")
        audio = stream.read(limit + 1)
    if len(audio) > limit or not audio.startswith(b"OggS") or audio[28:36] != b"OpusHead":
        raise ValueError("Expected Ogg Opus up to 8 MiB")
    return audio


class BridgeClient:
    def __init__(self, config: AdapterConfig) -> None:
        self.config = config
        self.headers = build_policy_headers(config)
        self.poll_timeout = (config.poll_timeout_ms / 1000.0) + 10.0
        # Writes get their own budget: the backend may sit on a reply delay, a
        # 30s RPC timeout and a FloodWait retry before it answers, and a client
        # timeout there produces a duplicate message on the next attempt.
        self.write_timeout = 90.0
        self.client = httpx.AsyncClient(
            base_url=config.bridge_url,
            timeout=30.0,
            headers=self.headers,
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def health(self) -> Any:
        response = await self.client.get("/health", headers=self.headers)
        response.raise_for_status()
        return response.json()

    async def poll_inbox(self, limit: int = 10) -> list[Any]:
        response = await self.client.get(
            "/dm/inbox/poll",
            params={"timeout_ms": self.config.poll_timeout_ms, "limit": limit},
            headers=self.headers,
            timeout=self.poll_timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict):
            events = payload.get("events", [])
            return events if isinstance(events, list) else []
        return []

    async def send_message(
        self,
        peer: Any,
        text: str,
        reply_to: Any | None = None,
        idempotency_key: str | None = None,
    ) -> Any:
        headers = dict(self.headers)
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        response = await self.client.post(
            "/send_message",
            json={"peer": peer, "text": text, "reply_to": reply_to},
            headers=headers,
            timeout=self.write_timeout,
        )
        response.raise_for_status()
        return response.json()

    async def send_voice(self, peer, audio: bytes, caption, reply_to, key: str) -> Any:
        params = {"peer": str(peer)}
        if reply_to is not None:
            params["reply_to"] = str(reply_to)
        response = await self.client.post(
            "/dm/voice", params=params, content=audio, timeout=self.write_timeout,
            headers={**self.headers, "Content-Type": "audio/ogg", "Idempotency-Key": key,
                     "X-Voice-Caption": quote(caption or "")},
        )
        response.raise_for_status()
        return response.json()

    async def transcribe_voice(self, peer: Any, message_id: int) -> Any:
        # The backend may wait up to 30s for Telegram's async transcription.
        response = await self.client.post(
            "/transcribe_voice",
            json={"peer": peer, "message_id": message_id},
            headers=self.headers,
            timeout=self.write_timeout,
        )
        response.raise_for_status()
        return response.json()

    async def ack(self, event: dict[str, Any]) -> Any:
        return await self._post_dm_state("/dm/inbox/ack", event)

    async def mark_read(self, event: dict[str, Any]) -> Any:
        return await self._post_dm_state("/dm/read", event)

    async def send_typing(self, sender_id: Any, sender_username: Any | None = None) -> Any:
        response = await self.client.post(
            "/dm/typing",
            json={"sender_id": sender_id, "sender_username": sender_username},
            headers=self.headers,
        )
        response.raise_for_status()
        return response.json()

    async def _post_dm_state(self, path: str, event: dict[str, Any]) -> Any:
        response = await self.client.post(
            path,
            json={
                "sender_id": str(event["sender_id"]),
                "sender_username": event.get("sender_username"),
                "message_id": int(event["id"]),
            },
            headers=self.headers,
        )
        response.raise_for_status()
        return response.json()


class TelegramUserAdapter(BasePlatformAdapter):
    platform_name = "telegram_user"

    def __init__(self, config: AdapterConfig | PlatformConfig, bridge: Any | None = None) -> None:
        # The base adapter reads PlatformConfig fields (extra, typing_indicator, ...),
        # so it must never see our own AdapterConfig.
        base_config = PlatformConfig() if isinstance(config, AdapterConfig) else config
        super().__init__(config=base_config, platform=Platform(self.platform_name))
        extra = getattr(config, "extra", {}) if not isinstance(config, AdapterConfig) else {}
        self.adapter_config = config if isinstance(config, AdapterConfig) else AdapterConfig.from_env_and_extra(extra)
        self.bridge = bridge or BridgeClient(self.adapter_config)
        self._poll_task: asyncio.Task[Any] | None = None
        self._failed_events: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._send_keys: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._allow_keys = frozenset(
            key for key in (_normalize_peer_key(item) for item in (self.adapter_config.allow_from or ())) if key
        )

    @property
    def name(self) -> str:
        return "Telegram User"

    @property
    def enforces_own_access_policy(self) -> bool:
        """The bridge backend gates inbound DMs against its own read allowlist.

        The backend refuses to serve ``/dm/inbox/poll`` without an explicit list of
        allowed senders, so every event that reaches this adapter already passed a
        real allowlist check — not an "open" default. Reported as ``False`` under
        ``allow_all_users`` so the gateway keeps requiring its own explicit opt-in
        rather than treating open access as pre-authorized.
        """
        return not self.adapter_config.allow_all_users

    def _sender_allowed(self, event: dict[str, Any]) -> bool:
        """UX-level filter. The backend policy is the actual trust boundary."""
        if self.adapter_config.allow_all_users or self.adapter_config.allow_from is None:
            return True
        candidates = {
            _normalize_peer_key(event.get("sender_id")),
            _normalize_peer_key(event.get("sender_username")),
        }
        return bool(candidates & self._allow_keys)

    @staticmethod
    def _event_key(event: dict[str, Any]) -> tuple[str, str]:
        return (str(event.get("sender_id", "")), str(event.get("id", "")))

    def _record_failure(self, key: tuple[str, str]) -> int:
        attempts = self._failed_events.pop(key, 0) + 1
        self._failed_events[key] = attempts
        while len(self._failed_events) > MAX_TRACKED_FAILURES:
            self._failed_events.popitem(last=False)
        return attempts

    def _message_type_for(self, event: dict[str, Any]) -> MessageType:
        if not event.get("has_media"):
            return MessageType.TEXT
        media_type = str(event.get("media_type") or "")
        if media_type in _GEO_MEDIA_TYPES:
            return MessageType.LOCATION
        if event.get("is_voice_note"):
            return MessageType.VOICE
        mime = str(event.get("mime_type") or "").lower()
        if media_type == "MessageMediaPhoto" or mime.startswith("image/"):
            return MessageType.PHOTO
        if mime.startswith("video/"):
            return MessageType.VIDEO
        if mime.startswith("audio/"):
            return MessageType.AUDIO
        return MessageType.DOCUMENT

    def event_to_message(self, event: dict[str, Any]) -> MessageEvent:
        # A sender must not be able to type a fake "[Telegram ...]" hint.
        text = _sanitize_inbound_text(str(event.get("text") or ""))
        hints = _inbound_hints(event)
        if not text and not hints and event.get("has_media"):
            # Dropped again once a file is attached: Hermes then writes its own media note.
            media_type = event.get("media_type") or "unknown"
            text = f"{MEDIA_PLACEHOLDER_PREFIX}{media_type}]"
        if hints:
            text = "\n\n".join(filter(None, [text, *hints]))

        sender_id = str(event.get("sender_id", ""))
        sender_name = event.get("sender_name")
        sender_username = event.get("sender_username")
        display_name = sender_name or sender_username or sender_id
        message_id = str(event["id"])

        source = self.build_source(
            chat_id=sender_id,
            chat_name=display_name,
            chat_type="dm",
            user_id=sender_id,
            user_name=display_name,
            message_id=message_id,
        )
        reply_to = event.get("reply_to_message_id")
        return MessageEvent(
            text=text,
            message_type=self._message_type_for(event),
            source=source,
            raw_message=event,
            message_id=message_id,
            reply_to_message_id=str(reply_to) if reply_to else None,
        )

    async def _attach_media(
        self, event: dict[str, Any], message: MessageEvent, *, speech_to_stt: bool = False
    ) -> None:
        """Hand the backend's downloaded attachments to Hermes as agent-visible files.

        The backend writes inbound media into its own state directory; Hermes expects
        local paths inside its media cache (sandbox-translated). Copying the bytes
        through ``cache_media_bytes`` is what makes them reachable by the vision and
        file tools.
        """
        paths = event.get("media_paths")
        if not isinstance(paths, list) or not paths:
            single = event.get("media_path")
            paths = [single] if isinstance(single, str) and single.strip() else []
        if not paths:
            return

        mime_type = event.get("mime_type") if isinstance(event.get("mime_type"), str) else ""
        file_name = event.get("file_name") if isinstance(event.get("file_name"), str) else ""

        for raw_path in paths:
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            path = Path(raw_path)
            if not _inside_media_root(path):
                logger.warning(
                    "[telegram_user] refusing inbound media outside the media root (set HERMES_TG_MEDIA_ROOT "
                    "to the backend's TELEGRAM_DM_MEDIA_PATH): %s", raw_path,
                )
                continue
            try:
                stat = await asyncio.to_thread(path.stat)
            except OSError as exc:
                logger.warning("[telegram_user] inbound media unreadable (%s): %s", raw_path, exc)
                continue
            if stat.st_size > MAX_INLINE_MEDIA_BYTES:
                logger.warning(
                    "[telegram_user] skipping %s (%d bytes) — over the %d byte inline limit",
                    raw_path, stat.st_size, MAX_INLINE_MEDIA_BYTES,
                )
                continue
            if cache_media_bytes is None:
                # No Hermes media cache available (standalone/test run): pass the
                # backend path through unchanged rather than dropping the file.
                message.media_urls.append(str(path))
                message.media_types.append(mime_type or "application/octet-stream")
                continue
            try:
                data = await asyncio.to_thread(path.read_bytes)
                cached = await asyncio.to_thread(
                    lambda: cache_media_bytes(data, filename=file_name or path.name, mime_type=mime_type)
                )
            except Exception:
                logger.warning("[telegram_user] failed to cache inbound media %s", raw_path, exc_info=True)
                continue
            if cached is None:
                continue
            message.media_urls.append(cached.path)
            message.media_types.append(cached.media_type)
            if speech_to_stt and event.get("is_video_note") and cached.media_type.startswith("video/"):
                # A video circle is mostly speech. Hermes STT reads .mp4 (SUPPORTED_FORMATS in
                # tools/transcription_common.py) and routes any audio/* entry into it, so the
                # same file listed again as audio gets transcribed while the video stays visible.
                message.media_urls.append(cached.path)
                message.media_types.append("audio/mp4")

        if message.media_urls and message.text.startswith(MEDIA_PLACEHOLDER_PREFIX):
            message.text = ""

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        try:
            health = await self.bridge.health()
        except Exception as exc:
            logger.error("[telegram_user] bridge health check failed: %s", exc)
            self._set_fatal_error("bridge_unavailable", str(exc), retryable=True)
            return False
        self._mark_connected()
        self._poll_task = asyncio.create_task(self._poll_loop())
        logger.info(
            "[telegram_user] connected to bridge at %s (reconnect=%s)",
            self.adapter_config.bridge_url, is_reconnect,
        )
        if not is_reconnect:
            logger.info("[telegram_user] startup %s", startup_summary(self.adapter_config, health, self.config))
        return True

    async def disconnect(self) -> None:
        self._mark_disconnected()
        poll_task = self._poll_task
        self._poll_task = None
        if poll_task is not None:
            poll_task.cancel()
            try:
                await poll_task
            except asyncio.CancelledError:
                pass
        close = getattr(self.bridge, "close", None)
        if close is not None:
            result = close()
            if inspect.isawaitable(result):
                await result

    async def _poll_loop(self) -> None:
        delay = max(self.adapter_config.poll_interval_ms / 1000.0, 0.1)
        base_delay = min(delay, 5.0)
        backoff = base_delay
        while self._running:
            try:
                events = await self.bridge.poll_inbox()
                for event in events:
                    await self._handle_inbound_event(event)
                backoff = base_delay
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status == 401:
                    logger.error("[telegram_user] bridge rejected our token (%s); stopping poll loop", status)
                    self._set_fatal_error("bridge_unauthorized", str(exc), retryable=False)
                    self._mark_disconnected()
                    return
                detail = _response_detail(exc.response)
                if status == 403 and "bound to a different policy profile" in detail:
                    # A config mismatch, not a transient error: retrying would fail forever, silently.
                    logger.error(
                        "[telegram_user] the bridge token is pinned to another profile than "
                        "HERMES_TG_POLICY_PROFILE; stopping poll loop: %s", detail,
                    )
                    self._set_fatal_error("bridge_profile_mismatch", detail, retryable=False)
                    self._mark_disconnected()
                    return
                if status == 429:
                    sleep_time = _parse_retry_after(exc.response.headers.get("Retry-After"), base_delay)
                    logger.warning("[telegram_user] bridge rate-limited the poll; retrying in %ss", sleep_time)
                    await asyncio.sleep(sleep_time)
                    continue
                logger.warning(
                    "[telegram_user] poll failed with HTTP %s; retrying in %ss: %s",
                    status, backoff, _response_detail(exc.response),
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_POLL_BACKOFF_SEC)
            except Exception as exc:
                logger.warning("[telegram_user] poll failed (%s); retrying in %ss", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_POLL_BACKOFF_SEC)

    async def _force_ack(self, event: dict[str, Any], reason: str) -> None:
        """Ack an event we will not dispatch, so it stops being re-polled forever."""
        try:
            await self.bridge.ack(event)
        except Exception:
            logger.warning(
                "[telegram_user] could not ack skipped message %s (%s)",
                self._event_key(event), reason, exc_info=True,
            )

    async def _transcribe(self, event: dict[str, Any]) -> str:
        """Telegram Premium speech recognition; "" means fall back to Hermes' own STT."""
        if event.get("can_transcribe") is not True:
            return ""
        try:
            result = await self.bridge.transcribe_voice(event["sender_id"], int(event["id"]))
        except Exception:
            logger.warning("[telegram_user] transcription failed for %s", self._event_key(event), exc_info=True)
            return ""
        if not isinstance(result, dict) or not result.get("ok"):
            return ""
        return str(result.get("text") or "").strip()

    async def _handle_inbound_event(self, event: dict[str, Any]) -> None:
        key = self._event_key(event)
        if not self._sender_allowed(event):
            logger.info("[telegram_user] dropping message %s: sender not in allow_from", key)
            await self._force_ack(event, "sender not in allow_from")
            return

        try:
            message = self.event_to_message(event)
            transcript = await self._transcribe(event)
            if transcript:
                # Hermes' own STT passes a bare quoted line (gateway/run_inbound_transcription.py),
                # but then a session that earlier saw "speech recognition is not configured" kept
                # acting on that. So state the outcome; "reply to what it says" keeps the model off
                # the voice-mode commentary Hermes dropped its wrapper over. The "[Telegram" prefix
                # is one a sender cannot forge (see event_to_message).
                kind = "video circle" if event.get("is_video_note") else "voice message"
                message.text = f'[Telegram {kind}, transcribed successfully. Reply to what it says.]\n"{transcript}"'
            if transcript and event.get("is_voice_note"):
                # Already text: handing Hermes the audio would rerun its STT. TEXT also keeps
                # voice.auto_tts from speaking the reply; the agent can still send a voice note.
                message.message_type = MessageType.TEXT
            else:
                await self._attach_media(event, message, speech_to_stt=not transcript)
            await self.handle_message(message)
            await self.bridge.ack(event)
            logger.info("[telegram_user] inbound %s handed to Hermes", key)
        except Exception as exc:
            attempts = self._record_failure(key)
            if attempts < MAX_EVENT_ATTEMPTS:
                logger.warning(
                    "[telegram_user] message %s failed (attempt %d/%d): %s",
                    key, attempts, MAX_EVENT_ATTEMPTS, exc,
                )
                return
            logger.error(
                "[telegram_user] message %s failed %d times; acking it to unblock the inbox",
                key, attempts, exc_info=True,
            )
            await self._force_ack(event, "attempt limit reached")
            self._failed_events.pop(key, None)
            return

        self._failed_events.pop(key, None)
        if self.adapter_config.mark_read_on_inbound:
            try:
                await self.bridge.mark_read(event)
            except Exception:
                logger.warning("[telegram_user] read receipt failed for %s", key, exc_info=True)

    def _idempotency_key(self, chat_id: Any, content: str, reply_to: Any) -> str:
        """Stable key across retries of one logical send, fresh for a genuine repeat.

        Hermes retries a failed ``send()`` by calling it again with the same
        arguments, so the key has to be derived from those arguments rather than
        generated per call — otherwise a send that timed out client-side but landed
        in Telegram gets delivered twice. The window expires so that deliberately
        repeating the same text later is not swallowed as a duplicate.
        """
        loop_time = asyncio.get_event_loop().time()
        signature = hashlib.sha256(
            f"{chat_id}\x00{reply_to}\x00{content}".encode("utf-8", "replace")
        ).hexdigest()[:32]
        cached = self._send_keys.get(signature)
        if cached is not None and cached[1] > loop_time:
            return cached[0]
        key = f"{signature}-{uuid.uuid4().hex[:8]}"
        self._send_keys[signature] = (key, loop_time + SEND_KEY_TTL_SEC)
        self._send_keys.move_to_end(signature)
        while len(self._send_keys) > MAX_TRACKED_SEND_KEYS:
            self._send_keys.popitem(last=False)
        return key

    async def send(
        self,
        chat_id: Any,
        content: str,
        reply_to: Any | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        try:
            reply_to_id = int(reply_to) if reply_to is not None and reply_to != "" else None
        except (TypeError, ValueError):
            reply_to_id = None

        try:
            payload = await self.bridge.send_message(
                chat_id,
                content,
                reply_to_id,
                idempotency_key=self._idempotency_key(chat_id, content, reply_to_id),
            )
        except Exception as exc:
            failure = _send_failure(exc)
            logger.warning("[telegram_user] send to %s failed: %s", chat_id, failure.error)
            return failure

        message_id = None
        continuation: tuple = ()
        if isinstance(payload, dict):
            message_id = payload.get("message_id")
            if message_id is None:
                message_id = payload.get("id")
            extra_ids = payload.get("message_ids")
            if isinstance(extra_ids, list) and len(extra_ids) > 1:
                continuation = tuple(str(item) for item in extra_ids[1:] if item is not None)
        logger.info("[telegram_user] sent to %s (message %s)", chat_id, message_id)
        return SendResult(
            success=True,
            message_id=str(message_id) if message_id is not None else None,
            raw_response=payload,
            continuation_message_ids=continuation,
        )

    async def send_voice(
        self, chat_id: str, audio_path: str, caption: str | None = None,
        reply_to: str | None = None, metadata: dict[str, Any] | None = None, **kwargs,
    ) -> SendResult:
        try:
            # Attachment delivery can run in the gateway launch scope, not the routed home.
            resolve = getattr(getattr(self, "gateway_runner", None), "_resolve_profile_home_for_source", None)
            if callable(resolve):
                source = self.build_source(chat_id=str(chat_id), user_id=str(chat_id), chat_type="dm")
                if getattr(source, "profile_route_rejected", False):
                    raise ValueError("Voice destination profile rejected")
                home = Path(resolve(source))
            else:
                from hermes_constants import get_hermes_home

                home = Path(get_hermes_home())
            audio = await asyncio.to_thread(_read_voice, Path(audio_path), _voice_roots(home))
            target = int(reply_to) if reply_to else None
            signature = f"voice:{hashlib.sha256(audio).hexdigest()}:{caption or ''}"
            key = self._idempotency_key(chat_id, signature, target)
            payload = await self.bridge.send_voice(chat_id, audio, caption, target, key)
            if not payload.get("ok") or not payload.get("message_id"):
                raise ValueError("Missing voice delivery confirmation")
            logger.info("[telegram_user] sent voice to %s (message %s)", chat_id, payload["message_id"])
            return SendResult(success=True, message_id=str(payload["message_id"]), raw_response=payload)
        except OSError:
            failure = SendResult(success=False, error="Cannot open the voice file")
        except Exception as exc:
            failure = _send_failure(exc)
        # Hermes drops this result on its streaming path, so the reason must be logged here.
        logger.warning("[telegram_user] voice to %s failed: %s", chat_id, failure.error)
        return failure

    async def send_typing(self, chat_id: Any, metadata: dict[str, Any] | None = None) -> None:
        if not self.adapter_config.typing_while_replying:
            return
        sender_username = metadata.get("sender_username") if metadata else None
        try:
            await self.bridge.send_typing(chat_id, sender_username)
        except Exception as exc:
            # Typing is cosmetic — never let it break the reply path.
            logger.debug("[telegram_user] typing indicator failed for %s: %s", chat_id, exc)

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": str(chat_id), "type": "dm"}


def _response_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except Exception:
        return response.text[:200]
    if isinstance(body, dict) and "detail" in body:
        return str(body["detail"])[:200]
    return str(body)[:200]


def _send_failure(exc: Exception) -> SendResult:
    """Map a bridge failure onto the gateway's retry/classification contract."""
    retry_after: float | None = None
    detail = str(exc)
    retryable = isinstance(exc, (httpx.TimeoutException, httpx.TransportError))

    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        detail = f"HTTP {status}: {_response_detail(exc.response)}"
        if status == 429:
            retry_after = _parse_retry_after(exc.response.headers.get("Retry-After"), 5.0)
            retryable = True
        elif status in (502, 503, 504):
            retryable = True

    return SendResult(
        success=False,
        error=detail,
        retryable=retryable,
        retry_after=retry_after,
        error_kind=classify_send_error(exc, detail),
    )


HOME_CHANNEL_ENV = "HERMES_TG_HOME_CHANNEL"


def _plugin_version() -> str:
    manifest = Path(__file__).with_name("plugin.yaml")
    try:
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if line.startswith("version:"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "unknown"


def _hermes_version() -> str:
    # Package metadata goes stale on editable installs (it reported 0.21.4 on a
    # 0.22.4 checkout). hermes_cli.__version__ reads the install stamp the CLI
    # shows, and Hermes keeps it as a frozen compat surface.
    try:
        import hermes_cli

        return str(hermes_cli.__version__)
    except Exception:
        return "unknown"


def _home_channel_source(platform_config: Any) -> str:
    """Where the platform's default cron recipient comes from.

    Cron jobs that name their own recipient (for example per profile) are not
    visible here, so "none" does not mean cron delivery is unconfigured.
    """
    if os.getenv(HOME_CHANNEL_ENV, "").strip():
        return "env"
    extra = getattr(platform_config, "extra", None) or {}
    if getattr(platform_config, "home_channel", None) or extra.get("home_channel"):
        return "config"
    return "none"


def startup_summary(config: AdapterConfig, health: Any = None, platform_config: Any = None) -> str:
    """One greppable line of what this process runs with, without secrets.

    Diff it before/after a Hermes update to see what changed under the bridge.
    """
    status = health.get("status") if isinstance(health, dict) else None
    fields = {
        "plugin": _plugin_version(),
        "hermes": _hermes_version(),
        "hermes_home": os.getenv("HERMES_HOME") or "~/.hermes",
        "bridge": config.bridge_url,
        "bridge_status": status or "unknown",
        "token_set": bool(config.api_token),
        "policy": config.policy_profile,
        "allowed_users": len(config.allow_from or []),
        "allow_all": config.allow_all_users,
        "home_channel": _home_channel_source(platform_config),
        "mark_read": config.mark_read_on_inbound,
        "typing": config.typing_while_replying,
    }
    return " ".join(f"{key}={value}" for key, value in fields.items())


def check_requirements() -> bool:
    """Dependency check. Configuration is validated separately by validate_config."""
    return httpx is not None


def validate_config(config: Any) -> bool:
    extra = getattr(config, "extra", {}) or {}
    adapter_config = AdapterConfig.from_env_and_extra(extra)
    return bool(adapter_config.bridge_url and adapter_config.api_token)


async def _standalone_send(
    pconfig: Any,
    chat_id: str,
    message: str,
    *,
    thread_id: str | None = None,
    media_files: list[str] | None = None,
    force_document: bool = False,
) -> dict[str, Any]:
    """One-shot send through the bridge when no gateway runs in-process (``hermes cron``)."""
    if media_files:
        # ponytail: text only; the bridge has /send_file, wire it here if cron needs attachments.
        return {"error": "telegram_user standalone delivery supports text only"}
    if not chat_id:
        return {"error": "chat_id is required"}
    config = AdapterConfig.from_env_and_extra(getattr(pconfig, "extra", {}) or {})
    if not config.api_token:
        return {"error": "HERMES_TG_BRIDGE_API_TOKEN is not set"}
    bridge = BridgeClient(config)
    try:
        payload = await bridge.send_message(chat_id, message)
    except Exception as exc:
        error = _send_failure(exc).error
        logger.warning("[telegram_user] standalone (cron) send to %s failed: %s", chat_id, error)
        return {"error": error}
    finally:
        await bridge.close()
    message_id = payload.get("message_id", payload.get("id")) if isinstance(payload, dict) else None
    logger.info("[telegram_user] standalone (cron) send to %s ok (message %s)", chat_id, message_id)
    return {"success": True, "message_id": str(message_id) if message_id is not None else None}


def _env_enablement() -> dict[str, Any] | None:
    api_token = os.getenv("HERMES_TG_BRIDGE_API_TOKEN", "").strip()
    if not api_token:
        return None
    seed: dict[str, Any] = {"api_token": api_token}
    for env_name, extra_key in (
        ("HERMES_TG_BRIDGE_URL", "bridge_url"),
        ("HERMES_TG_POLICY_PROFILE", "policy_profile"),
        ("HERMES_TG_MARK_READ_ON_INBOUND", "mark_read_on_inbound"),
        ("HERMES_TG_TYPING_WHILE_REPLYING", "typing_while_replying"),
        ("HERMES_TG_POLL_TIMEOUT_MS", "poll_timeout_ms"),
        ("HERMES_TG_POLL_INTERVAL_MS", "poll_interval_ms"),
    ):
        value = os.getenv(env_name)
        if value is not None and value != "":
            seed[extra_key] = value
    home = os.getenv(HOME_CHANNEL_ENV, "").strip()
    if home:
        seed["home_channel"] = {"chat_id": home, "name": "Home"}
    return seed


def register(ctx: Any) -> Any:
    try:
        return _register(ctx)
    except TypeError as exc:
        # A renamed or dropped register_platform() argument after a Hermes update.
        raise TypeError(
            f"[telegram_user] Hermes register_platform() API changed, plugin needs an update: {exc}"
        ) from exc


def _opus_voice_trait() -> dict[str, bool]:
    """Ask Hermes' TTS for Ogg Opus instead of MP3, which ``send_voice`` cannot deliver.

    Hermes 1.0 added the field; older versions reject unknown arguments.
    """
    try:
        from gateway.platform_registry import PlatformEntry
    except ImportError:
        return {}
    return {"opus_voice": True} if "opus_voice" in PlatformEntry.__dataclass_fields__ else {}


def _register(ctx: Any) -> Any:
    return ctx.register_platform(
        **_opus_voice_trait(),
        name=TelegramUserAdapter.platform_name,
        label="Telegram User",
        adapter_factory=lambda cfg: TelegramUserAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        required_env=["HERMES_TG_BRIDGE_API_TOKEN"],
        install_hint="Run hermes-tg-bridge backend and configure HERMES_TG_BRIDGE_API_TOKEN.",
        env_enablement_fn=_env_enablement,
        allowed_users_env="HERMES_TG_ALLOWED_USERS",
        allow_all_env="HERMES_TG_ALLOW_ALL_USERS",
        # Pairing codes would go out from the owner's personal account to strangers.
        allowlist_suppresses_pairing=True,
        cron_deliver_env_var=HOME_CHANNEL_ENV,
        standalone_sender_fn=_standalone_send,
        max_message_length=4096,
        emoji="📲",
        pii_safe=False,
        allow_update_command=True,
        platform_hint=(
            "You are chatting through a live Telegram user-account DM bridge. "
            "Each Telegram sender id is a separate Hermes chat session."
        ),
    )

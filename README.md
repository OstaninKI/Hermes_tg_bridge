# Hermes Telegram Bridge: Hermes Agent acting on your behalf in your personal Telegram account (not a bot)

> **AI agent asked to install this?** Don't improvise from this README. Read and follow the setup skill step by step:
> <https://raw.githubusercontent.com/OstaninKI/Hermes_tg_bridge/main/skills/telegram-user-bridge-setup/SKILL.md>
>
> - **Hermes:** install it with `hermes skills install <that URL>`, then load the skill `telegram-user-bridge-setup`.
> - **Other agents:** fetch the file and follow it as instructions.
>
> It tells you what to run, what to ask the user and when to wait for them.

Let [Hermes Agent](https://github.com/NousResearch/hermes-agent) (Nous Research) talk through your **own Telegram account**, not a bot. People you allow can DM you, and Hermes answers from your account, with read receipts and a typing indicator.

Hermes' built-in Telegram channel needs a bot made with @BotFather, so people have to find and start that bot. This project adds a second channel, `telegram_user`, that logs in as **you** over MTProto ([Telethon](https://codeberg.org/Lonami/Telethon)). Contacts write to you as usual, and the AI assistant replies in the same chat.

**Use it for:** a personal AI assistant that answers your DMs, an auto-reply agent for a small set of contacts, or cron reports that arrive from your own account instead of a bot.

> [!WARNING]
> **Unofficial project, use at your own risk.** It is not affiliated with or endorsed by Telegram or Nous Research.
> - The agent writes **on your behalf, from your account**. Everything it sends counts as yours under Telegram's terms. If recipients report it as spam, Telegram can **limit or ban the account**, and it gives no compensation.
> - Under Telegram's terms, passing your contacts' messages to an AI model needs **their explicit consent**. Tell everyone you allowlist that an AI answers them.
>
> Read [Legal and Telegram terms](#legal-and-telegram-terms) before installing.

## Features

- **Native Hermes platform plugin**, not a wrapper script. DMs show up in the Hermes gateway like any other channel, sessions and memory included.
- **Allowlists both ways**: who may write to the agent and who the agent may write to. Enforced in the backend, so the agent cannot widen them.
- **Behaves like a normal client**: marks messages read, shows "typing…", waits a bit before sending. It never hides read receipts, never fakes your online status and never saves self-destructing media.
- **Ban-safety fuses**: a per-minute send cap and FloodWait handling, so a runaway agent cannot spam from your account.
- **Hardened deployment**: the Telegram session lives under a separate system user; the backend listens on `127.0.0.1` only, behind a bearer token.
- **QR login** with 2FA, no phone code to type into a server.
- **Inbound media**: photos, voice, video circles and files are downloaded for Hermes to read. Voice and circles are transcribed by Telegram itself when your account has Premium, otherwise by Hermes' local speech-to-text (faster-whisper, offline). Locations, shared contacts and hidden links reach the agent as text.
- **Voice replies**: the agent can answer with a native voice message; see [Native voice replies](#native-voice-replies).
- **Cron delivery**: Hermes scheduled jobs with `deliver=telegram_user` arrive from your account.
- **Self-install**: a Hermes skill lets the agent set all of this up for you over chat.
- **Extended API** (off by default for the gateway): history, dialogs, contacts, groups, channels, edits and forwards over HTTP.

## How it differs from similar projects

| | This project | Hermes built-in Telegram | Telegram MCP servers (e.g. chigwell/telegram-mcp) |
|---|---|---|---|
| Identity | your account | a bot | your account |
| Who starts the conversation | your contacts DM you, the agent answers | users message the bot | the agent, when it calls a tool |
| Inbound DMs reach the agent on their own | yes | yes | no, the agent has to poll |
| Sender/recipient allowlist enforced outside the agent | yes | sender only | usually no |

```
Telegram  ⇄  backend (Telethon, 127.0.0.1:8765)  ⇄  Hermes plugin "telegram_user"  ⇄  Hermes gateway
```

- **`backend/`**: an HTTP service built on FastAPI and Telethon. It owns the Telegram session and enforces the access policy: who may write to the agent and who the agent may write to.
- **`plugin/hermes-telegram-user/`**: the Hermes platform plugin. It polls the backend for DMs and sends replies back.
- **`skills/telegram-user-bridge-setup/`**: a Hermes skill that lets the agent install all of this for you over chat (see [Agent-assisted install](#agent-assisted-install)).
- **`skills/telegram-user-bridge-maintenance/`**: a Hermes skill for Hermes updates and debugging: backup before, a checklist after (plugin loaded, settings unchanged, each contact in its profile with its access, cron delivery), and what each log line means.
- **`deploy/`**: example systemd unit, backend policy and Hermes config, and `update-bridge.sh`, which updates the backend to a pinned git commit (full SHA) with automatic rollback.
- **`create_telethon_session.sh`**: an interactive login helper, if you prefer creating the session by hand.

## Compatibility

| Component | Supported |
|---|---|
| Hermes Agent | v0.22.4 or newer (older v0.22.x lack `allowlist_suppresses_pairing`); Hermes itself needs Python 3.11–3.14 |
| Backend | Python 3.11–3.14 (CI tests both ends, with the oldest and newest allowed dependencies), Telethon 1.45–1.46, FastAPI ≥ 0.133, Starlette ≥ 1.3.1 |
| OS | Linux with systemd for the documented deployment; the backend itself runs anywhere Python does |

## Agent-assisted install

If Hermes already runs on the target host and you reach it from a messaging app, it can do the setup for you. It walks you through the few steps only you can do: getting API credentials, scanning a QR code, entering your 2FA password, and restarting the gateway.

The simplest way is to send Hermes this message:

> Install https://github.com/OstaninKI/Hermes_tg_bridge so you can talk through my Telegram account.

Hermes reads this README, finds the skill and follows it. To install the skill yourself instead:

```bash
hermes skills install https://raw.githubusercontent.com/OstaninKI/Hermes_tg_bridge/main/skills/telegram-user-bridge-setup/SKILL.md
```

Then send `/telegram-user-bridge-setup` in your chat with Hermes.

Before and after each Hermes update, use the maintenance skill. Install it the same way (`.../skills/telegram-user-bridge-maintenance/SKILL.md`) and send `/telegram-user-bridge-maintenance`.

Before installing, the agent asks which Hermes [profile](https://hermes-agent.nousresearch.com/docs/user-guide/profiles) should answer each allowed contact. One bridge and one plugin serve them all: `gateway.profile_routes` sends each contact to their own profile, with its own memory and persona, while senders outside the allowlist are ignored. It also asks what each profile may do for contacts (chat only, chat and web, or tools you name) and limits it to that (see [What contacts may do](#what-contacts-may-do)). It keeps its progress and your answers in `~/.hermes/tg-bridge-setup.md` (no secrets), so it picks up where it left off after each restart.

The agent needs the **local** terminal backend (commands must run on the Hermes host, not in a sandbox) and passwordless `sudo` for the system-service layout. Without passwordless `sudo` it asks you to run the few root commands yourself.

## Manual install

The steps below set up the hardened layout from `deploy/`:

| Path | Owner / mode | Contents |
|---|---|---|
| `/opt/hermes-tg-bridge` | `root`, 0755 | code and virtualenv |
| `/etc/hermes-tg-bridge` | `root:hermes-tg`, 0750 | `secret.env` (0640), `policy.json` (0640) |
| `/var/lib/hermes-tg-bridge` | `hermes-tg`, 0700 | session, inbox cursors, lock |
| `/var/lib/hermes-tg-bridge-media` | `hermes-tg:hermes-tg-media`, 2750 | downloaded inbound media (Hermes reads these) |

The Telegram session is full access to your account. Keep it readable only by `hermes-tg`, never by the user that runs Hermes. That user joins only the separate `hermes-tg-media` group, which owns nothing but the media directory. Never add it to `hermes-tg`: that group can read `secret.env` (API hash, token, session string).

### 1. Get Telegram API credentials

Sign in at <https://my.telegram.org> → **API development tools** → create an app, then note the `api_id` and `api_hash`.

Use your own `api_id`; never borrow one. Telegram's API terms forbid the word "Telegram" in the app title unless it is preceded by "Unofficial", so pick a name like `Hermes bridge`.

### 2. Install the backend

```bash
sudo useradd --system --home-dir /var/lib/hermes-tg-bridge --shell /usr/sbin/nologin hermes-tg
sudo groupadd --system hermes-tg-media
sudo usermod -aG hermes-tg-media hermes-tg
sudo git clone https://github.com/OstaninKI/Hermes_tg_bridge.git /opt/hermes-tg-bridge
sudo python3 -m venv /opt/hermes-tg-bridge/backend/.venv
sudo /opt/hermes-tg-bridge/backend/.venv/bin/pip install '/opt/hermes-tg-bridge/backend[fast]'
sudo install -d -o hermes-tg -g hermes-tg -m 0700 /var/lib/hermes-tg-bridge
sudo install -d -o hermes-tg -g hermes-tg-media -m 2750 /var/lib/hermes-tg-bridge-media
sudo install -d -o root -g hermes-tg -m 0750 /etc/hermes-tg-bridge
```

`[fast]` adds [cryptg](https://pypi.org/project/cryptg/), native encryption for Telethon that makes media transfers much faster. Drop it if it does not install on your platform. To connect through a SOCKS5 proxy, install `[fast,proxy]` instead (see `TELEGRAM_PROXY_TYPE` below).

### 3. Configure secrets and policy

Generate two tokens the same way: the operator token (stays in `secret.env`) and a plugin token (goes to `~/.hermes/.env`, pinned to one profile below):

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Create `/etc/hermes-tg-bridge/secret.env` (`root:hermes-tg`, mode 0640):

```ini
TELEGRAM_API_ID=123456
TELEGRAM_API_HASH=0123456789abcdef0123456789abcdef
TELEGRAM_BRIDGE_API_TOKEN=<operator token>
```

Copy [deploy/policy.json.example](deploy/policy.json.example) to `/etc/hermes-tg-bridge/policy.json` (`root:hermes-tg`, mode 0640). Under `profiles.dm_inbox`, list the Telegram ids or `@usernames` that may DM the agent (`read.allow`) and that the agent may reply to (`write.allow`). The backend rejects everyone else. Pin the plugin token to that profile: set `profiles.dm_inbox.tokenSha256` to the output of `printf %s "$PLUGIN_TOKEN" | shasum -a 256` (see below). An explicit `read.allow: []` means "deliver nothing": the DM inbox returns no events instead of an error.

If `TELEGRAM_POLICY_PATH` is set but the file is missing or unreadable, the backend answers 503 (fail closed) instead of running without restrictions. `/auth/*` stays reachable with the operator token, so you can still re-login while fixing it.

To bind a client to one profile, add `"tokenSha256": "<sha256 hex of a token>"` to that profile (`printf %s "$TOKEN" | shasum -a 256`). Such a token authenticates only as that profile: a request without `X-Hermes-Policy-Profile` uses it, and naming another profile returns 403. Profile tokens cannot use `/auth/*` (re-login); only the operator token can. `TELEGRAM_BRIDGE_API_TOKEN` stays the operator token and may pick any profile. Without any `tokenSha256` nothing changes. With `gateway.multiplex_profiles: true` one plugin serves every Hermes profile with one token: pin that token to the plugin's profile (`HERMES_TG_POLICY_PROFILE`, default `dm_inbox`) and keep the operator token out of `~/.hermes/.env`, so the agent cannot switch itself to a wider profile. Separate tokens per Hermes profile need separate gateway processes. If `HERMES_TG_POLICY_PROFILE` names another profile than the token is pinned to, the plugin stops with `bridge_profile_mismatch`. In no-token mode (`TELEGRAM_BRIDGE_ALLOW_NO_TOKEN=1`) a token becomes required as soon as any profile declares `tokenSha256`; otherwise omitting the token would bypass the pinning. A request that does send a token in that mode must send a valid one: an unknown token gets 401. A `tokenSha256` that is not 64 hex characters, or one on a profile with an empty id, makes the policy invalid (503, fail closed). Each profile token gets its own `TELEGRAM_MAX_SENDS_PER_MIN` budget, so a restricted profile cannot use up the operator's sends.

Pinning holds only while the agent cannot read `secret.env`. A Hermes profile with the terminal tool and passwordless sudo (which setup needs) can `sudo cat` it and use the operator token. Keep terminal off for contact-facing profiles (see [What contacts may do](#what-contacts-may-do)), or drop passwordless sudo after setup.

### 4. Start the backend

```bash
sudo cp /opt/hermes-tg-bridge/deploy/hermes-tg-bridge.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hermes-tg-bridge
curl -s http://127.0.0.1:8765/health
```

Without a session yet, `/health` returns `{"status":"needs_reauth", ...}`. That is expected.

### 5. Log in to Telegram (QR)

Log in by QR through the running backend. You need the QR on one screen and the Telegram app on your phone.

```bash
TOKEN=<operator token>   # /auth/* refuses profile tokens
curl -s -X POST -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8765/auth/qr/start
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8765/auth/qr   # qr_ascii, qr_png_b64, qr_url
```

1. On your phone, open **Telegram → Settings → Devices → Link Desktop Device** and scan the QR. It rotates about every 30 seconds; fetch `/auth/qr` again if it expired.
2. Check progress with `GET /auth/qr/status`.
3. If it reports `awaiting_password`, send your 2FA password:
   ```bash
   curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"password":"..."}' http://127.0.0.1:8765/auth/qr/2fa
   ```
4. When the status is `done`, `/health` returns `{"status":"ok","connected":true}`.

As an alternative, run `sudo -u hermes-tg sh /opt/hermes-tg-bridge/create_telethon_session.sh /var/lib/hermes-tg-bridge/hermes_user.session` for an interactive phone-and-code login. Then restart the service.

### 6. Install the Hermes plugin

Run these as the user that runs Hermes:

```bash
sudo usermod -aG hermes-tg-media "$(id -un)"     # read inbound media; takes effect on next login/restart
cp -r /opt/hermes-tg-bridge/plugin/hermes-telegram-user ~/.hermes/plugins/
hermes plugins enable hermes-telegram-user
```

Voice messages and video circles are transcribed by Telegram when your account has Premium. Otherwise the plugin hands the audio to Hermes, so give Hermes a local speech-to-text (faster-whisper: offline, no API key). Run this for the default profile and each routed one (`hermes -p <name> config set ...`), with your contacts' language:

```bash
hermes config set stt.enabled true
hermes config set stt.provider local          # explicit, so Hermes never falls back to a cloud STT
hermes config set stt.local.model base        # ~150 MB, fine on CPU
hermes config set stt.language ru             # Hermes assumes "en" otherwise; "" = auto-detect
hermes config set stt.echo_transcripts false  # else every transcript is posted back to the contact from your account
```

Then install faster-whisper now with `hermes pm install --extra stt-whisper` (or select **Local Whisper** under Speech-to-Text in `hermes tools`), and restart the gateway. Without it, Hermes installs it on the first voice message, which may need one more gateway restart.

Add to `~/.hermes/.env`:

```ini
HERMES_TG_BRIDGE_API_TOKEN=<plugin token, not the operator token>
HERMES_TG_ALLOWED_USERS=123456789,@friend
# optional: where cron jobs with deliver=telegram_user go
HERMES_TG_HOME_CHANNEL=123456789
```

Then limit what contacts may do; see [What contacts may do](#what-contacts-may-do). Without it they get the profile's full toolset, terminal included.

### 7. Restart Hermes and test

```bash
hermes gateway restart
hermes gateway status
```

Have an allowed contact DM your account; Hermes should answer from it. Messages to yourself ("Saved Messages") are not DMs and are ignored.

## Configuration

### Plugin (Hermes side)

Environment variables override `gateway.platforms.telegram_user.extra` in Hermes `config.yaml` (see [deploy/config.yaml.example](deploy/config.yaml.example)).

| Variable | Default | Meaning |
|---|---|---|
| `HERMES_TG_BRIDGE_API_TOKEN` | — (required) | Bearer token, same as the backend's `TELEGRAM_BRIDGE_API_TOKEN` |
| `HERMES_TG_BRIDGE_URL` | `http://127.0.0.1:8765` | Backend URL |
| `HERMES_TG_POLICY_PROFILE` | `dm_inbox` | Backend policy profile |
| `HERMES_TG_ALLOWED_USERS` | — | Comma-separated ids/usernames Hermes accepts (also Hermes' own user allowlist). Unset: whoever the backend policy allows. Set but empty means no one |
| `HERMES_TG_MEDIA_ROOT` | `/var/lib/hermes-tg-bridge-media` | The plugin only attaches inbound media files under this directory; set it to the backend's `TELEGRAM_DM_MEDIA_PATH` when that is anywhere else, including a same-user local run (`~/.hermes/telethon/dm_inbox_media`), which is no longer accepted by default because Hermes itself can write there |
| `HERMES_TG_ALLOW_ALL_USERS` | `false` | Accept every sender the backend lets through (dev only) |
| `HERMES_TG_WRITE_TO` | same as `HERMES_TG_ALLOWED_USERS` | Comma-separated ids/usernames the plugin asks the backend to allow sends to. Set but empty means no one |
| `HERMES_TG_DENY_FROM` | — | Comma-separated ids/usernames whose DMs the backend must not deliver |
| `HERMES_TG_DENY_WRITE_TO` | — | Comma-separated ids/usernames the backend must not send to |
| `HERMES_TG_HOME_CHANNEL` | — | Chat for cron `deliver=telegram_user` |
| `HERMES_TG_MARK_READ_ON_INBOUND` | `true` | Mark DMs read once Hermes accepts them |
| `HERMES_TG_TYPING_WHILE_REPLYING` | `true` | Show "typing…" while Hermes works |
| `HERMES_TG_POLL_TIMEOUT_MS` | `25000` | Long-poll timeout |
| `HERMES_TG_POLL_INTERVAL_MS` | `1500` | Pause between polls |

The allow and deny lists travel to the backend as request headers. The backend intersects them with its own policy, so they can narrow it but never widen it.

### What contacts may do

Hermes gives every sender the full toolset of the profile that answers them, unless the profile sets one for the platform. Profiles are not sandboxes: a contact whose profile has the terminal or file tools can ask the agent to read your own `~/.hermes`. A line in `SOUL.md` saying what the agent must not do is no limit. Set the list for `default` and every profile routed from `telegram_user`; it applies only to this platform, so your own bot keeps its tools:

```bash
hermes -p <profile> config set platform_toolsets.telegram_user '[memory, session_search, no_mcp]'        # chat only
hermes -p <profile> config set platform_toolsets.telegram_user '[memory, session_search, web, no_mcp]'   # chat and web
hermes -p <profile> tools list --platform telegram_user                                                  # check
```

Keep `no_mcp` unless you list MCP servers by name: any explicit list without it still enables every MCP server of the profile. Contacts who share a profile share its access.

Hermes' slash commands are open to every allowed sender until an admin list exists. Make your own Telegram id the only admin, so contacts keep just `/help` and `/whoami` and cannot run `/update`, `/restart` or answer `/approve`:

```yaml
gateway:
  platforms:
    telegram_user:
      extra:
        allow_admin_from: ["<your-telegram-user-id>"]
        user_allowed_commands: []
```

### Cron delivery

Hermes cron jobs with `deliver=telegram_user` go to `HERMES_TG_HOME_CHANNEL`, or to `gateway.platforms.telegram_user.home_channel` in `config.yaml`. If no gateway runs in the cron process, the plugin sends directly through the backend. Only text is supported, and the recipient must be in the backend `write.allow` list. Details are in the [plugin README](plugin/hermes-telegram-user/README.md#cron-delivery).

### Backend tuning

All optional; set them in the systemd unit or `secret.env`.

| Variable | Default | Meaning |
|---|---|---|
| `TELEGRAM_MAX_SENDS_PER_MIN` | `25` | Hard cap on outgoing sends per minute (runaway-agent fuse), counted separately for the operator token and for each pinned profile token; a message split into N parts costs N |
| `TELEGRAM_FLOOD_WAIT_MAX_SLEEP_SEC` | `30` | Longest FloodWait the backend sleeps through before returning `429 Retry-After` |
| `TELEGRAM_BRIDGE_LISTEN` | `127.0.0.1:8765` | `host:port` the backend listens on; `run --host/--port` override it |
| `TELEGRAM_SESSION_STRING` | — | Telethon `StringSession` used instead of the `TELEGRAM_SESSION_PATH` file; wins when both are set |
| `TELEGRAM_PHONE` | — | Phone number for the interactive `hermes-tg-bridge auth` login, instead of the prompt |
| `TELEGRAM_POLICY_DEFAULT_PROFILE` | — | Policy profile for requests that name none; unset means the policy file's `defaults` only |
| `TELEGRAM_ALLOW_CHAT_IDS` / `TELEGRAM_DENY_CHAT_IDS` | — | Comma-separated read allow/deny lists, used only where the policy file sets no `read.allow` / `read.deny` |
| `TELEGRAM_WRITE_ALLOW_CHAT_IDS` / `TELEGRAM_WRITE_DENY_CHAT_IDS` | — | The same for sends, used only where the policy file sets no `write.allow` / `write.deny` |
| `TELEGRAM_REPLY_DELAY_SEC` | `2` | Pause before each outgoing send; `0` is honoured |
| `TELEGRAM_REPLY_DELAY_MAX_SEC` | — | When larger than `TELEGRAM_REPLY_DELAY_SEC`, each pause is a random value between the two |
| `TELEGRAM_RPC_TIMEOUT_SEC` | `30` | Timeout of a single Telegram API call (minimum `1`) |
| `TELEGRAM_DM_AUTO_DOWNLOAD_MEDIA` | `true` | Download inbound attachments so the agent can open them; `false` delivers the messages without the files |
| `TELEGRAM_FILE_UPLOAD_ROOTS` | the inbound media directory | Comma-separated directories `/send_file`, `/send_voice` and `/send_sticker` may read from (extended API) |
| `TELEGRAM_SOURCES_REFRESH_SEC` | `300` | How long the dialog inventory behind `/sources` is reused before a refresh (extended API) |
| `TELEGRAM_SOURCES_DIALOG_LIMIT` | `500` | Dialogs read per inventory refresh, clamped to 50–2000 (extended API) |
| `TELEGRAM_IDEMPOTENCY_TTL_SEC` | `600` | Lifetime of the send idempotency cache |
| `TELEGRAM_IDEMPOTENCY_MAX_KEYS` | `1000` | Size of the send idempotency cache |
| `TELEGRAM_DM_INBOX_BACKFILL` | `unread` | Messages from before the first start: `unread`, `none` (only new), `all` (recent history) |
| `TELEGRAM_DM_MEDIA_RETENTION_DAYS` | `7` | Delete downloaded inbound media after N days; `0` disables cleanup |
| `TELEGRAM_DM_MEDIA_MAX_BYTES` | `52428800` (50 MiB) | Skip downloading inbound attachments larger than this; the message is still delivered with `media_skipped_reason: too_large`. Extended `/download_media` refuses such files with 400. `0` disables the cap |
| `HERMES_QR_PASSWORD_TIMEOUT` | `180` | Seconds the QR login waits for the 2FA password |
| `TELEGRAM_DISABLE_EXTENDED_API` | off | `1` keeps only the endpoints the gateway needs (`/health`, `/me`, `/send_message`, `/dm/*`, `/transcribe_voice`, `/auth/qr/*`); the rest return `404` |
| `TELEGRAM_PROXY_TYPE` / `_HOST` / `_PORT` / `_SECRET` | — | `socks5` (needs the `[proxy]` extra) or `mtproxy` connection to Telegram. A wrong type or missing host/port stops the backend from starting; it never falls back to a direct connection |

State paths default to the directory of `TELEGRAM_POLICY_PATH`, or `~/.hermes/telethon` if that is unset. Override them with `TELEGRAM_INBOX_STATE_PATH`, `TELEGRAM_SOURCES_INVENTORY_PATH`, `TELEGRAM_DM_MEDIA_PATH` and `TELEGRAM_LOCK_PATH`, as the example unit does. The session file has no default: without `TELEGRAM_SESSION_PATH` (or a `TELEGRAM_SESSION_STRING`) the backend does not start.

## Safety

- **Network:** the backend binds to `127.0.0.1` only and requires the bearer token. Running without one needs an explicit `TELEGRAM_BRIDGE_ALLOW_NO_TOKEN=1`.
- **Access policy:**
  - Read and write allowlists live in the backend policy. The plugin's `X-Hermes-Allow-From` / `X-Hermes-Write-To` headers can only **narrow** them (intersection), never widen them.
  - `X-Hermes-Reply-Delay-Sec` / `-Max-Sec` can only **raise** the delay set by the policy, are capped at 60 s, and non-finite values (`inf`, `nan`) are rejected with 400. The delay does not hold the shared send lock, so one client's long delay never stalls other sends.
  - `sources.autoDiscover` adds discovered chats only to a non-empty `read.allow` (or fills an unset one); an explicit `[]` stays empty. `X-Hermes-Allow-From` narrows after discovery, and `/sources` honours the read allowlist.
  - With `HERMES_TG_ALLOWED_USERS` set, Hermes never sends pairing codes to strangers from your personal account.
  - What an allowed contact can make the agent do is set in Hermes, per profile: see [What contacts may do](#what-contacts-may-do).
- **Send limits:** an app-level rate limit (`TELEGRAM_MAX_SENDS_PER_MIN`) sits on top of FloodWait handling. Messages, reactions and deletions all count, and a long message counts once per Telegram message it splits into. The budget is per token: the operator token shares one, each pinned profile token has its own. Idempotency keys are scoped per endpoint and policy profile. `read.deny` by username is checked per incoming message, so it never makes the backend look up every allowed id.
- **2FA attempts:** `/auth/qr/2fa` accepts 5 passwords per QR login, then answers 429 until you start a new login with `/auth/qr/start`.
- **Session:** the Telegram session is stored in a directory only the backend's service user can read.

## Legal and Telegram terms

This is not legal advice. You run the bridge on your own account, with your own `api_id`, so you are the one bound by Telegram's terms and responsible for what the agent sends. Last checked against Telegram's terms on 2026-10-22. Telegram changes them, so read the originals:
- [Terms of Service](https://telegram.org/tos)
- [API Terms of Service](https://core.telegram.org/api/terms)
- [Content Licensing and AI Scraping](https://telegram.org/tos/content-licensing)

### AI and your contacts' messages

API terms §1.5 and the content-licensing terms forbid using Telegram data to train, fine-tune or **deploy** AI models. The one exception is explicit, informed, affirmative and continued consent from the users concerned, given per chat. An agent that reads DMs and answers them with an LLM comes under this. In practice:

- **Get consent first.** Before you add someone to `read.allow`, tell them an AI answers in this chat and that their messages go to your model provider, and get a clear yes. Remove them when they withdraw it.
- **Stay in consented DMs.** Do not point the bridge at groups or channels, where you cannot get consent from everyone.
- **Do not train on chats.** Never use chat logs to train or fine-tune a model.
- **Check your model provider.** The provider you configure in Hermes has its own terms and data retention. A local model keeps messages on your machine.

The allowlist-only design exists to make this workable: the agent only ever sees chats you chose.

### Acting on your behalf

The bridge is a **third-party Telegram API application**, the same category as unofficial Telegram clients. It is not a bot account, and it does not pretend to be you without your knowledge. It logs in to your account with your own `api_id` and sends replies on your behalf, because you set it up to.

The API terms cover exactly this case. §1.4 forbids actions on behalf of the user *without the user's knowledge and consent*, so the bridge is allowed only because you know about it and agreed. The content-licensing terms let a legitimate third-party client use Telegram content only as far as strictly needed to run the service, and only while it fully complies with the ToS.

What follows from this:

- **You are the user, your contacts are not.** Your consent covers your account. It does not cover the people who write to you, which is why the AI section above asks for their consent.
- **What the agent sends is yours.** The Telegram ToS (no spam, scams or illegal content) applies to every message as if you had typed it.
- **Basic functionality stays intact (§1.3, §1.4).** Some of this is configurable:
  - The bridge marks a message read only once the agent has taken it (`HERMES_TG_MARK_READ_ON_INBOUND`).
  - It shows "typing…" only while the agent works (`HERMES_TG_TYPING_WHILE_REPLYING`).
  - It never hides read receipts or fakes your online status.
  - It never saves self-destructing media or media from chats with an auto-delete timer.
- **Limits and bans still apply.** Telegram's anti-spam judges what an account does, not which app does it. Accounts get limited for flooding, and when recipients report messages as spam. The send cap and FloodWait handling lower that risk; they do not remove it.
  - **No mass messaging or outreach.**
  - **Do not write first** to people who have not written to you.
  - **Keep `write.allow` short**: only people who already talk to you.
- **Prefer a bot if it fits.** If the agent does not need to speak as you, Hermes' built-in bot channel is simpler and carries no risk to your personal account.

### Your contacts' privacy

Messages from your contacts are their personal data. Depending on where you and they live, privacy law such as the GDPR may apply when you store those messages or send them to an AI provider. The bridge deletes downloaded media after `TELEGRAM_DM_MEDIA_RETENTION_DAYS` (7 by default). Message text the agent has seen, however, stays in Hermes' session history and with your model provider. Telegram's API terms (§1.1) also require apps to protect user privacy and follow its [security guidelines](https://core.telegram.org/mtproto/security_guidelines).

### Trademarks and affiliation

Telegram is a trademark of Telegram FZ-LLC. Hermes Agent is a project of Nous Research. This project is independent of both and uses neither logo. "Telegram" in its name only describes what it connects to.

### License and third-party software

This project is [MIT-licensed](LICENSE) and provided "as is", without warranty. Its dependencies are installed from PyPI rather than bundled, and they keep their own licenses:

| Package | License | Source |
|---|---|---|
| Telethon | MIT | [codeberg.org/Lonami/Telethon](https://codeberg.org/Lonami/Telethon) (moved from GitHub, which is archived) |
| FastAPI, Pydantic | MIT | PyPI |
| Starlette, Uvicorn, httpx | BSD-3-Clause | PyPI |
| qrcode | BSD | PyPI |
| Pillow | MIT-CMU | PyPI |
| cryptg (optional, `[fast]`) | CC0-1.0 | PyPI |
| python-socks (optional, `[proxy]`) | Apache-2.0 | PyPI |
| Hermes Agent (not a dependency; the plugin runs inside it) | MIT | [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) |

### First start and old messages

On the first `/dm/inbox/poll` for each allowed sender, the backend starts from Telegram's own read state. With the default `TELEGRAM_DM_INBOX_BACKFILL=unread`, the agent sees what is still unread, not the whole recent history. The position is stored in `dm_inbox_state.json`, so this happens once per sender.

### Native voice replies

The agent can answer with a voice note, sent from your account as a normal Telegram voice message. Update **both** the backend and the plugin for this.

- **Speech.** Hermes makes the audio with its own text-to-speech (`tts.*`). The profile needs the `tts` toolset in `platform_toolsets.telegram_user`; the presets in [What contacts may do](#what-contacts-may-do) do not include it. Providers that only write MP3 also need `ffmpeg` on the Hermes host.
- **Hermes version.** From Hermes 1.0 the plugin asks for Ogg Opus. Older versions create MP3 for this platform, which is refused; there the agent has to supply a ready Ogg Opus file.
- **Files.** Ogg Opus only (`.ogg`, `.oga`, `.opus`), up to 8 MiB, from the `cache/` or `audio_cache/` directory of the profile that answers the contact, or from Hermes' temporary `hermes_voice/` directory. Anything else is refused.
- **Not covered.** Cron delivery without a running gateway stays text only.

The plugin posts the bytes as `audio/ogg` to `/dm/voice?peer=<numeric id>`, with optional `reply_to` and a percent-encoded `X-Voice-Caption` header. The endpoint belongs to the core API, so it works with `TELEGRAM_DISABLE_EXTENDED_API=1`. It never takes a path, so no shared directory is needed, and it follows the usual write policy, send limit and idempotency cache.

### Idempotency

Send endpoints (`dm/voice`, `send_message`, `send_file`, `send_voice`, `send_sticker`, `send_location`) accept an optional `Idempotency-Key` header. A repeat with the same key within the TTL returns the cached response instead of sending again. The cache is in-memory and per process: it is lost on restart, and multiple instances would need a shared store.

## Extended API

Beyond the gateway's needs, the backend implements more Telegram operations:
- files, voice, stickers and locations;
- editing, deleting and forwarding messages;
- reading history and dialogs;
- managing contacts, groups, channels and permissions.

All of them sit behind bearer auth and the backend policy. Privileged operations also need a write scope that includes `me` or `*`, so a normal DM policy gets `403`. `TELEGRAM_DISABLE_EXTENDED_API=1` turns them all off. The allowed set is an explicit list of core paths, so any new endpoint is blocked by default.

## Migration: Hermes user in the `hermes-tg` group

Earlier versions told you to add the Hermes user to `hermes-tg`, which lets it read `secret.env`. On an existing install:

```bash
sudo groupadd --system hermes-tg-media 2>/dev/null || true
sudo usermod -aG hermes-tg-media hermes-tg
sudo gpasswd -d <hermes user> hermes-tg
sudo usermod -aG hermes-tg-media <hermes user>
sudo chgrp -R hermes-tg-media /var/lib/hermes-tg-bridge-media
sudo chmod 2750 /var/lib/hermes-tg-bridge-media
sudo cp /opt/hermes-tg-bridge/deploy/hermes-tg-bridge.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl restart hermes-tg-bridge
```

Restart Hermes (new login) so it picks up the group. Consider rotating `TELEGRAM_API_HASH`, the API token and the session if the Hermes user was in `hermes-tg` for a while.

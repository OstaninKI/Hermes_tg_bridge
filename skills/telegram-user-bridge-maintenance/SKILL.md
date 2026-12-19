---
name: telegram-user-bridge-maintenance
description: "Check and debug hermes-tg-bridge around a Hermes update, or when the Telegram user bridge misbehaves: no replies, a reply from the wrong profile, lost settings, cron results not delivered. Backup before, checklist after, where to look in the logs."
version: 1.2.2
author: OstaninKI
license: MIT
platforms: [linux]
prerequisites:
  commands: [python3, curl, systemctl, journalctl]
metadata:
  hermes:
    tags: [Telegram, Gateway, Plugin, Update, Debug, Maintenance]
---

# Telegram user bridge maintenance

Use this skill **before and after updating Hermes**, and whenever the `telegram_user` channel misbehaves. The install is described by `telegram-user-bridge-setup`; its state file `$HOME/.hermes/tg-bridge-setup.md` lists the contacts, their profiles and the home channel. Read it first.

## What can break, and why

```
Telegram ↔ backend (/opt/hermes-tg-bridge, own venv, systemd) ↔ plugin (in Hermes) → profile_routes → profiles
```

A Hermes update does not touch the backend. It can break the **plugin**: it imports Hermes classes (`gateway.platforms.base`), calls `register_platform()`, and relies on Hermes for routing, allowlists, config and cron delivery. The dangerous failures are quiet ones: the bridge answers, but from the wrong profile, or cron results stop while chats still work.

## Rules

- **Never echo secrets** (bridge token, `api_hash`, anything in `secret.env` or `.env`). Never read the Telegram session file.
- **Never restart the gateway yourself.** The user sends `/restart`.
- **Show, don't fix blindly.** On a failure, show the user the matching log line and what it means (table below). Do not edit plugin code to work around a Hermes API change: that needs a plugin update from the repository.
- Talk to the user in their language.

## Before a Hermes update

1. **Baseline.** Save the last startup line of the plugin and the Hermes version:

   ```bash
   B="$HOME/.hermes/backups/tg-bridge-$(date +%Y%m%d-%H%M)"; mkdir -p "$B"; chmod 700 "$B"
   hermes --version > "$B/hermes-version.txt"
   grep -h "\[telegram_user\] startup" "$HOME/.hermes/logs/"*.log | tail -1 > "$B/startup-line.txt"
   cat "$B/startup-line.txt"
   ```

   No startup line means the plugin is older than this skill: update the plugin first (see [Updating the bridge](#updating-the-bridge)).

2. **Backup state, consistently.** Every profile has its own `state.db`. Copy them with SQLite's backup API (safe while the gateway runs), plus configs:

   ```bash
   cd "$HOME/.hermes" && find . -name state.db -not -path './backups/*' | while read -r db; do
     mkdir -p "$B/$(dirname "$db")"
     python3 -c 'import sqlite3,sys; sqlite3.connect(sys.argv[1]).backup(sqlite3.connect(sys.argv[2]))' "$db" "$B/$db"
   done
   find . \( -name config.yaml -o -name .env \) -not -path './backups/*' -exec cp --parents {} "$B" \;
   chmod -R go-rwx "$B"; ls -R "$B" | head -40
   ```

   Code and state go back **together**: rolling Hermes back after it migrated a database is only safe with these copies.

3. Tell the user the backup path and that they can update now.

## After a Hermes update (or a `/restart`)

Go through all steps, in order. Record each result in a short report for the user.

### 1. Backend alive

```bash
curl -s http://127.0.0.1:8765/health               # {"status":"ok","connected":true}
systemctl is-active hermes-tg-bridge
sudo journalctl -u hermes-tg-bridge -n 30 --no-pager
```

`needs_reauth`: the Telegram session was revoked; run step 6 of the setup skill. The backend does not depend on Hermes, so a failure here is not caused by the update.

### 2. Plugin loaded, same settings

```bash
grep -h "telegram_user" "$HOME/.hermes/logs/"*.log | grep -i "startup\|API changed\|error\|fatal" | tail -10
```

- `API changed, plugin needs an update`: the update renamed or removed something the plugin uses. The plugin refuses to load on purpose. Tell the user; the fix is a plugin update or a Hermes rollback.
- No `startup` line since the restart: the plugin did not start. Check `hermes plugins list` and the gateway log around the restart.
- Compare the new `startup` line with `$B/startup-line.txt` field by field. Any change in `hermes_home`, `token_set`, `allowed_users`, `allow_all`, `home_channel`, `policy`, `mark_read` or `typing`, other than `hermes=`, means Hermes now loads config or `.env` differently. Show the user the diff. `home_channel=none` alone is normal when cron jobs name their own recipients (for example per profile): the plugin cannot see those.
- Also diff the configs: `diff "$B/config.yaml" "$HOME/.hermes/config.yaml"`, especially `gateway.multiplex_profiles`, `gateway.profile_routes`, `platform_toolsets.telegram_user` and `allow_admin_from` (see [Access control](#4-access-control)), `stt.echo_transcripts` (must stay `false`, or voice transcripts go back to contacts from the user's account), `stt.provider` (`local`) and `stt.language` and the settings that control quiet mode and intermediate messages.

### 3. Routing: each contact lands in its profile

"It answered" is not enough. Check **which profile** owns the session.

Use a **unique marker per contact**, and look for it only in each profile's **own session store** (`state.db`), only in messages that the contact sent through `telegram_user`. The filters matter: when you tell the user the marker in this chat, that message lands in your own profile's store too, and an unfiltered search would wrongly blame the routing.

1. Make a marker for each contact you test, for example `M=route-check-$(python3 -c 'import secrets; print(secrets.token_hex(4))')`, and write it down next to the contact and their numeric id (`ID`, from the state file).
2. Ask the user to have that contact send a DM with **only** the marker, nothing else. Wait until the agent has replied.
3. List, per profile, the sessions that hold this message (read-only, prints no message text):

   ```bash
   python3 - "$M" "$ID" <<'EOF'
   import glob, os, sqlite3, sys
   marker, chat_id, home = sys.argv[1], sys.argv[2], os.path.expanduser("~/.hermes")
   query = """
       SELECT DISTINCT s.id, s.profile_name
       FROM messages AS m JOIN sessions AS s ON s.id = m.session_id
       WHERE m.role = 'user' AND m.content = ? AND s.source = 'telegram_user' AND s.chat_id = ?
   """
   dbs = {"default": f"{home}/state.db"}
   dbs.update({p.split("/")[-2]: p for p in glob.glob(f"{home}/profiles/*/state.db")})
   for name, db in sorted(dbs.items()):
       if not os.path.exists(db):
           print(name, "no state.db"); continue
       c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
       try:
           rows = c.execute(query, (marker, chat_id)).fetchall()
       except sqlite3.Error as e:
           print(name, "SCHEMA?", e, [t for (t,) in c.execute("select name from sqlite_master where type='table'")]); continue
       print(name, rows or "none")
   EOF
   ```

Expected: a session **only** in the contact's profile from the state file, with a matching `profile_name`, and `none` everywhere else. Then:
- **Session in another profile, or in `default` for a routed contact:** routing broke. Check that the route still matches (`platform: telegram_user`, `user_id` as a quoted numeric string), and whether Hermes changed the `profile_routes` format in its changelog.
- **`none` everywhere:** this does **not** prove the message was lost. Check that the contact sent exactly the marker, and check the logs below.
- **`SCHEMA?`:** Hermes changed its session store. Do not conclude anything: look at the printed tables, adapt the query to the new schema with the same filters, and tell the user the skill needs an update.

To see what happened on the way, check the logs:

```bash
grep -h "\[telegram_user\] inbound\|\[telegram_user\] sent to\|profile_route" "$HOME/.hermes/logs/"*.log | tail -20
```

Expected: `inbound ('<id>', '<msg>') handed to Hermes`, then `sent to <id>`.

### 4. Access control

```bash
grep -h "\[telegram_user\]" "$HOME/.hermes/logs/"*.log | grep -i "not in allow_from\|pairing" | tail -10
```

- An allowed contact shows `dropping message ... not in allow_from`: the allowlist did not load (compare `allowed_users=` in the startup line).
- Any line about a **pairing code being sent** to a Telegram user: stop and tell the user immediately. Pairing codes must never go out from their personal account (`allowlist_suppresses_pairing`).

**What contacts may do.** For `default` and every profile in the state file:

```bash
for p in default <profiles from the state file>; do
  echo "== $p"; hermes -p "$p" config get platform_toolsets.telegram_user
  hermes -p "$p" tools list --platform telegram_user | grep -F '✓'
done
hermes config get gateway.platforms.telegram_user.extra.allow_admin_from
```

- Each profile must show an explicit list matching the access in the state file, with `no_mcp` unless the user chose MCP servers. An empty or missing value means that profile hands contacts its full toolset, including the terminal: tell the user and apply the access part of the setup skill's step 7.
- `terminal`, `file`, `browser` or `code_execution` enabled for a profile whose access is `chat` or `chat + web`: same.
- No `allow_admin_from`: every contact can run `/update`, `/restart` and `/approve` through the user's account. Apply the slash-command part of step 7.

### 5. Cron delivery

Cron uses a different path than chat. With the user's approval, schedule a one-off test job delivered to `telegram_user` (home channel from the state file) and wait for it. Then:

```bash
grep -h "\[telegram_user\] sent to\|standalone (cron) send" "$HOME/.hermes/logs/"*.log | tail -5
sudo journalctl -u hermes-tg-bridge --since "-15min" --no-pager | grep -i send
```

Nothing at the expected time means cron delivery broke while chats may still work. No home channel configured: skip and say so.

### 6. Databases

```bash
cd "$HOME/.hermes" && find . -name state.db -not -path './backups/*' | while read -r db; do
  printf '%s ' "$db"
  python3 -c 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute("pragma integrity_check").fetchone()[0])' "$db"
done
```

Every profile must print `ok`, and each profile from the state file must still have its own `state.db`.

## Log lines

Hermes logs: `$HOME/.hermes/logs/`. Backend logs: `journalctl -u hermes-tg-bridge`. All plugin lines start with `[telegram_user]`.

| Line | Meaning |
|---|---|
| `startup plugin=… hermes=… hermes_home=… …` | Plugin started; settings it sees, no secrets. Compare across updates. |
| `Hermes gateway API changed, plugin needs an update` | Hermes classes the plugin imports are gone or renamed. Plugin not loaded. |
| `Hermes register_platform() API changed` | Hermes no longer accepts an argument the plugin passes. Plugin not loaded. |
| `bridge health check failed` | Backend down or wrong `HERMES_TG_BRIDGE_URL`. |
| `bridge rejected our token` | `HERMES_TG_BRIDGE_API_TOKEN` in `.env` matches neither the operator token in `secret.env` nor any `tokenSha256` in `policy.json` (since setup 1.6.0 the plugin uses its own pinned token, so `.env` and `secret.env` differ on purpose). |
| `bridge_profile_mismatch` | The plugin token is pinned to another profile than `HERMES_TG_POLICY_PROFILE`. |
| `Policy unavailable` (503 from the backend) | `policy.json` missing, unreadable or invalid, including a `tokenSha256` that is not 64 hex characters or sits on a profile with an empty id. |
| `refusing inbound media outside the media root` | The backend saved media outside `HERMES_TG_MEDIA_ROOT` (default `/var/lib/hermes-tg-bridge-media` only). Set it to the backend's `TELEGRAM_DM_MEDIA_PATH`; a same-user local run needs it for `~/.hermes/telethon/dm_inbox_media`. |
| `inbound (…) handed to Hermes` | Message passed to Hermes. Routing is Hermes' job from here. |
| `sent to <id>` / `send to <id> failed` | Reply or cron result left through the live adapter. |
| `standalone (cron) send …` | Cron delivery when no gateway runs in-process. |
| `dropping message … not in allow_from` | Sender not on the plugin allowlist. |
| `message … failed (attempt n/3)` | Hermes raised while handling it; the traceback follows in the log. |

## Rollback

If the update broke the plugin and no plugin update exists yet: roll Hermes back to the version in `$B/hermes-version.txt` the way it was installed, then restore **all** `state.db` files and configs from `$B` with the gateway stopped (the user stops it, or you prepare the commands for them). Never restore code without the matching state, or state without the matching code.

## Updating the bridge

The privileged part lives in a script in the repository, `deploy/update-bridge.sh`, not in this skill. It deletes nothing: it stops the service, moves the running tree (with its `.venv`) aside as `/opt/hermes-tg-bridge.bak-<stamp>`, installs the new tree with a fresh `.venv`, checks `/health`, and rolls back by itself if any step fails. The Telegram session and state in `/var/lib/hermes-tg-bridge` are not touched.

**1. Pin the commit and show what changes** (no root needed, nothing is replaced yet):

```bash
SHA=$(git ls-remote https://github.com/OstaninKI/Hermes_tg_bridge main | cut -f1); echo "$SHA"
T=$(mktemp -d); git -C "$T" init -q && git -C "$T" fetch -q --depth 1 https://github.com/OstaninKI/Hermes_tg_bridge "$SHA" && git -C "$T" checkout -q --detach FETCH_HEAD
N="$T"; diff -rq --exclude=.venv --exclude=.git --exclude=__pycache__ /opt/hermes-tg-bridge "$N"
```

For a tagged version, resolve the tag to its commit with `git ls-remote` instead of `main`. The script accepts only a full 40-hex commit SHA, never a branch or tag name. Show the user the SHA and the changes, and the full script `"$N/deploy/update-bridge.sh"` if they want to review it. Wait for their OK.

**2. Update the backend** with the script from the **new** code you just showed (root; with `SUDO_NO`, give the user the command to run over SSH):

```bash
sudo sh "$N/deploy/update-bridge.sh" update "$SHA"
```

It prints `UPDATED ...` with the exact rollback command, or `update failed, rolling back` and then `ROLLED_BACK ...`. Write the SHA and the backup path into your reply, because shell variables do not survive a restart.

Manual rollback later, if the new backend misbehaves:

```bash
sudo sh /opt/hermes-tg-bridge/deploy/update-bridge.sh rollback /opt/hermes-tg-bridge.bak-<stamp>
```

If the Hermes user is still in the `hermes-tg` group (older install), run the README section "Migration: Hermes user in the `hermes-tg` group" and re-copy the service file.

**3. Swap the plugin.** The old copy moves to the backups folder, outside `plugins/`, so Hermes does not load it twice:

```bash
P="$HOME/.hermes/plugins/hermes-telegram-user"; PB="$HOME/.hermes/backups/plugin-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$HOME/.hermes/backups" && mv "$P" "$PB" && cp -r /opt/hermes-tg-bridge/plugin/hermes-telegram-user "$P"
hermes plugins doctor hermes-telegram-user
```

Plugin rollback: `mv "$P" "$PB.failed" && mv "$PB" "$P"`, then `/restart`.

Installs from before these settings existed may post voice transcripts back to contacts, or have no speech-to-text when Telegram Premium is unavailable. For the default profile and every routed one, `hermes -p <profile> config get` each of `stt.echo_transcripts` (`false`), `stt.provider` (`local`) and `stt.language` (the contacts' language; Hermes defaults to `en`). Anything missing: apply the speech-to-text block of the setup skill's step 7, faster-whisper install included.

Voice replies need both the new backend and the new plugin: with an old backend the gateway log shows `voice to … failed: HTTP 404`. `Voice file outside …` or `Expected an Ogg Opus voice file` there means Hermes produced an unsupported file: check for Hermes 1.0 or newer and `ffmpeg`.

Installs from before setup skill 1.5.0 give contacts the full toolset and every slash command. Run the "What contacts may do" check in [Access control](#4-access-control); if access is not recorded in the state file, ask the user per profile (setup skill, step 1) before setting it.

**4.** The user sends `/restart`, and you run [After a Hermes update](#after-a-hermes-update-or-a-restart). Once everything passes, tell the user which old copies they can remove themselves after a few days: `/opt/hermes-tg-bridge.bak-*`, `/opt/hermes-tg-bridge.failed-*`, the plugin backup and `$T`.

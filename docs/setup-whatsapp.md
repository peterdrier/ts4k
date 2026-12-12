# WhatsApp Setup

This guide walks through connecting ts4k to your WhatsApp messages.

Unlike Gmail and O365, WhatsApp doesn't have an official API for personal accounts. ts4k connects through [whatsapp-mcp](https://github.com/peterdrier/whatsapp-mcp), which bridges WhatsApp message data from a local SQLite database into an MCP server that ts4k can query.

## Prerequisites

- Python 3.12+ with ts4k installed (`pip install -e .`)
- Go 1.26+ for a native build of the WhatsApp bridge
- Python for the optional stdio fallback
- A WhatsApp account with an active phone

## Architecture

```
ts4k --HTTP MCP--> Go bridge --> SQLite DB
                       ^
                       └-- WhatsApp
```

The Go bridge syncs messages from WhatsApp into a local SQLite database and serves MCP over streamable HTTP at `http://127.0.0.1:18741/mcp`. ts4k talks to it directly — no subprocess, no direct WhatsApp API access, no cloud services, everything local.

The bridge also still runs a separate Python MCP server (`whatsapp-mcp-server/`) that speaks stdio and reads the same database. ts4k no longer uses it by default, but it remains the [rollback path](#rollback-to-the-stdio-server).

## Step 1: Clone the WhatsApp MCP Server

```bash
git clone https://github.com/peterdrier/whatsapp-mcp.git
cd whatsapp-mcp
```

> Use [the fork](https://github.com/peterdrier/whatsapp-mcp) — it includes fixes and improvements over the upstream repo.

## Step 2: Set Up the Go Bridge

The Go bridge connects to WhatsApp and syncs messages into a SQLite database.

```bash
cd whatsapp-bridge
go build -o whatsapp-bridge .
./whatsapp-bridge
```

On first run, it displays a QR code in the terminal. Scan it with your phone:

1. Open WhatsApp on your phone
2. Go to **Settings > Linked Devices > Link a Device**
3. Scan the QR code

The bridge syncs messages into `whatsapp-bridge/store/messages.db`. Keep it running to keep the database current.

## Step 3: Verify the Database Exists

Run the following checks from `whatsapp-mcp/whatsapp-bridge`.

Make sure the SQLite database was created by the bridge:

```bash
ls store/messages.db
```

The file can remain readable after a disconnect. Check the session and archive separately.

```bash
./whatsapp-bridge --healthcheck
sqlite3 store/messages.db "SELECT COUNT(*) FROM messages;"
```

## Step 4: Find the Bridge Key

On first run the bridge creates a shared secret at `whatsapp-bridge/store/api_token`. ts4k uses it to sign requests locally.

```bash
ls -l store/api_token
```

## Step 5: Register the Source

```bash
ts4k src add w whatsapp bridge_token_file=/path/to/whatsapp-mcp/whatsapp-bridge/store/api_token
```

`bridge_url` defaults to `http://127.0.0.1:18741/mcp`. Set it only if the bridge listens elsewhere:

```bash
ts4k src add w whatsapp \
  bridge_url=http://127.0.0.1:18741/mcp \
  bridge_token_file=/path/to/whatsapp-bridge/store/api_token
```

If ts4k runs on a different machine from the bridge, copy the key to a file on that machine and point `bridge_token_file` at it, or export `WHATSAPP_API_TOKEN` in that environment:

```bash
# on the ts4k host
install -m 600 /dev/null ~/.config/ts4k/wa_api_token
# paste the key into it, then:
ts4k src add w whatsapp bridge_token_file=~/.config/ts4k/wa_api_token
```

Prefer either of those over `bridge_token=<key>` on the command line: an argument lands in shell history and is visible in process listings, and this key grants read access to the whole archive wherever the bridge is reachable. `bridge_token` still works for throwaway setups, and ts4k redacts it from `src add` / `src list` output, but neither of those helps once it is in `~/.bash_history`.

Note that the bridge binds loopback only — reaching it from another host needs a tunnel, not a config change here.

Verify it's registered:

```bash
ts4k src list
ts4k auth --check          # reports whether the bridge key resolves
```

## Step 6: Verify It Works

```bash
ts4k status
ts4k wn daily --source w -n 50
```

Repeat the same command until the backlog is clear. The first call for a new key covers seven days. The newest messages appear first. While older messages remain, ts4k remembers which chat and message IDs it already displayed. Once caught up, it retains only the IDs at the newest second. This lets two messages share a timestamp without one hiding the other. A disconnected or failed poll leaves the WhatsApp position unchanged. Archived messages remain available through the running bridge.

Use the listing key with short refs, for example `ts4k get -k daily 3`. Full message references have the form `w:<chat_jid>/<message_id>`. The original chat ID distinguishes unrelated messages that share an ID, including in media and reply lookups. Older message-only IDs still work when unambiguous. For a historical review without moving a poll position, use `ts4k list -s w --since 14d -n 200`.

For `get --media`, ts4k needs filesystem access to the bridge store. It maps the Docker path `/app/store` to the host directory containing `store/api_token`. If the token is elsewhere, configure `bridge_store=/path/to/whatsapp-bridge/store` on the source. Only files within the requested chat's media or thumbnail directory are accepted.

## Authentication

There is no OAuth, no cloud credential, and no login flow. Two separate things authenticate:

- **WhatsApp → bridge**: the QR pairing from Step 2. Lives in the bridge, done once.
- **ts4k → bridge**: challenge-response over the shared key. Each request goes out unsigned, the bridge answers `401` with a single-use nonce, and ts4k re-sends an HMAC over the method, path, nonce and body — over a fresh connection. Nothing replayable is ever sent, so capturing a request buys an attacker only that one request.

## Sending

Run `ts4k send -s w --reply-to 3 -k daily --check` to check the destination, verified outgoing count and source permission. This works on a read-only source, accepts no body and sends nothing.

Off by default. An agent that reads messages and can send can be steered by an incoming message into exfiltrating the archive, so the bridge keeps send off its MCP surface and ts4k keeps it CLI-only (no MCP tool). To enable, re-add the source with `level=send`:

```bash
ts4k src add w whatsapp bridge_token_file=/path/to/api_token level=send
ts4k send -s w --to 34600123456 --body "On my way"     # or --to <jid>, or --reply-to REF
```

Guardrails, enforced in the adapter and failing closed:

- **Text only** — no media; a media path would be a bridge filesystem path, i.e. an exfil route.
- **🤖 prefix** — every message starts with "🤖 " (not doubled if already there).
- **Allowlist** — Direct chats need five distinct outgoing message IDs. The signed `GET /api/direct-history` endpoint counts the addressed chat and a partner only when WhatsApp verifies a unique link in both directions. The original destination stays unchanged. Groups, broadcasts, status and newsletters are excluded. Names or matching digits cannot establish an identity. An older bridge missing this endpoint cannot authorize a send.
- **HTTP transport only** — sends over the bridge's authenticated `POST /api/send`.

## Rollback to the stdio server

The Python MCP server (`whatsapp-mcp-server/`) still exists and still reads the same database. To point ts4k back at it:

```bash
ts4k src add w whatsapp transport=stdio \
  mcp_cwd=/path/to/whatsapp-mcp/whatsapp-mcp-server \
  server_command="uv run main.py"
```

This re-adds the source with `transport=stdio`, which makes ts4k spawn the Python server as a subprocess again. `bridge_url` and the key are ignored in that mode. Switch back with `ts4k src add w whatsapp bridge_token_file=...` (no `transport` key, or `transport=http`).

Install its dependencies first if you have not run it before:

```bash
cd ../whatsapp-mcp-server && uv sync   # from bridge/; use the repo root otherwise
```

## Keeping Messages Current

On the default HTTP transport the bridge **is** the MCP endpoint, so it has to be running for every query — not just to receive new messages. With it stopped, ts4k gets connection-refused rather than stale-but-usable results. Run it as a systemd service (Linux) or a startup task.

```bash
cd whatsapp-bridge && ./whatsapp-bridge
```

Only the [stdio rollback](#rollback-to-the-stdio-server) can read the database while the bridge is down: there the Python server opens the SQLite file itself, so queries return whatever was last synced.

## Caching Note

WhatsApp messages come from a local database, so they're already fast to query. ts4k does **not** cache WhatsApp messages (caching is reserved for network-heavy sources like Gmail and O365). This means WhatsApp queries always read live from the bridge, which reads the SQLite database — there is no ts4k-side copy to go stale, and equally nothing to answer from while the bridge is stopped.

## Troubleshooting

**"Connection refused"**
Check the bridge process and `bridge_url`. Start the service and run `ts4k status`. An HTTP 401 challenge from the port by itself only shows that the listener responds.

**HTTP 401 from the bridge**
ts4k has no key, or the wrong one. `ts4k auth --check` says whether one resolves at all; if it does, confirm `bridge_token_file` points at the `store/api_token` of the bridge you are actually talking to. The key is regenerated if that file is deleted, which invalidates every client holding the old one.

**"No messages found"**
Check the session with `ts4k status`, then check the archive from the repository root with `sqlite3 whatsapp-bridge/store/messages.db "SELECT COUNT(*) FROM messages;"`.

**QR code expired**
The QR code is valid for about 60 seconds. Run the bridge again to get a new one.

**"Linked device removed"**
WhatsApp occasionally unlinks inactive devices. Run the bridge again and re-scan the QR code.

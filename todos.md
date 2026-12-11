# ts4k — Open Work
Last synced: 2026-12-11 (v0.2.2)

## P1 — Bugs / Reliability

- [x] ~~**Google tokens destroyed by headless re-auth / adapter scope clobber**~~ — Fixed (PR #52): re-auth no longer deletes the old token before the flow succeeds; gmail/gcal adapters request the per-email scope union (`union_scopes_for_email`); refresh keeps the stored scope set instead of narrowing the token record; under-granted scopes (Workspace policy / app registration) reported explicitly in `ts4k auth`, `--check`, and `status`. (v0.2.0)
- [x] ~~**whatsnew watermark skips unread messages**~~ [#23](https://github.com/peterdrier/ts4k/issues/23) — Fixed: per-source watermark direction. (v0.1.20)
- [x] ~~**O365 bodyPreview cached as full body**~~ [#24](https://github.com/peterdrier/ts4k/issues/24) — Fixed: `_size` falls back to snippet when body absent; bodyPreview no longer cached as full body. (v0.1.20)
- [x] ~~**count applied before filters under-fills results**~~ [#25](https://github.com/peterdrier/ts4k/issues/25) — Fixed: filter before count slice. (v0.1.20)
- [x] ~~**mcp 2.0.0 breaks fresh installs**~~ — mcp 2.0.0 removed `mcp.server.fastmcp`; pinned `mcp>=1.0,<2` (5fe10ac). Migration to mcp 2.x API deliberately deferred — MCP server mode has no active consumers.
- [x] ~~**Unread flag in list/whatsnew output**~~ [#27](https://github.com/peterdrier/ts4k/issues/27) — `unread` from Gmail labelIds / Graph isRead; `*` marker column in pipe output. (v0.1.21, PR #29)
- [x] ~~**Jules/Bolt PR backlog**~~ — 16 duplicate daily perf PRs triaged: #45 merged (regex pre-compilation in normalize.py), rest closed. Bolt's daily task on jules.google.com may need retargeting/disabling.
- [x] ~~**`status` reports false [ok] for expired tokens**~~ [#21](https://github.com/peterdrier/ts4k/issues/21) — Fixed: unified `ts4k auth [target]` command, token health validation with scope checking, `[ok]`/`[auth]`/`[error]`/`[na]` tags in status output. (v0.1.18)
- [x] ~~**Deploy plan drift**~~ — deploy-plan.md updated: connector table reflects direct APIs for Gmail/O365, submodule scope reduced, s6 justification revised. Intentions doc created at `docs/intentions.md`. (codex-issues #3)
- [x] ~~**Secrets handling unresolved**~~ — mounted secret files (`*_FILE`), token files written 0600 atomically. (codex-issues #4)
- [x] ~~**CLI help cleanup**~~ [#4](https://github.com/peterdrier/ts4k/issues/4) — `-h` deduplicated with `aliases=`; cross-references `help`; auth errors link to setup docs; first-run `help` shows quick setup guide.
- [x] ~~**src add breaks WhatsApp**~~ [#6](https://github.com/peterdrier/ts4k/issues/6) — `server_command` auto-split on spaces in CLI; coerced from string in adapter; help updated with examples and o365 keys.
- [x] ~~**Usage log improvements**~~ [#10](https://github.com/peterdrier/ts4k/issues/10) — All 10 items addressed: relative `--since`, empty results, `0b` size, non-interactive auth, wrong syntax errors, WhatsApp JID→name fallback, stderr→stdout for command results, thread from message ID via cache, common mistakes in help, filter discoverability via skill/llm-help.

## P1.5 — Bugs / Normalization

- [x] **WhatsApp 1-on-1 chat: wrong `from` field** (fixed 2026-12 sprint from bridge source; not live-verified) — Private chats show an unrelated label (e.g. "Anker technology") in `from` instead of the contact name. Sender ends up in `subject`. Likely a WhatsApp adapter normalization bug — group vs 1-on-1 detection issue.
- [x] **WhatsApp group system notifications swap sender/chat** (adapter mapping hardened 2026-12 sprint; not live-verified) [#11](https://github.com/peterdrier/ts4k/issues/11) — "Group members have changed" notifications show group name in FROM and member in SUBJECT (reversed). Either filter out membership-change notifications or fix the mapping.
- [x] ~~**Gmail 429 on listings**~~ [#12](https://github.com/peterdrier/ts4k/issues/12) — Fixed: chunked batch fetch (groups of 25), cache check before API calls, 429 retry.
- [x] ~~**O365 search returns 400 + no sender filtering**~~ [#15](https://github.com/peterdrier/ts4k/issues/15) — Search/flags had landed in v0.1.16–0.1.19; PR #50 fixed the live-verified gaps: sender-filter oldest-first ordering, query+sender 400 (KQL fold), whatsnew nextLink pagination past 200, single-source watermark-skip hole from #23, cal-adapter count TypeError. Overview drill-down superseded by `list --from/--domain`.

## P2 — Token Optimization / UX (GitHub Issues)

- [x] ~~**Skill text: unified whatsnew guidance**~~ [#14](https://github.com/peterdrier/ts4k/issues/14) — Fixed: whatsnew shows all-sources-by-default, `--source` as optional filter.
- [x] ~~**Skill text: prevent piped workarounds**~~ [#13](https://github.com/peterdrier/ts4k/issues/13) — Fixed: anti-piping guidance with correct alternatives.
- [ ] **Thread-level operations mode** [#20](https://github.com/peterdrier/ts4k/issues/20) — Gmail thread-based manage+listings. `manage archive <ref> --thread` archives entire thread. Thread-collapsed listings (one row per thread with participants, count, date range). Major token savings for multi-message threads. O365 `manage --thread` done via Graph `$batch` (2026-12 sprint, mock-tested only).
- [ ] **Skill output: agents check --help too often** [#16](https://github.com/peterdrier/ts4k/issues/16) — Agents call `--help` 4x/session. Skill output needs compact cheat sheet with `get` syntax examples. Clarify argument order.
- [ ] **Document known-empty/noisy inboxes** [#17](https://github.com/peterdrier/ts4k/issues/17) — Agents waste calls widening date ranges on empty/low-traffic inboxes. Add inbox metadata to `skill` output or `ts4k sources` command showing activity level, noise patterns, recommended date ranges.
- [ ] **Setup doc deep links** [#5](https://github.com/peterdrier/ts4k/issues/5) — Add direct console/portal URLs to Gmail/O365 setup docs so users don't have to navigate by menu path. Gmail needs 4 deep links; O365 sidebar hints. Partially addressed by O365 doc improvements (c948c36, ea07f3d).
- [ ] **Surface WhatsApp voice note transcripts** [#48](https://github.com/peterdrier/ts4k/issues/48) — Pass through transcripts from the whatsapp-mcp bridge (transcription itself lives in [whatsapp-mcp#3](https://github.com/peterdrier/whatsapp-mcp/issues/3): background queue + local Whisper). Verify transcript flows through normalize→filter→format; `[voice 0:42]` marker in listings; skill text mention. Blocked on the bridge work.
- [ ] **Surface image OCR/captions + `--media` fetch** [#49](https://github.com/peterdrier/ts4k/issues/49) — Pass through `[image: caption | text: ocr]` from the bridge ([whatsapp-mcp#4](https://github.com/peterdrier/whatsapp-mcp/issues/4): OCR must-have, local VLM caption config-gated, same media queue as #3). New `get <ref> --media` returns local file path so multimodal agents can read the actual image. Blocked on the bridge work.

## P3 — Architecture / Quality

- [ ] **MCP lifecycle ownership** — Unclear who owns restart/failure semantics. Resolve before production. (codex-issues #6)
- [ ] **Observability plan** — No concrete logging/metrics/alerting/tracing plan beyond status output. (codex-issues #7)
- [ ] **Bundle whatsapp-mcp-server** [#7](https://github.com/peterdrier/ts4k/issues/7) — Single-command WhatsApp setup: clone, install deps, generate config, register source, guide auth. Managed service directory at `~/.config/ts4k/services/`. Phase 2+ work.
- [x] [MEDIUM/Security] ~~**OAuth token files lack restrictive permissions**~~ — Fixed: written atomically, 0600 on POSIX.
- [x] [MEDIUM/Security] ~~**O365 input validation**~~ — Fixed: IDs, mailbox, search terms and nextLinks escaped/validated (`core/safe.py`).
- [x] [MEDIUM/Security] ~~**MCP HTTP transport has no auth**~~ — Fixed: loopback default, Bearer auth, fails closed off-loopback.
- [x] [MEDIUM/Quality] ~~**`commands.py` decomposition**~~ — Fixed: `commands/` and `cli/` are packages with a provider registry.
- [x] [LOW/Security] ~~Cache body filename sanitization~~ — Fixed: bodies live in SQLite.
- [ ] [LOW/Infra] `.pytest_tmp` with broken NTFS permissions — blocks Gemini CLI folder scanning. Remove via `cmd /c rmdir .pytest_tmp`. (found by: maintenance scan, 2026-03-08)

## Phase 5 — Send + Docker + Release (incomplete)

- [x] ~~**Draft message creation**~~ [#18](https://github.com/peterdrier/ts4k/issues/18) — Gmail and O365 draft creation with reply threading, blockquoting, and proper headers. CLI `draft create`, MCP `draft` tool. Requires source level >= draft.
- [x] ~~**Non-destructive mailbox management**~~ [#19](https://github.com/peterdrier/ts4k/issues/19) — Archive, label, mark read/unread, trash for Gmail and O365. Batch support, dry-run mode, ref resolution. CLI `manage`/`m`, MCP `manage` tool. Requires source level >= modify. Per-source permission levels (readonly/modify/draft/send) with scope-aware OAuth re-auth.
- [x] ~~**Docker template**~~ — `Dockerfile` + `docker-compose.yml`, ts4k only; bundled connectors still planned (deploy-plan.md).
- [x] ~~PyPI packaging~~ — `pyproject.toml` with entry points, installable via `pip install -e .`. Minor metadata polish remaining.
- [x] ~~Public release docs~~ — README, setup guides, usage docs (73543c3). Contributing docs pending. *(Setup doc improvements tracked in [#5](https://github.com/peterdrier/ts4k/issues/5))*
- [x] ~~Help system~~ — Human-readable `help` + LLM-optimized `skill` reference, both working. *(Improvements tracked in [#4](https://github.com/peterdrier/ts4k/issues/4))*

## Phase 6 — Calendar

- [x] ~~**CalDAV adapter (Apple/iCloud preset)**~~ [#51](https://github.com/peterdrier/ts4k/pull/51) — Generic CalDAV provider (`caldav`, aliases apple/icloud), app-specific-password auth (0600 JSON, star-masked prompt), full event surface incl. invites (ORGANIZER/RFC 6638) and best-effort RSVP, iCloud 412 UID-lookup workaround (URL-first fetch). Smoke-tested against real iCloud incl. invite delivery. (merged 2026-07-31)
- [ ] **Store calendar datetimes in UTC internally, display local** [#54](https://github.com/peterdrier/ts4k/issues/54) — Convention retrofit across gcal/o365cal/caldav + merge sort + format layer. Needs short spec first (display-timezone resolution, `_cal_time_bounds` semantics).
- [ ] **CalDAV follow-up bundle** [#55](https://github.com/peterdrier/ts4k/pull/55) (open — all six done, awaiting merge) (from PR #51 reviews, ~1 session): atomic `os.open(0o600)` credential write; extract attendee list-coercion helper (3× duplicated in caldav_cal.py); fix all-day `update_event` exclusive-end gap in both gcal and caldav; filter Apple's legacy "⚠️"/VTODO-only collections from the calendar picker; `--source apple`/`icloud` aliases on `cal` commands; friendlier `ts4k auth <caldav-prefix>` message. Live check pending: RSVP on a real externally-organized invite.

- [x] ~~**Google Calendar adapter**~~ — Direct Google Calendar API via `src/ts4k/adapters/gcal.py`. List/create/update events, RSVP, recurring event support, adaptive time formatting. (Phase 6a, v0.1.17)
- [x] ~~**`ts4k cal` command**~~ — `today`, `week`, `next`, `range`, `event`, `create`, `update`, `rsvp` subcommands with setup wizard. MCP tools: `cal`, `cal_create`, `cal_manage`. (Phase 6a, v0.1.17)
- [x] ~~**O365 Calendar extension**~~ — O365CalAdapter with list/create/update events, setup wizard, `list_o365_calendars`. (Phase 6b, 873f527)
- [x] **Attendee context enrichment** (done 2026-12 sprint: `cal event`, `cal ... --context`, `contacts context`; counts cover cached Gmail/O365 only) — Cross-reference calendar attendees with contacts map + message cache. The headline feature: "You have 3 unread from Sarah, last thread: Q1 budget review." (Phase 6c) *Depends on at least one calendar adapter (6a or 6b).*

## Sprint follow-ups (2026-12)

- [ ] **Provider checks still outside the registry** — `src add`, `_auth_interactive`, `_mailbox_identity`, the gmail/o365 filter in `get_mailbox_stats`, the WhatsApp check in `send_message`, `_suggest_cal_prefix`.
- [ ] **`list --offline` is CLI-only** — no MCP parameter.
- [ ] **`cache prune --max-bytes` counts stored text**, not disk size.
- [ ] **POSIX 0600 and symlink security tests** need a Linux run.
- [ ] **Shared-mailbox `page_token` allow-list** assumes Graph nextLinks repeat `/users/<mailbox>/messages`; unverified against live Graph.
- [ ] **`save_media` trusts the local path** the WhatsApp bridge reports.
- [ ] **Forward under a short note is stripped** — agent sees only the note. Pinned by an existing test; xfail in the normalization corpus. Decide: keep the forwarded block?
- [ ] **`get --extract` text skips signature/reply/unsubscribe stripping** (would delete document content, e.g. a markdown `---`). `--extract -f json` prints the file path first, so output isn't pure JSON.
- [ ] **Attendee context counts** cover cached Gmail/O365 mail *from* a person only; WhatsApp is never cached; `unread` is as of caching time.
- [ ] **Upgrade note**: cache `SCHEMA_VERSION` is 4 (normalizer output changed), so cached rows go stale until re-fetched; `ts4k-mcp --context X` now keeps its own keyed watermarks (seeded once from the global ones), so MCP and CLI positions diverge for the same key.
- [ ] **`get --media ID`** (flag before the ID) is a parse error now that `--media` takes an optional index; `get ID --media` works.
- [ ] **Multi-word `--from`** returns "No messages found" with the reason only in a warning (`search_term` rejects whitespace/quotes); surface it as the command error.
- [ ] **Legacy cache import holds the 10 s file lock**; a second process can time out once during a long one-time import.
- [ ] **Leftovers**: `_io.safe_write_text` has no callers; `_io._replace` and `_replace_with_retry` duplicate the Windows retry; `cache.CACHEABLE_PROVIDERS` duplicates the registry `cacheable` flag; registry flags `manage/draft/media/thread_ops` are read only by tests.
- [ ] **`.docx` DTD check** only sees ASCII-compatible encodings (UTF-16 relies on expat >= 2.4 amplification limit).
- [ ] **Unverified**: SQLite WAL on a Docker Desktop bind mount.
- [ ] **Live verification pending**: O365 `manage --thread` (`$batch`) and the WhatsApp 1-on-1 / group-notice mapping are mock-tested only.

### mcp 2.x upgrade — blocked (tried 2.3.0)

Suite stops at collection with 28 errors. Pin stays `>=1.22.0,<2`.

| Blocker | Where | Error / change |
|---------|-------|----------------|
| `mcp.server.fastmcp` removed | `server.py:35` | `ModuleNotFoundError`; now `mcp.server.mcpserver.MCPServer` |
| `streamablehttp_client` removed | `adapters/whatsapp.py:39` | `ImportError`; now `streamable_http_client(url, http_client=httpx2.AsyncClient)` |
| No `httpx_client_factory`; client is `httpx2` | `adapters/wa_bridge_auth.py:153,224` | `BridgeHmacTransport` (the bridge auth) must be ported and re-reviewed |
| `settings.host`, `settings.transport_security`, `_session_manager` gone | `server.py:653-671` | Pass `transport_security=` / `host=` to `streamable_http_app()` |
| `CallToolResult.isError` renamed | `adapters/whatsapp.py` `_call_tool` | `is_error` |
| `create_connected_server_and_client_session` removed | `tests/test_security.py:877,1416,1439` | Session-isolation tests need a new harness |

## P4 — Future Adapters

- [ ] **GitHub adapter** [#22](https://github.com/peterdrier/ts4k/issues/22) — Notifications, issues, PRs via GitHub REST API. Category-based filtering (ci, review, mention, dependabot). Source prefix `gh:`, PAT auth.
- [ ] Slack adapter (`slack_sdk`)
- [ ] Teams Chat adapter (reuse Graph auth)
- [ ] Telegram adapter (`python-telegram-bot` or `Telethon`)

## P5 — Stretch / Nice-to-Have

- [ ] Bundled OAuth credentials for easier onboarding
- [ ] Discord adapter

## Recently Completed

- [x] **CalDAV follow-up bundle** (PR #55) — 0600-from-creation credential writes, all-day update end-date conversion (gcal/caldav/o365cal, + o365cal `isAllDay`), VTODO-only collections filtered from `list_calendars`, cal `--source` aliases (`apple`/`icloud`) via `_resolve_prefixes` with exact-case prefixes preserved, `ts4k auth <caldav>` explains the app-specific-password flow. (v0.2.1)
- [x] **CalDAV calendar adapter** (PR #51) — generic CalDAV adapter with Apple/iCloud preset: list/read/create/update/RSVP, `ts4k src add apple` wizard, app-specific password storage (0600). (v0.2.0)
- [x] **Normalize regex consolidation** (PR #53, Bolt) — reply-header and signature-trigger pattern lists combined into single pre-compiled regexes; ~2-4x faster on those paths. (v0.2.0)
- [x] **uv.lock untracked** — rode into the repo in #51's skeleton commit; removed and gitignored (ts4k is a published library, lockfile stays local). (PR #52)
- [x] **CLI `--version` flag** — `ts4k --version` now shows version from package metadata; removed stale hardcoded `__version__` in `__init__.py`.
- [x] **Trim MCP surface** [#2](https://github.com/peterdrier/ts4k/issues/2) — 11→7 tools, 29% token savings. (closed)
- [x] **LLM-oriented help mode** [#8](https://github.com/peterdrier/ts4k/issues/8) — `ts4k help --llm` + `ts4k skill setup`. (closed)
- [x] **Mailbox stats** [#9](https://github.com/peterdrier/ts4k/issues/9) — `ts4k status --live` with label/folder counts. (closed)
- [x] **Usage log improvements** [#10](https://github.com/peterdrier/ts4k/issues/10) — All 10 friction points addressed. (closed)
- [x] **CLI help cleanup** [#4](https://github.com/peterdrier/ts4k/issues/4) — Deduplicated aliases, fixed crash, added setup links. (closed)
- [x] **src add fixes** [#6](https://github.com/peterdrier/ts4k/issues/6) — server_command auto-split, coercion, help updates. (closed)
- [x] **Optimize token usage** [#1](https://github.com/peterdrier/ts4k/issues/1) — Measured actual token counts, trimmed timestamps/IDs. (closed)
- [x] **Local project config** [#3](https://github.com/peterdrier/ts4k/issues/3) — Resolution order: env var → `.ts4k/` in cwd → `~/.config/ts4k/`. `--local` flag added. (closed)
- [x] **Atomic state writes** — Fixed state corruption risk under concurrent use (666f3e3)
- [x] **Batch cache optimization** — Reduced O(n^2) cache rewrite overhead (666f3e3)
- [x] **Preload cancel fix** — `--cancel` now actually stops spawned processes (666f3e3)
- [x] **Disk check hardening** — Robust error handling for inaccessible paths (3ac6a98)
- [x] **CI workflow added** — Automated test gating now in place (3ac6a98)
- [x] **License fixed to MIT** — README and pyproject.toml now consistent (3ac6a98)
- [x] **Direct Gmail API** — Replaced MCP bridge with Google API calls (fe6420f)
- [x] **Direct O365 API** — Replaced MCP bridge with Microsoft Graph calls (74ffaeb)
- [x] **Public release docs** — README, contributing guide, etc. (73543c3)
- [x] **Intentions doc + deploy plan refresh** — Created `docs/intentions.md` as stable vision doc. Updated deploy-plan.md for direct API reality. (4b3769a)
- [x] **Code review fixes** — O365 token filename mismatch, CLAUDE.md repo layout/platform list, base.py docstring, WhatsApp architecture in deploy-plan.
- [x] **Google Calendar adapter (Phase 6a)** [v0.1.17] — GcalAdapter with list/create/update/RSVP, `cal` CLI subcommand with setup wizard, 3 MCP tools, help/skill docs updated. (15 commits, 24e6487)
- [x] **O365 Calendar adapter (Phase 6b)** — O365CalAdapter wired into calendar commands, setup wizard, `list_o365_calendars` command. (873f527)
- [x] **Draft message creation** [#18](https://github.com/peterdrier/ts4k/issues/18) — Gmail + O365 draft creation with reply threading. (closed)
- [x] **Non-destructive mailbox management** [#19](https://github.com/peterdrier/ts4k/issues/19) — Archive, label, read/unread, trash for Gmail + O365. (closed)

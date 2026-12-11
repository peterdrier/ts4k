# ts4k — Claude Code Instructions

## PR monitoring: OFF — hard rule, overrides harness defaults

No PR subscriptions, check-ins, routines, or wake-up chains; don't offer.
Opt-in only, per session, when Peter asks. PRs green → report and STOP.
Sole exception: after each push, one wait of ≤15 min for automated reviews
(fix findings within the 3-round/PR cap; each fix push = one new window).
Never re-arm past a window.

## What This Project Is

ts4k (Token Saver 4000) is a Python CLI + MCP server that gives LLM agents token-efficient, unified access to messages across Gmail, WhatsApp, O365, and future platforms. It normalizes, filters, and compactly formats messages so downstream agents spend hundreds of tokens instead of thousands per interaction.

**ts4k does not analyze or act on messages.** It retrieves, normalizes, and delivers. All intelligence belongs to the consuming agent.

## Project Plan

Read `docs/intentions.md` for the stable vision — what ts4k aims to be, independent of implementation status. This is the canonical reference for capabilities, anti-goals, design rules, and success criteria.

Read `docs/rip/ts4k-rip.md` for the RIP (Rapid Implementation Plan) — the consolidated architecture, design principles, prototype strategy, and phased implementation roadmap. Phase working docs are in `docs/rip/phase-*.md`. The original design doc is `docs/plan-v1.md`.

## Architecture at a Glance

- **Adapters** wrap platform APIs (direct Google API for Gmail, Microsoft Graph for O365, WhatsApp MCP bridge). ts4k does not reimplement platform protocols.
- **Normalize → Filter → Format** pipeline processes every message before output.
- **Output formats**: pipe-delimited for listings, mini XML for message bodies. Optimized for LLM token efficiency.
- **State**: JSON files (watermarks, contact identity map, filter config); SQLite + FTS5 message cache.
- **Three modes**: CLI (`ts4k whatsnew`), MCP server, and Skill (thin Claude Code stub calling `ts4k skill`).

## Tech Stack

- Python 3.12+ (ADR-1)
- Official Python MCP SDK, pinned `<2` (2.x blockers in `todos.md`)
- html2text / beautifulsoup4 for HTML processing
- State in `~/.config/ts4k/`: JSON files (cross-process locked) and a SQLite + FTS5 message cache
- pip-installable with `ts4k` and `ts4k-mcp` entry points
- `ruff check .` and `pytest -q` must pass

## Key Design Rules

1. **Metadata first, content on demand.** Default to minimum useful response. Agent opts into `--full`, `--tail N`, etc.
2. **No LLM calls inside ts4k.** This is the data layer, not the intelligence layer.
3. **Platform failures are isolated.** If one adapter is down, others still return results.
4. **Native platform IDs** prefixed with source (`g:`, `w:`, `t:`). No synthetic sequential IDs.
5. **Using a command IS the side effect.** Watermarks update on `whatsnew`. No separate save step.
6. **Format is a feature.** Pipe-delimited for listings (~60% savings over JSON), mini XML for bodies.
7. **UTC internally, local at display.** Adapters emit UTC timestamps; only `core/format.py` converts, to one global display timezone (`ts4k.core.tz.display_tzinfo`). All-day calendar events stay bare dates.

## Implementation Phases

0. **Phase 0**: Prototype validation — Normalizer, MCP bridge, full loop, bulk probe, container
1. **Phase 1**: Gmail MVP — Core pipeline, Gmail adapter, CLI (wn/g/t/l/h/skill), watermarks, output formats
2. **Phase 2**: WhatsApp + Contacts — WhatsApp adapter, parallel calls, contacts, status, stats, filters
3. **Phase 3**: O365 + MCP Server — O365 adapter, MCP server mode, 3-platform whatsnew
4. **Phase 4**: Overview + Bulk — Overview drill-down, background tasks, cache, resumable batch
5. **Phase 5**: Send + Docker + Release — Send/draft, Docker template, PyPI, docs, public release

## Repository Layout

```
src/ts4k/
├── cli/                # parser.py (argparse + main), one module per command group
├── commands/           # Command logic shared by CLI, MCP, skill
│   ├── registry.py     # ProviderSpec: names, aliases, capability flags, factories
│   └── docs.py         # `ts4k skill` / agent help text
├── adapters/           # base.py + gmail, o365, whatsapp, github, http, gcal, o365cal, caldav_cal, carddav
├── auth/               # google, microsoft, caldav, token health
├── core/               # normalize, filter, format, levels, tz, safe (input escaping/sanitising)
├── state/              # StateContext (paths), cache.py (SQLite), JSON stores, _lock.py, _io.py
├── offline.py          # overview, list --offline, cache prune
├── server.py           # MCP server (stdio, authenticated HTTP)
└── _patchable.py       # Lets tests patch ts4k.commands.X / ts4k.cli.X
tests/                  # test_adapter_conformance.py: matrix over the registry
Dockerfile, docker-compose.yml
```

- New provider: adapter + `ProviderSpec` + conformance `Harness`.
- Upstream JSON goes through `core.safe.conform` before a converter reads it.

## Deployment Target

NUC running Linux. Also usable on Windows (Peter's dev machine) during development.

"""Agent-facing help and skill reference."""

from __future__ import annotations

from ts4k.commands.auth import _sources_needing_auth
from ts4k.state import sources


def llm_help() -> str:
    """Return context-aware, agent-optimized help reference.

    Adapts output based on current state:
    - No sources → lead with setup
    - Sources but missing auth → lead with auth
    - Healthy → lead with commands
    """
    from ts4k import state

    all_cfg = sources.list_all()
    lines: list[str] = []

    lines.append("ts4k — Token Saver 4000 (agent reference)")
    lines.append("")

    # --- Context-aware lead section ---
    if not all_cfg:
        lines.append("STATUS: No sources configured. Complete setup first.")
        lines.append("")
        _append_setup(lines)
        lines.append("")
        _append_commands(lines)
    else:
        # Check for sources that might need auth
        needs_auth = _sources_needing_auth(all_cfg)
        lines.append("SOURCES:")
        for prefix, cfg in sorted(all_cfg.items()):
            provider = cfg.get("provider", "?")
            detail = cfg.get("email") or cfg.get("mailbox") or cfg.get("mcp_cwd") or ""
            level = cfg.get("level", "readonly")
            auth_status = " [needs auth]" if prefix in needs_auth else ""
            lines.append(f"  {prefix}: {provider} ({detail}) [{level}]{auth_status}")
        lines.append("")

        if needs_auth:
            lines.append("ACTION REQUIRED: Re-authenticate stale sources:")
            for prefix in needs_auth:
                lines.append(f"  ts4k auth {prefix}")
            lines.append("")

        _append_commands(lines)
        lines.append("")
        _append_setup(lines)

    lines.append("")
    _append_mistakes(lines)
    lines.append("")
    _append_errors(lines)
    lines.append("")
    config_dir = state.get_config_dir()
    lines.append(f"CONFIG: {config_dir.path}")
    lines.append("DOCS: https://github.com/peterdrier/ts4k/tree/main/docs")

    return "\n".join(lines)


def _append_commands(lines: list[str]) -> None:
    """Append command reference to lines."""
    lines.append("COMMANDS:")
    lines.append("  ts4k list [--since T] [-q Q] [--source S] [-n N] [-k K] [--from ADDR] [--domain D] [--threads] [--offline]  Search messages (all filters stack; --offline = cache only)")
    lines.append("  ts4k whatsnew KEY [--source S] [-n N]            Check new (keyed watermarks)")
    lines.append("  ts4k get [-k KEY] ID                            Read single message body")
    lines.append("  ts4k thread [-k KEY] TID                        Read thread/conversation")
    lines.append("  ts4k overview [--source S] [--contact C]        Cache summary drill-down")
    lines.append("  ts4k manage ACTION ID [-k KEY] [--label L] [--folder F] [--thread] [--dry-run]  Manage mailbox (archive, label, read/unread, trash)")
    lines.append("  ts4k draft create -s S --to ADDR --subject SUBJ --body TEXT  Create draft (never sends)")
    lines.append("  ts4k status                                     Health, stats, efficiency")
    lines.append("  Access levels: readonly (default), modify (manage), draft (create drafts). Set via: ts4k src add PREFIX PROVIDER level=modify")
    lines.append("  Refs: listings assign numbers (1, 2, ...) — use with get/thread/manage. Refs accumulate across calls.")
    lines.append("  --threads: one row per thread (refs resolve to threads). --thread on manage acts on the whole thread (Gmail, O365).")
    lines.append("  list refs are global: get N. list/whatsnew -k refs are keyed: get -k KEY N")
    lines.append("  IDs use prefix:id format: g:abc123, o:AAM..., w:3EB...")
    lines.append("  --since: 2d, 6h, 1w, ISO date, or 'all'. --from: sender address. --domain: sender domain.")
    lines.append("  Truncated results show a continuation command — copy-paste for older messages.")
    lines.append("  Output formats: -f p (pipe, default) | -f j (JSON) | -f x (XML)")
    lines.append("  Filters (off by default): add -F to apply skip filters")
    lines.append("  get --readable: human-readable body (paragraphs, bold/italic, markdown tables) — for display, not agent use")
    lines.append("")
    lines.append("CALENDAR:")
    lines.append("  ts4k cal [today]                                  Today's events (default)")
    lines.append("  ts4k cal tomorrow                                 Tomorrow's events")
    lines.append("  ts4k cal week                                     This week (Mon-Sun)")
    lines.append("  ts4k cal next [-n N]                              Next N events (default 10)")
    lines.append("  ts4k cal range --from DATE --to DATE              Events in date range")
    lines.append("  ts4k cal event REF                                Full event detail")
    lines.append("  ts4k cal setup                                    Discover and add calendar sources")
    lines.append("  ts4k cal create -s S --title T --start DT --end DT  Create event")
    lines.append("  ts4k cal update REF [--title T] [--start DT]     Update event fields")
    lines.append("  ts4k cal rsvp REF --status accepted|declined|tentative  RSVP to event")


def _append_setup(lines: list[str]) -> None:
    """Append setup instructions to lines."""
    lines.append("SETUP (per provider):")
    lines.append("  Gmail:")
    lines.append("    1. Get client_secret.json: Google Cloud Console > APIs & Services > Credentials > OAuth 2.0 > Download JSON")
    lines.append("    2. mkdir -p ~/.config/ts4k/google/<email>/ && cp client_secret.json there")
    lines.append("    3. ts4k src add g gmail email=<email>")
    lines.append("    4. ts4k auth g                              (opens browser for OAuth)")
    lines.append("    5. ts4k list --source g --since 2d           (verify)")
    lines.append("  O365:")
    lines.append("    1. Register app: Azure Portal > App registrations > New > add Mail.Read permission")
    lines.append("       Permission GUIDs: https://learn.microsoft.com/en-us/graph/permissions-reference")
    lines.append("    2. ts4k src add o o365 client_id=<id> tenant_id=<tid>")
    lines.append("    3. ts4k auth o                              (device code flow)")
    lines.append("    4. ts4k src discover                        (find mailboxes)")
    lines.append("    5. ts4k list --source o --since 2d          (verify)")
    lines.append("  GitHub (notifications, issues, PRs — read + mark-read only):")
    lines.append("    1. Create a fine-grained PAT: github.com/settings/tokens — Notifications: read, Issues/Pull requests: read")
    lines.append("       (use Notifications: write instead of read if you'll set level=modify, below, to mark notifications read)")
    lines.append("    2. ts4k src add gh github token_file=<path>   (or GITHUB_TOKEN env; level=modify to allow mark-read)")
    lines.append("    3. ts4k whatsnew dev --source gh             (verify)")
    lines.append("    Categories: ci, review, mention, assignment, dependabot, release — suppress with: ts4k filter add-category ci")
    lines.append("  Calendar (Google & O365):")
    lines.append("    1. Google: same OAuth credentials as Gmail (shared token)")
    lines.append("    2. O365: same auth as O365 mail (calendar scopes added automatically)")
    lines.append("    3. ts4k cal setup                           (discover calendars, auto-adds sources)")
    lines.append("    4. ts4k cal                                 (verify — shows today's events)")
    lines.append("  WhatsApp (talks HTTP MCP to the Go bridge; no subprocess):")
    lines.append("    1. ts4k src add w whatsapp bridge_token_file=/path/to/whatsapp-bridge/store/api_token")
    lines.append("       (bridge_url defaults to http://127.0.0.1:18741/mcp)")
    lines.append("    2. ts4k list --source w --since 2d          (verify)")
    lines.append("    Rollback to the Python stdio server:")
    lines.append('       ts4k src add w whatsapp transport=stdio mcp_cwd=/path/to/whatsapp-mcp-server server_command="uv run python main.py"')
    lines.append("  HTTP notifications (any JSON endpoint returning {notifications, meters}):")
    lines.append('    1. ts4k src add h http url=<url> header="X-Api-Key: <key>"')
    lines.append("       (repeat header= or comma-separate for multiple auth headers)")
    lines.append("    2. ts4k list --source h                     (verify)")


def _append_errors(lines: list[str]) -> None:
    """Append error→fix mappings to lines."""
    lines.append("ERRORS:")
    lines.append('  "No client_secret.json" -> get OAuth JSON from Google Cloud Console, place in ~/.config/ts4k/google/<email>/')
    lines.append('  "No sources configured" -> ts4k src add <prefix> <provider> ...')
    lines.append('  "adapter not connected" -> ts4k status, then re-run ts4k auth')
    lines.append('  "auth expired" -> ts4k auth <prefix> (in a terminal with browser)')
    lines.append('  "Invalid message ID" -> use prefix:id format, e.g. g:abc123')
    lines.append('  WhatsApp validation error -> check server_command is a list in sources.json')


def _append_mistakes(lines: list[str]) -> None:
    """Append common agent mistakes to lines."""
    lines.append("COMMON MISTAKES:")
    lines.append("  WRONG: ts4k g inbox              -> RIGHT: ts4k list --source g --since 1d")
    lines.append("  WRONG: ts4k list --hours 24      -> RIGHT: ts4k list --since 24h")
    lines.append("  WRONG: ts4k gmail whatsnew        -> RIGHT: ts4k whatsnew life --source gmail")
    lines.append("  WRONG: ts4k list g                -> RIGHT: ts4k list --source g")
    lines.append("  WRONG: ts4k get abc123            -> RIGHT: ts4k get g:abc123")
    lines.append("  WRONG: ts4k get #7                -> RIGHT: ts4k get 7 (or get -k life 7)")
    lines.append("  WRONG: ts4k get -k life 7 (after list) -> RIGHT: ts4k get 7 (or use list -k life)")


def skill_reference(level: str = "basic") -> str:
    """Return compact command reference for skill mode.

    Args:
        level: "basic" for everyday commands (tier 1),
               "more" for admin/power commands (tier 2).
    """
    if level == "more":
        return (
            "ts4k admin commands:\n"
            "preload --source S [--query Q] [--bg]|Paginate history into cache\n"
            "preload --status|Show preload jobs\n"
            "contacts link ALIAS ID [ID...]|Link identifiers to alias\n"
            "contacts unlink|find|list|Manage contacts\n"
            "contacts sync [--apply]|Import iCloud address book (preview by default)\n"
            "contacts context ALIAS|Cache-only dossier: ids, counts, threads\n"
            "filter show|add-sender|rm-sender|add-domain|rm-domain|add-pattern|rm-pattern|add-category|rm-category|skip-groups|reset\n"
            "  GitHub categories: ci|review|mention|assignment|dependabot|release\n"
            "cache stats|clear [--source S] [--stale]|Manage cache\n"
            "cache prune [--max-age-days N] [--max-bytes N]|Trim cache\n"
            "manage actions: archive, unarchive, label, unlabel, read, unread, trash, move, list-labels\n"
            "  manage archive 1,2,3|Batch archive by ref\n"
            "  manage label 5 --label llm-garbage|Add label by ref\n"
            "  manage archive 1 --thread|Archive every message in the thread\n"
            "  manage read 1,2 -k work --dry-run|Preview with keyed refs\n"
            "draft create -s g --to alice@x.com --subject Hi --body Hello|New draft\n"
            "  draft create -s g --reply-to g:abc --body 'Sounds good!'|Reply draft with threading\n"
            "cal create -s gc --title T --start DT --end DT [--attendees a@x,b@x]|Create event\n"
            "cal update REF [--title T] [--start DT] [--end DT]|Update event fields\n"
            "cal rsvp REF --status accepted|declined|tentative|RSVP to event\n"
            "cal setup|Discover and add calendar sources\n"
            "thread REF --format convo|Compact one-line-per-message transcript\n"
            "help|Human-readable help"
        )
    return (
        "ts4k \u2014 token-efficient messaging gateway\n"
        "list [--since T] [-q Q] [--source S] [-n N] [-k KEY] [--from ADDR] [--domain D] [--threads] [--offline]|Search messages (all filters stack; --threads: one row per thread; --offline: cache only)\n"
        "whatsnew KEY [-n N] [--source S]|New msgs since last check (all sources unless --source)\n"
        "get REF [-k KEY]|Read message. get 3 (list ref) | get 7 -k life (whatsnew/list -k ref) | get g:abc123 (native ID, no -k). No --source on get.\n"
        "thread [-k KEY] REF|Read thread (e.g. thread 5)\n"
        "overview [--source S] [--contact C] [--period P]|Cache summary\n"
        "manage ACTION ID [-k KEY] [--label L] [--folder F] [--thread] [--dry-run]|Manage mailbox (requires level=modify; --thread acts on the whole thread (Gmail, O365))\n"
        "draft create -s S --to ADDR --subject SUBJ --body TEXT [--reply-to ID]|Create draft (requires level=draft)\n"
        "send -s S --to JID/PHONE --check|Check verified WhatsApp history and source permissions without sending. --reply-to REF [-k KEY] replaces --to\n"
        "send -s S --to JID/PHONE --body TEXT|WhatsApp text (level=send), auto-prefixed \U0001F916, only 1-1 chats with 5+ distinct outgoing messages. --reply-to REF replaces --to\n"
        "cal [today|tomorrow|week] [-s SOURCE] [--context]|Calendar events (default: today); --context adds attendee unread/last thread\n"
        "cal next [N] [-s SOURCE]|Next N events (default 10)\n"
        "cal range --from DATE --to DATE [-s SOURCE]|Events in date range\n"
        "cal event REF|Full event detail + attendee context (--no-context skips)\n"
        "cal create -s S --title T --start DT --end DT [--attendees a@b,c@d] [--location L]|Create event (requires level=draft/send)\n"
        "cal update REF [--title T] [--start DT] [--end DT]|Update event (requires level=modify)\n"
        "cal rsvp REF --status accepted|declined|tentative|RSVP to event (requires level=modify)\n"
        "cal setup|Discover & add calendar sources from Gmail and O365 accounts\n"
        "status|Health + stats\n"
        "Access levels: readonly (default), modify, draft, send. Set: ts4k src add PREFIX PROVIDER level=modify\n"
        "Keys: user-defined labels (life, work). Each key tracks its own read position.\n"
        "  whatsnew life \u2192 shows unseen msgs. Repeat with the same key to drain a WhatsApp backlog.\n"
        "  WhatsApp IDs include the chat (w:CHAT_JID/MESSAGE_ID). A disconnect warning means the archive may be stale.\n"
        "  whatsnew life -n 50 \u2192 all sources, one call. --source S narrows to one source.\n"
        "Refs: listings assign numbers (1, 2, ...). Use with get/thread/manage/event. Refs accumulate across calls.\n"
        "  list refs are global: get N. whatsnew -k refs are keyed: get N -k KEY.\n"
        "Source prefixes are user-chosen (ts4k sources to list). --since: 2d, 6h, 1w, ISO. -f p|j|x. -F filters.\n"
        "Check ts4k sources for per-source activity/notes before widening --since.\n"
        "Source is a FLAG (--source g), not a subcommand.\n"
        "Sender/domain/time: --from alice@co.com, --domain co.com, --since 1w. All stack.\n"
        "  Find all from a domain: list --domain co.com --since 2023-01-01 -n 200\n"
        "  Truncated results show a continuation command \u2014 copy-paste to get older messages.\n"
        "WhatsApp voice notes are auto-transcribed: body IS the transcript, prefixed [voice 2:11]. "
        "Never ask the user to listen. [voice — transcript unavailable] means no text exists.\n"
        "WhatsApp images are auto-captioned/OCR'd: body carries [image: caption | text: OCR]. "
        "Never say you can't see images. [image — enrichment pending] means processing, not "
        "missing. get REF --media [N] [--extract] saves the file (email: attachment N; --extract adds its text), prints its path.\n"
        "Do NOT pipe through head/grep/awk. Use built-in flags instead:\n"
        "  Limit results: -n 20 (not | head). Search: list -q \"name\" (not | grep).\n"
        "  One call: whatsnew KEY -n 50 (not per-source calls).\n"
        "More: ts4k skill more | Setup: ts4k skill setup"
    )


def skill_template() -> str:
    """Return the SKILL.md content for Claude Code skill installation."""
    return (
        '---\n'
        'name: ts\n'
        'description: "Token-efficient messaging and calendar gateway for Gmail, WhatsApp,'
        ' O365, GitHub, and Google Calendar. Use when the user asks about email, messages, inbox,'
        ' communications, mail, calendar, events, meetings, schedule, or wants to check,'
        ' read, search, or manage their messages or calendar across platforms. Always use'
        ' this skill for any email, messaging, or calendar task — even if the user doesn\'t'
        ' mention ts4k by name."\n'
        'allowed-tools: Bash(ts4k *)\n'
        '---\n'
        '\n'
        'Run `ts4k skill` for commands.\n'
    )

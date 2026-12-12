"""Argument parser and entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from ts4k import state
from ts4k.cli.admin import (
    _cmd_overview,
    _cmd_preload,
    _cmd_sources,
    _cmd_status,
)
from ts4k.cli.auth import _cmd_auth
from ts4k.cli.calendar import (
    _cmd_cal,
    _cmd_cal_create,
    _cmd_cal_event,
    _cmd_cal_next,
    _cmd_cal_range,
    _cmd_cal_rsvp,
    _cmd_cal_setup,
    _cmd_cal_today,
    _cmd_cal_tomorrow,
    _cmd_cal_update,
    _cmd_cal_week,
)
from ts4k.cli.docs import _cmd_help, _cmd_skill
from ts4k.cli.manage import (
    _cmd_cache,
    _cmd_contacts,
    _cmd_contacts_context,
    _cmd_contacts_sync,
    _cmd_filter,
    _cmd_manage_async,
)
from ts4k.cli.messages import (
    _cmd_draft_async,
    _cmd_get,
    _cmd_list,
    _cmd_send_async,
    _cmd_thread,
    _cmd_whatsnew,
)

# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    """Add args shared across commands."""
    parser.add_argument(
        "-f", "--format", default="pipe",
        help="Output format: pipe, json, xml (or p, j, x)",
    )
    parser.add_argument(
        "-F", "--filter", action="store_true", default=False,
        help="Apply skip filters (off by default — unfiltered for triage)",
    )


def _build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser for the ts4k CLI."""
    from ts4k import __version__

    parser = argparse.ArgumentParser(
        prog="ts4k",
        description="Token-efficient messaging gateway for LLM agents.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Use .ts4k/ in current directory (created if missing)",
    )

    subparsers = parser.add_subparsers(dest="command", title="Commands", metavar="<command>")

    # --- whatsnew / wn ---
    wn = subparsers.add_parser(
        "whatsnew", aliases=["wn"],
        help="Check for new messages (keyed watermarks)",
        description="Show messages newer than the last watermark for a given key. Each call advances the watermark so the same messages are never shown twice. First call for a new key returns the latest batch.",
        epilog=(
            "examples:\n"
            "  ts4k whatsnew life               # new msgs for 'life' key\n"
            "  ts4k wn work -s g               # new Gmail msgs for 'work'\n"
            "  ts4k wn life -n 50              # up to 50 new messages\n"
            "  ts4k wn alerts -f json          # JSON output"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    wn.add_argument("key", help="Watermark key (e.g. life, peter)")
    wn.add_argument("--count", "-n", type=int, default=20, help="Max messages (default: 20)")
    wn.add_argument("--source", "-s", default="all", help="Source: prefix, provider name, or all")
    wn.add_argument("--threads", action="store_true", help="One row per thread (refs resolve to threads)")
    _add_common_args(wn)
    wn.set_defaults(func=_cmd_whatsnew)

    # --- get / g ---
    get = subparsers.add_parser(
        "get", aliases=["g"],
        help="Read a single message",
        description="Retrieve the full content of a single message by native ID or ref number. Ref numbers come from whatsnew or list output.",
        epilog=(
            "examples:\n"
            "  ts4k get 3                        # ref #3 from last list\n"
            "  ts4k g 7 -k life                  # ref #7 from 'life' whatsnew\n"
            "  ts4k get g:18f3a2b1c4d5e6f7       # by native Gmail ID\n"
            "  ts4k g 3 -k work -f json          # ref #3, JSON output\n"
            "  ts4k get 3 --readable             # human-readable body\n"
            "  ts4k get w:abc123 --media         # download media, print local path\n"
            "  ts4k get 3 --media 1 --extract    # email attachment 1 + its text"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    get.add_argument("id", help="Message ID (e.g. g:abc123) or ref number (e.g. 7)")
    get.add_argument("--key", "-k", help="Whatsnew key for ref lookup (e.g. life)")
    get.add_argument(
        "--readable", action="store_true", default=False,
        help="Preserve paragraph breaks, bold/italic markdown, and real "
             "markdown tables (for human display, not token-optimized)",
    )
    get.add_argument(
        "--body-mode", choices=["compact", "readable"], default=None,
        help="Explicit body mode (overrides --readable): compact (default) or readable",
    )
    get.add_argument(
        "--media", nargs="?", type=int, const=0, default=None, metavar="N",
        help="Download the message's media file (email: attachment N, default 0) "
             "instead of its body; prints the local path (under ~/.config/ts4k/media/)",
    )
    get.add_argument(
        "--extract", action="store_true", default=False,
        help="With --media: also print the file's text (.txt .csv .ics .md .json "
             ".docx; .pdf needs pypdf), extracted locally",
    )
    _add_common_args(get)
    get.set_defaults(func=_cmd_get)

    # --- thread / t ---
    th = subparsers.add_parser(
        "thread", aliases=["t"],
        help="Read a thread or chat",
        description="Retrieve all messages in a thread or chat. Resolves the thread from any message ID or ref number within it.",
        epilog=(
            "examples:\n"
            "  ts4k thread g:18f3a2b1c4d5e6f7  # thread containing this msg\n"
            "  ts4k t 7 -k life                # thread for ref #7\n"
            "  ts4k t w:chat123 --tail 5        # last 5 msgs in WhatsApp chat\n"
            "  ts4k t w:chat123 --format convo  # compact one-line-per-message view"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    th.add_argument("id", help="Thread/chat ID (e.g. g:abc123) or ref number (e.g. 7)")
    th.add_argument("--key", "-k", help="Whatsnew key for ref lookup (e.g. life)")
    _add_common_args(th)
    th.set_defaults(func=_cmd_thread)

    # --- list / l ---
    ls = subparsers.add_parser(
        "list", aliases=["l"],
        help="Search and list messages (all filters stack)",
        description="Search messages with stackable filters. Combines time range, sender, domain, and query filters. Refs accumulate across calls.",
        epilog=(
            "examples:\n"
            "  ts4k l --since 2d                        # last 2 days\n"
            "  ts4k l --from boss@co.com --since 1w     # from boss, last week\n"
            "  ts4k l --domain co.com -n 50             # by domain, up to 50\n"
            "  ts4k l -q invoice -s g -n 10             # Gmail search, 10 results\n"
            "  ts4k l --since 6h -s g -k work           # last 6h Gmail, refs under 'work'\n"
            "  ts4k l --since 2d --threads              # one row per thread\n"
            "  ts4k l -q 'subject:urgent' -f json       # query, JSON output\n"
            "  ts4k l -q invoice --offline              # search cache, no API calls"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ls.add_argument("--since", help="Time range: 2d, 6h, 1w, ISO timestamp, or 'all'")
    ls.add_argument("--query", "-q", help="Search query (provider-native syntax)")
    ls.add_argument("--count", "-n", type=int, default=20, help="Max messages (default: 20)")
    ls.add_argument("--source", "-s", default="all", help="Source: prefix, provider name, or all (default: all)")
    ls.add_argument("--from", dest="sender", help="Filter by sender email address")
    ls.add_argument("--domain", help="Filter by sender domain (e.g. example.com)")
    ls.add_argument("--key", "-k", help="Accumulate refs under a key (use with get -k KEY N)")
    ls.add_argument("--threads", action="store_true", help="One row per thread (refs resolve to threads)")
    ls.add_argument("--offline", action="store_true", help="Full-text search the local cache only (no API calls)")
    _add_common_args(ls)
    ls.set_defaults(func=_cmd_list)

    # --- sources / src ---
    sr = subparsers.add_parser(
        "sources", aliases=["src"],
        help="Manage source config",
        description="Manage messaging sources. Each source has a short prefix (g, w, o) used as a namespace for message IDs.",
        epilog=(
            "examples:\n"
            "  ts4k src list                    # show configured sources + activity\n"
            "  ts4k src add g gmail you@gmail.com\n"
            "  ts4k src note oh \"mostly DMARC reports\"\n"
            "  ts4k src rm g                    # remove a source\n"
            "  ts4k src discover                # find O365 mailboxes"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sr_sub = sr.add_subparsers(dest="action")

    sr_add = sr_sub.add_parser(
        "add",
        help="Add a source",
        description="Register a new messaging source with a prefix and provider-specific parameters.",
        epilog=(
            "provider keys:\n"
            "  gmail:    email (required), mcp_url, transport\n"
            "  whatsapp: bridge_url, bridge_token, bridge_token_file, transport (http|stdio)\n"
            "            transport=stdio also needs mcp_cwd, server_command\n"
            "  o365:     client_id (required), tenant_id, mailbox\n"
            "  github:   token or token_file (required unless GITHUB_TOKEN is set)\n"
            "  http:     url (required), header (auth header 'Name: value'; repeat or comma-separate for multiple)\n"
            "  apple/icloud: email (required), calendar_id, calendar_name  → generic caldav provider\n"
            "  apple-contacts: email (required)  → generic carddav provider (ts4k c sync)\n"
            "\n"
            "examples:\n"
            '  ts4k src add g gmail email=you@gmail.com\n'
            '  ts4k src add w whatsapp bridge_token_file=/path/to/whatsapp-bridge/store/api_token\n'
            '  ts4k src add h http url=https://example.com/api/notifications header="X-Api-Key: abc123"\n'
            '  ts4k src add cc apple email=you@icloud.com\n'
            '  ts4k src add ic apple-contacts email=you@icloud.com\n'
            "\n"
            "List fields (server_command) are auto-split on spaces.\n"
            "A bare email (user@example.com) is treated as email=user@example.com."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sr_add.add_argument("prefix", help="Source prefix (e.g. g, gn, w)")
    sr_add.add_argument("provider", help="Provider: gmail, o365, whatsapp, github, apple/icloud/caldav, apple-contacts/carddav")
    sr_add.add_argument("params", nargs="*", help="key=value pairs or bare email")

    sr_rm = sr_sub.add_parser("rm", help="Remove a source",
        description="Remove a configured source by its prefix.")
    sr_rm.add_argument("prefix", help="Source prefix to remove")

    sr_note = sr_sub.add_parser(
        "note", help="Set a noise/activity note on a source",
        description="Attach a free-text note to a source (e.g. a known noise pattern). "
                    "Surfaced in `ts4k sources`. Only the note is changed — all other "
                    "fields on the source are preserved.",
        epilog=(
            "examples:\n"
            '  ts4k src note oh "mostly DMARC reports"\n'
            "  ts4k src note oh              # clears the note"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sr_note.add_argument("prefix", help="Source prefix")
    sr_note.add_argument("text", nargs="*", help="Note text (omit to clear)")

    sr_sub.add_parser("list", help="List all configured sources",
        description="Show all configured sources with their prefixes, providers, parameters, "
                    "and cache-derived activity (message count, newest cached date, active/low/empty).")

    sr_sub.add_parser("discover", help="Discover O365 mailboxes for authenticated user",
        description="Query Microsoft Graph to find available mailboxes for the authenticated O365 user.")

    sr.set_defaults(func=_cmd_sources)

    # --- contacts / c ---
    ct = subparsers.add_parser(
        "contacts", aliases=["c"],
        help="Cross-platform contact identity map",
        description="Map identities across platforms so the same person shows one alias regardless of source. Link Gmail addresses, WhatsApp numbers, and O365 accounts to a single contact name.",
        epilog=(
            "examples:\n"
            "  ts4k c link sarah g:sarah@gmail.com w:123@wa\n"
            "  ts4k c unlink sarah w:123@wa     # remove one identifier\n"
            "  ts4k c unlink sarah               # delete alias entirely\n"
            "  ts4k c find sarah                 # search by alias or ID\n"
            "  ts4k c list                       # show all contacts\n"
            "  ts4k c sync                       # preview an iCloud address book import\n"
            "  ts4k c sync --apply               # commit the proposed links\n"
            "  ts4k c context sarah              # dossier from cache: ids, counts, threads"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ct_sub = ct.add_subparsers(dest="action")

    ct_link = ct_sub.add_parser("link", help="Link identifiers to an alias",
        description="Associate one or more platform identifiers with a contact alias.")
    ct_link.add_argument("alias", help="Contact alias (e.g. sarah)")
    ct_link.add_argument("identifiers", nargs="+", help="Platform IDs (e.g. g:sarah@gmail.com w:123@wa)")

    ct_unlink = ct_sub.add_parser("unlink", help="Unlink identifiers or remove alias",
        description="Remove specific identifiers from a contact, or delete the alias entirely if no identifiers are given.")
    ct_unlink.add_argument("alias", help="Contact alias")
    ct_unlink.add_argument("identifiers", nargs="*", help="IDs to remove (omit to delete alias)")

    ct_sub.add_parser("list", help="List all contacts",
        description="Show all contact aliases and their linked identifiers.")

    ct_find = ct_sub.add_parser("find", help="Search contacts",
        description="Search contacts by alias name or platform identifier substring.")
    ct_find.add_argument("term", help="Search term (matches alias or identifier)")

    ct_sync = ct_sub.add_parser("sync", help="Import an address book from CardDAV",
        description="Fetch an iCloud/CardDAV address book and propose alias links. "
                    "Prints proposed links, conflicts, and skipped records; writes "
                    "nothing unless --apply is given. Existing links are never "
                    "overwritten — conflicts are reported and left alone.")
    ct_sync.add_argument("--source", "-s",
                         help="CardDAV source prefix (default: the only one configured)")
    ct_sync.add_argument("--apply", action="store_true",
                         help="Commit the proposed links to the contact map")
    ct_sync.set_defaults(func=_cmd_contacts_sync)

    ct_ctx = ct_sub.add_parser("context", help="Cross-platform dossier for one contact",
        description="Identities, per-source message counts, recent threads and last "
                    "contact date for one person, from the local cache only (no API calls).")
    ct_ctx.add_argument("who", nargs="+", help="Alias, identifier, address or phone")
    ct_ctx.add_argument("--format", "-f", default="pipe", help="pipe or json")
    ct_ctx.set_defaults(func=_cmd_contacts_context)

    ct.set_defaults(func=_cmd_contacts)

    # --- filter / f ---
    fl = subparsers.add_parser(
        "filter", aliases=["f"],
        help="Manage skip filters (off by default)",
        description="Manage opt-in skip filters. Filters are off by default — add senders, domains, or patterns to skip. Use -F on messaging commands to apply filters.",
        epilog=(
            "examples:\n"
            "  ts4k filter add-sender noreply@spam.com\n"
            "  ts4k f add-domain newsletters.example.com\n"
            "  ts4k f add-pattern '^Out of office'\n"
            "  ts4k f add-category ci           # skip GitHub CI notifications\n"
            "  ts4k f skip-groups true          # skip group chats\n"
            "  ts4k f show                      # show current config\n"
            "  ts4k wn life -F                  # apply filters to whatsnew"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    fl_sub = fl.add_subparsers(dest="action")

    for action_name, help_text in [
        ("add-sender", "Add sender to skip list"),
        ("rm-sender", "Remove sender from skip list"),
        ("add-domain", "Add domain to skip list"),
        ("rm-domain", "Remove domain from skip list"),
        ("add-pattern", "Add regex pattern to skip"),
        ("rm-pattern", "Remove pattern from skip list"),
        ("add-category", "Add message category to skip list (e.g. ci)"),
        ("rm-category", "Remove category from skip list"),
        ("skip-groups", "Set group chat skip (true/false)"),
    ]:
        sub = fl_sub.add_parser(action_name, help=help_text)
        sub.add_argument("value", help="Value to add/remove/set")

    fl_sub.add_parser("show", help="Show current filter config")
    fl_sub.add_parser("reset", help="Reset filters to defaults")

    fl.set_defaults(func=_cmd_filter)

    # --- preload ---
    pl = subparsers.add_parser(
        "preload",
        help="Paginate through history into cache",
        description="Paginate through message history and store results in the local cache. Supports background execution, throttling, and resumable jobs.",
        epilog=(
            "examples:\n"
            "  ts4k preload -s g --since 30d             # last 30 days of Gmail\n"
            "  ts4k preload -s g --contact sarah --bg    # background job\n"
            "  ts4k preload --resume job_abc123           # resume interrupted\n"
            "  ts4k preload --status                      # show all jobs\n"
            "  ts4k preload --cancel job_abc123           # cancel a job"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pl.add_argument("--source", "-s", help="Source prefix or provider name")
    pl.add_argument("--query", "-q", help="Search query (provider-specific)")
    pl.add_argument("--contact", help="Contact alias — auto-expands to bidirectional query")
    pl.add_argument("--since", help="Start date: 2d, 6h, or ISO timestamp")
    pl.add_argument("--max-pages", type=int, default=100, help="Max pages to fetch (default: 100)")
    pl.add_argument("--page-size", type=int, default=50, help="Messages per page (default: 50)")
    pl.add_argument("--bodies", action="store_true", help="Fetch full message bodies (slower)")
    pl.add_argument("--resume", metavar="JOB_ID", help="Resume an interrupted preload job")
    pl.add_argument("--throttle", type=float, default=0.2, help="Seconds between pages (default: 0.2)")
    pl.add_argument("--status", action="store_true", help="Show all preload jobs")
    pl.add_argument("--cancel", metavar="JOB_ID", help="Cancel a preload job")
    pl.add_argument("--bg", action="store_true", help="Run in background (returns job ID immediately)")
    pl.set_defaults(func=_cmd_preload)

    # --- overview / o ---
    ov = subparsers.add_parser(
        "overview", aliases=["o"],
        help="Hierarchical overview of cached messages",
        description="Show a hierarchical summary of cached messages with three drill-down levels: all sources, per-source, and per-contact. Optionally filter by time period.",
        epilog=(
            "examples:\n"
            "  ts4k overview                    # top-level summary\n"
            "  ts4k o -s g                      # drill into Gmail\n"
            "  ts4k o -c sarah                  # drill into contact\n"
            "  ts4k o -p 2025-Q1               # filter by quarter\n"
            "  ts4k o -s g -p 2025-01..2025-03  # Gmail, Jan-Mar 2025"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ov.add_argument("--source", "-s", help="Drill down into a specific source prefix")
    ov.add_argument("--contact", "-c", help="Drill down into a specific contact")
    ov.add_argument("--period", "-p", help="Filter by period: YYYY, YYYY-QN, YYYY-MM, or YYYY-MM..YYYY-MM")
    ov.add_argument("--top", "-n", type=int, default=10, help="Number of top senders/threads (default: 10)")
    _add_common_args(ov)
    ov.set_defaults(func=_cmd_overview)

    # --- cache ---
    ca = subparsers.add_parser(
        "cache",
        help="Manage message cache",
        description="Manage the local message cache. Cached messages are stored from preload jobs and previous fetches.",
        epilog=(
            "examples:\n"
            "  ts4k cache stats                 # show cache size/counts\n"
            "  ts4k cache clear                 # clear entire cache\n"
            "  ts4k cache clear -s g            # clear Gmail cache only\n"
            "  ts4k cache clear --stale         # clear old-schema entries\n"
            "  ts4k cache prune --max-age-days 365"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ca_sub = ca.add_subparsers(dest="action")
    ca_sub.add_parser("stats", help="Show cache statistics")
    ca_clear = ca_sub.add_parser("clear", help="Clear cached messages")
    ca_clear.add_argument("--source", "-s", help="Clear only this source (e.g. g, o)")
    ca_clear.add_argument("--stale", action="store_true", help="Only clear stale (old schema) entries")
    ca_prune = ca_sub.add_parser("prune", help="Drop old messages and/or cap cache size")
    ca_prune.add_argument("--max-age-days", type=int, help="Drop messages dated more than N days ago")
    ca_prune.add_argument("--max-bytes", type=int, help="Keep only the newest messages fitting in N bytes")
    ca.set_defaults(func=_cmd_cache)

    # --- manage / m ---
    mg = subparsers.add_parser(
        "manage", aliases=["m"],
        help="Manage mailbox (archive, label, mark read/unread, trash)",
        description="Non-destructive mailbox management. All actions are reversible. Requires source level >= modify.",
        epilog=(
            "actions:\n"
            "  archive      Remove from inbox (keep in mailbox)\n"
            "  unarchive    Return to inbox\n"
            "  label        Add a label/category (--label required)\n"
            "  unlabel      Remove a label/category (--label required)\n"
            "  read         Mark as read\n"
            "  unread       Mark as unread\n"
            "  trash        Move to trash (recoverable)\n"
            "  move         Move to folder (--folder required, O365 only)\n"
            "  list-labels  List available labels/categories\n"
            "\n"
            "examples:\n"
            "  ts4k m archive 1,2,3                 # batch archive by ref\n"
            "  ts4k m label 5 --label llm-garbage    # add label by ref\n"
            "  ts4k m read 1,2,3 -k work             # use refs from key 'work'\n"
            "  ts4k m archive 1 --thread             # archive the whole thread\n"
            "  ts4k m archive g:abc123               # by native ID\n"
            "  ts4k m list-labels g:any               # list labels for source g\n"
            "  ts4k m archive 1 --dry-run             # preview without acting"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mg.add_argument("action", choices=[
        "archive", "unarchive", "label", "unlabel",
        "read", "unread", "trash", "move", "list-labels",
    ])
    mg.add_argument("id", help="Message ID(s), comma-separated for batch")
    mg.add_argument("--label", "-l", help="Label/category name (for label/unlabel)")
    mg.add_argument("--folder", help="Folder name (for move, O365)")
    mg.add_argument("--key", "-k", help="Ref key for resolving short refs (e.g. life)")
    mg.add_argument("--thread", action="store_true", help="Apply to every message in the thread (Gmail, O365)")
    mg.add_argument("--dry-run", action="store_true", help="Preview actions without executing")
    mg.set_defaults(func=_cmd_manage_async)

    # --- draft / d ---
    dr = subparsers.add_parser(
        "draft", aliases=["d"],
        help="Create draft messages (never sends)",
        description="Create draft messages in your mailbox. Requires source level >= draft. ts4k NEVER sends messages.",
        epilog=(
            "examples:\n"
            '  ts4k d create -s g --to alice@x.com --subject "Hi" --body "Hello"\n'
            '  ts4k d create -s g --reply-to g:abc123 --body "Sounds good!"\n'
            '  ts4k d create -s o --to bob@co.com --subject "FYI" --body "See attached"'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    dr_sub = dr.add_subparsers(dest="action")
    dr_create = dr_sub.add_parser("create", help="Create a new draft")
    dr_create.add_argument("--source", "-s", required=True, help="Source prefix (e.g. g, o)")
    dr_create.add_argument("--to", required=True, help="Recipient email address")
    dr_create.add_argument("--subject", default="", help="Subject line")
    dr_create.add_argument("--body", required=True, help="Message body text")
    dr_create.add_argument("--reply-to", help="Message ID to reply to (threads the draft)")
    dr_create.add_argument("--key", "-k", help="Ref key for resolving short refs (e.g. life)")
    dr.set_defaults(func=_cmd_draft_async)

    # --- send (WhatsApp text only; CLI only, never an MCP tool) ---
    sn = subparsers.add_parser(
        "send",
        help="Send a WhatsApp text message (guarded)",
        description=(
            "Send a WhatsApp text message. Requires level=send on the source. "
            "Text only; every message is prefixed with a robot emoji; only 1-1 "
            "chats with 5+ distinct outgoing messages. Use --check to verify without sending."
        ),
        epilog=(
            "examples:\n"
            '  ts4k send -s w --to 34600123456 --body "On my way"\n'
            '  ts4k send -s w --reply-to 3 --body "Thanks!"'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sn.add_argument("--source", "-s", required=True, help="WhatsApp source prefix (e.g. w)")
    sn_to = sn.add_mutually_exclusive_group(required=True)
    sn_to.add_argument("--to", help="1-1 chat JID or phone number (names are not resolved)")
    sn_to.add_argument("--reply-to", help="Message ref/ID; sends to that message's chat")
    sn_action = sn.add_mutually_exclusive_group(required=True)
    sn_action.add_argument("--body", help="Message text")
    sn_action.add_argument("--check", action="store_true",
                           help="Check direct history and permissions without sending")
    sn.add_argument("--key", "-k", help="Ref key for resolving short refs (e.g. life)")
    sn.set_defaults(func=_cmd_send_async)

    # --- status / st ---
    st = subparsers.add_parser(
        "status", aliases=["st"],
        help="Operational status, stats, efficiency",
        description="Show operational status including configured sources, watermark keys, filter state, and token efficiency stats. Use --live to query mailbox label/folder counts.",
        epilog=(
            "examples:\n"
            "  ts4k status                      # local status overview\n"
            "  ts4k st --live                   # include live mailbox counts\n"
            "  ts4k st --live -s g              # live stats for Gmail only\n"
            "  ts4k st --live -f json           # mailbox stats as JSON"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    st.add_argument("--live", "-L", action="store_true", help="Include live mailbox label/folder counts")
    st.add_argument("--source", "-s", help="Limit live stats to this source prefix")
    st.add_argument("-f", "--format", default="pipe", help="Format for mailbox section: pipe, json, xml")
    st.set_defaults(func=_cmd_status)

    # -- cal -------------------------------------------------------------------
    cal_parser = subparsers.add_parser(
        "cal",
        help="Calendar events",
        description="View and manage calendar events across configured calendar sources (Google Calendar and O365).",
        epilog=(
            "examples:\n"
            "  ts4k cal                             # today's events\n"
            "  ts4k cal today -s gc                 # today from source 'gc'\n"
            "  ts4k cal tomorrow                    # tomorrow's events\n"
            "  ts4k cal week                        # this week's events\n"
            "  ts4k cal next -n 5                   # next 5 events\n"
            "  ts4k cal range --from 2026-03-15 --to 2026-03-20\n"
            "  ts4k cal event 1                     # detail + attendee context for ref #1\n"
            "  ts4k cal week --context              # who you'll meet: unread, last thread\n"
            "  ts4k cal setup                       # discover & add calendar sources\n"
            '  ts4k cal create -s gc --title "Mtg" --start 2026-03-12T10:00 --end 2026-03-12T11:00\n'
            "  ts4k cal update 1 --title 'New title'\n"
            "  ts4k cal rsvp 1 --status accepted"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cal_parser.add_argument("--source", "-s", default=None)
    cal_parser.add_argument("--format", "-f", default="pipe")
    cal_parser.add_argument("--context", action="store_true",
                       help="Add per-attendee context from the local cache (no API calls)")
    cal_subs = cal_parser.add_subparsers(dest="cal_cmd")
    cal_parser.set_defaults(func=_cmd_cal)

    # cal today (default)
    cal_today_p = cal_subs.add_parser("today", help="Today's events")
    cal_today_p.add_argument("--source", "-s", default=None)
    cal_today_p.add_argument("--format", "-f", default="pipe")
    cal_today_p.add_argument("--context", action="store_true",
                       help="Add per-attendee context from the local cache (no API calls)")
    cal_today_p.set_defaults(func=_cmd_cal_today)

    # cal tomorrow
    cal_tmrw_p = cal_subs.add_parser("tomorrow", help="Tomorrow's events")
    cal_tmrw_p.add_argument("--source", "-s", default=None)
    cal_tmrw_p.add_argument("--format", "-f", default="pipe")
    cal_tmrw_p.add_argument("--context", action="store_true",
                       help="Add per-attendee context from the local cache (no API calls)")
    cal_tmrw_p.set_defaults(func=_cmd_cal_tomorrow)

    # cal week
    cal_week_p = cal_subs.add_parser("week", help="This week's events")
    cal_week_p.add_argument("--source", "-s", default=None)
    cal_week_p.add_argument("--format", "-f", default="pipe")
    cal_week_p.add_argument("--context", action="store_true",
                       help="Add per-attendee context from the local cache (no API calls)")
    cal_week_p.set_defaults(func=_cmd_cal_week)

    # cal next
    cal_next_p = cal_subs.add_parser("next", help="Next N events")
    cal_next_p.add_argument("count", nargs="?", type=int, default=None, help="Number of events (default 10)")
    cal_next_p.add_argument("-n", type=int, default=None, help="Number of events (default 10)")
    cal_next_p.add_argument("--source", "-s", default=None)
    cal_next_p.add_argument("--format", "-f", default="pipe")
    cal_next_p.set_defaults(func=_cmd_cal_next)

    # cal range
    cal_range_p = cal_subs.add_parser("range", help="Events in date range")
    cal_range_p.add_argument("--from", dest="from_date", required=True)
    cal_range_p.add_argument("--to", dest="to_date", required=True)
    cal_range_p.add_argument("--source", "-s", default=None)
    cal_range_p.add_argument("--format", "-f", default="pipe")
    cal_range_p.set_defaults(func=_cmd_cal_range)

    # cal event
    cal_event_p = cal_subs.add_parser("event", help="Event detail")
    cal_event_p.add_argument("ref", help="Event ref or ID")
    cal_event_p.add_argument("--source", "-s", default=None)
    cal_event_p.add_argument("--format", "-f", default="pipe")
    cal_event_p.add_argument("--no-context", dest="context", action="store_false",
                             help="Skip the per-attendee context (on by default)")
    cal_event_p.set_defaults(func=_cmd_cal_event)

    # cal setup
    cal_setup_p = cal_subs.add_parser("setup", help="Discover and add calendar sources")
    cal_setup_p.set_defaults(func=_cmd_cal_setup)

    # cal create
    cal_create_p = cal_subs.add_parser("create", help="Create an event")
    cal_create_p.add_argument("--title", required=True)
    cal_create_p.add_argument("--start", required=True)
    cal_create_p.add_argument("--end", required=True)
    cal_create_p.add_argument("--description", default=None)
    cal_create_p.add_argument("--location", default=None)
    cal_create_p.add_argument("--attendees", default=None, help="Comma-separated emails")
    cal_create_p.add_argument("--source", "-s", required=True)
    cal_create_p.set_defaults(func=_cmd_cal_create)

    # cal update
    cal_update_p = cal_subs.add_parser("update", help="Update an event")
    cal_update_p.add_argument("ref", help="Event ref or ID")
    cal_update_p.add_argument("--title", default=None)
    cal_update_p.add_argument("--start", default=None)
    cal_update_p.add_argument("--end", default=None)
    cal_update_p.add_argument("--description", default=None)
    cal_update_p.add_argument("--location", default=None)
    cal_update_p.add_argument("--source", "-s", default=None)
    cal_update_p.set_defaults(func=_cmd_cal_update)

    # cal rsvp
    cal_rsvp_p = cal_subs.add_parser("rsvp", help="RSVP to an event")
    cal_rsvp_p.add_argument("ref", help="Event ref or ID")
    cal_rsvp_p.add_argument("--status", required=True, choices=["accepted", "declined", "tentative"])
    cal_rsvp_p.add_argument("--source", "-s", default=None)
    cal_rsvp_p.set_defaults(func=_cmd_cal_rsvp)

    # --- help / h ---
    hp = subparsers.add_parser(
        "help", aliases=["h"],
        help="Quick reference for commands and flags",
        description="Show a quick-reference summary of all commands and flags. Use --llm for a structured, agent-optimized version.",
    )
    hp.add_argument("--llm", action="store_true", help="Agent-optimized reference (structured, context-aware)")
    hp.set_defaults(func=_cmd_help)

    # --- auth ---
    au = subparsers.add_parser(
        "auth",
        help="Authenticate or validate tokens",
        description=(
            "Authenticate with a messaging platform or validate existing tokens.\n\n"
            "Target resolution:\n"
            "  1. Source prefix first (g, gn, o, oc) — auths that specific source\n"
            "  2. Provider name (gmail, o365) — auths all sources of that provider\n"
            "  3. Omitted + --check — validates all sources\n"
            "  4. Omitted without --check — shows this help"
        ),
        epilog=(
            "examples:\n"
            "  ts4k auth g                  Auth source 'g' (resolves email from config)\n"
            "  ts4k auth gmail              Auth all Gmail sources\n"
            "  ts4k auth o                  Auth source 'o' (O365, device code flow)\n"
            "  ts4k auth --check            Validate all sources, no re-auth\n"
            "  ts4k auth g --check          Validate just source 'g'"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    au.add_argument("target", nargs="?", default=None,
                    help="Source prefix (g, o) or provider name (gmail, o365)")
    au.add_argument("--check", action="store_true",
                    help="Validate tokens without re-auth")
    au.add_argument("--no-calendar", action="store_true",
                    help="Skip requesting calendar scopes")
    au.set_defaults(func=_cmd_auth)

    # --- skill ---
    sk = subparsers.add_parser(
        "skill",
        help="Compact reference for Claude Code skill integration",
        description="Output a compact command reference for use by Claude Code skills. Agent-facing — not intended for direct human use.",
        epilog=(
            "subcommands:\n"
            "  ts4k skill                 # core command reference\n"
            "  ts4k skill more            # admin commands\n"
            "  ts4k skill setup           # context-aware setup/troubleshooting\n"
            "  ts4k skill install         # install skill to ~/.claude/skills/ts/\n"
            "  ts4k skill install --project  # install to .claude/skills/ts/"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sk.add_argument("subcmd", nargs="?", help="Subcommand: install, more, setup, or a ts4k command")
    sk.add_argument("skill_args", nargs="*", help="Arguments for the subcommand")
    sk.add_argument("--project", action="store_true", help="Install to .claude/skills/ts/ (project-level)")
    sk.set_defaults(func=_cmd_skill)

    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    """CLI entry point.  Called by the ``ts4k`` console script."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.verbose:
        logging.basicConfig(level=logging.DEBUG, format="%(name)s: %(message)s")
    else:
        logging.basicConfig(level=logging.WARNING)

    # --- Config directory resolution ---
    from pathlib import Path

    if args.local:
        local_dir = Path.cwd() / ".ts4k"
        local_dir.mkdir(exist_ok=True)
        gitignore = local_dir / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text("# Ignore all ts4k state (tokens, cache, etc.)\n*\n")
        state.set_config_dir(local_dir, reason="local-flag")
    else:
        resolved = state.get_config_dir()
        state.set_config_dir(resolved.path, reason=resolved.reason)

    if not hasattr(args, "func") or args.func is None:
        parser.print_help()
        sys.exit(1)

    if args.func in (_cmd_help, _cmd_contacts, _cmd_contacts_context, _cmd_filter, _cmd_status, _cmd_sources, _cmd_cache, _cmd_overview, _cmd_auth):
        args.func(args)
        return

    try:
        asyncio.run(args.func(args))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        if args.verbose:
            import traceback
            traceback.print_exc()
        sys.exit(1)

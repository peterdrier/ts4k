"""ts4k MCP server — expose ts4k as MCP tools for LLM agents.

Usage::

    ts4k-mcp                           # stdio transport (default)
    ts4k-mcp --transport http          # HTTP on 127.0.0.1:8000
    ts4k-mcp --transport http --port 9000
    ts4k-mcp --transport http --host 0.0.0.0 --token-file /run/secrets/t
    ts4k-mcp --context agent-morning   # scoped watermarks + stats

HTTP transport binds loopback unless ``--host`` says otherwise.  A Bearer
token (``TS4K_MCP_TOKEN``, ``TS4K_MCP_TOKEN_FILE`` or ``--token-file``) is
enforced on every request when configured, and is mandatory for any
non-loopback bind — the server refuses to start without one.

The ``--context`` flag scopes watermarks and stats to a subdirectory so
multiple agents/sessions can have independent read positions while sharing
the same source config, contacts, and filters.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import inspect
import io
import ipaddress
import os
import shlex
import weakref
from pathlib import Path

from mcp.server.fastmcp import Context, FastMCP

from ts4k import commands
from ts4k.state.refs import RefTable

mcp = FastMCP(
    name="ts4k",
    instructions=(
        "ts4k (Token Saver 4000) provides token-efficient access to messages "
        "across Gmail, WhatsApp, O365, and other platforms. Use pipe format "
        "(default) for maximum token efficiency. Listings use short refs "
        "(1, 2, ...) — use these with get/thread instead of full IDs."
    ),
)

# Ref tables accumulate across tool calls within one MCP session, and are
# never shared between sessions: on HTTP transport several clients share
# this process, and refs one client was shown must not resolve for another.
# Keyed weakly, so a table goes away with its session.
_session_refs: weakref.WeakKeyDictionary[object, RefTable] = weakref.WeakKeyDictionary()

# Fallback for direct calls outside any MCP request (tests, embedding).
_refs = RefTable()


def _refs_for(ctx: Context | None) -> RefTable:
    """Return the calling session's ref table (stdio has exactly one)."""
    if ctx is None:
        return _refs
    try:
        session = ctx.session
    except ValueError:  # no active request context
        return _refs
    table = _session_refs.get(session)
    if table is None:
        table = _session_refs[session] = RefTable()
    return table


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def whatsnew(
    key: str,
    source: str = "all",
    count: int = 20,
    fmt: str = "pipe",
    filter: bool = False,
    threads: bool = False,
    ctx: Context | None = None,
) -> str:
    """Check for new messages using keyed watermarks.

    Each key (e.g. "life", "peter") tracks independent read positions
    per source. First run checks last 7 days. Subsequent runs pick up
    where the previous call left off. Repeat with the same key to drain
    a WhatsApp backlog. A WhatsApp warning means polling was incomplete.

    Args:
        key: Watermark key name (e.g. "life", "peter").
        source: Source prefix (e.g. "g"), provider name ("gmail"), or "all".
        count: Maximum messages to return (default 20).
        fmt: Output format — "pipe" (default, most compact), "json", or "xml".
        filter: Apply configured skip filters (default off).
        threads: Collapse to one row per thread; refs then resolve to threads.
    """
    result = await commands.whatsnew(
        key=key, source=source, count=count, fmt=fmt,
        filter=filter, ref_table=_refs_for(ctx), threads=threads,
    )
    if result.error:
        return result.error
    return result.output


@mcp.tool()
async def get(id: str, fmt: str = "pipe", ctx: Context | None = None) -> str:
    """Read a single message by its prefixed ID or short ref.

    Args:
        id: Message ID (e.g. "g:18f6a2b3c4e5f6a7") or short ref (e.g. "3").
        fmt: Output format — "pipe" (default), "json", or "xml".
    """
    result = await commands.get_message(id=id, fmt=fmt, ref_table=_refs_for(ctx))
    if result.error:
        return result.error
    return result.output


@mcp.tool()
async def thread(tid: str, fmt: str = "pipe", ctx: Context | None = None) -> str:
    """Read a thread or conversation by its prefixed ID or short ref.

    Args:
        tid: Thread/chat ID (e.g. "g:18f6a2b3c4e5f6a8") or short ref (e.g. "3").
        fmt: Output format — "pipe" (default), "json", or "xml".
    """
    result = await commands.get_thread(tid=tid, fmt=fmt, ref_table=_refs_for(ctx))
    if result.error:
        return result.error
    return result.output


@mcp.tool(name="list")
async def list_tool(
    source: str = "all",
    query: str | None = None,
    since: str | None = None,
    sender: str | None = None,
    domain: str | None = None,
    count: int = 20,
    fmt: str = "pipe",
    filter: bool = False,
    threads: bool = False,
    ctx: Context | None = None,
) -> str:
    """Search and list messages. All filters stack.

    Listings use short refs (1, 2, ...) — pass these to get/thread/manage.

    Args:
        source: Source prefix (e.g. "g"), provider name ("gmail"), or "all".
        query: Search query string (provider-specific syntax).
        since: Time range — "2d", "6h", "1w", ISO timestamp, or "all".
        sender: Filter by sender email address.
        domain: Filter by sender domain (e.g. "example.com").
        count: Maximum messages to return (default 20).
        fmt: Output format — "pipe" (default, most compact), "json", or "xml".
        filter: Apply configured skip filters (default off).
        threads: Collapse to one row per thread; refs then resolve to threads.
    """
    result = await commands.list_messages(
        source=source,
        query=query,
        since=since,
        sender=sender,
        domain=domain,
        count=count,
        fmt=fmt,
        filter=filter,
        ref_table=_refs_for(ctx),
        threads=threads,
    )
    if result.error:
        return result.error
    return result.output


@mcp.tool()
async def status(
    live: bool = False,
    source: str | None = None,
    fmt: str = "pipe",
) -> str:
    """Show operational status: sources, watermarks, contacts, filters, stats.

    Args:
        live: Include live mailbox label/folder counts (default off).
        source: Limit live stats to this source prefix (e.g. "g").
        fmt: Format for mailbox section — "pipe" (default), "json", or "xml".
    """
    mbox = None
    if live:
        mbox = await commands.get_mailbox_stats(source=source)
    return commands.get_status(mailbox_stats_data=mbox, fmt=fmt,
                               sessions=await commands.whatsapp_sessions())


@mcp.tool()
async def admin(cmd: str) -> str:
    """Run an admin/setup command. Pass CLI syntax as a single string.

    Commands:
      contacts list|link|unlink|find    Cross-platform identity map
      contacts sync [--apply]           Import a CardDAV address book (preview by default)
      contacts context ALIAS            Dossier from cache: ids, counts, threads
      filter show|add-sender|rm-sender|add-domain|rm-domain|add-pattern|rm-pattern|add-category|rm-category|reset
      cache stats|clear [--source S]    Manage message cache
      preload -s SOURCE [--query Q] [--since 30d] [--bg]
      preload --status|--cancel JOB_ID

    Examples:
      "contacts link sarah g:sarah@gmail.com w:447@wa"
      "filter add-sender spammer@example.com"
      "cache stats"
      "preload -s g --since 30d"
    """
    return await _run_cli_command(cmd)


@mcp.tool()
def overview(
    source: str | None = None,
    contact: str | None = None,
    period: str | None = None,
    fmt: str = "pipe",
    top: int = 10,
) -> str:
    """Hierarchical overview of cached messages. Cache-only, instant.

    Three view levels:
    - Top-level (no args): sources summary with message counts and top senders.
    - Source drill-down (source="g"): top senders and top threads for one source.
    - Contact drill-down (contact="alice"): cross-source breakdown with quarterly periods.

    Args:
        source: Source prefix to drill into (e.g. "g", "o").
        contact: Contact alias or name to drill into.
        period: Filter by period — "2025", "2025-Q1", "2025-03", or "2025-01..2025-06".
        fmt: Output format — "pipe" (default), "json", or "xml".
        top: Number of top senders/threads to show (default 10).
    """
    return commands.overview(
        source=source, contact=contact, period=period, fmt=fmt, top=top
    )


@mcp.tool()
async def manage(
    action: str,
    id: str,
    label: str | None = None,
    folder: str | None = None,
    dry_run: bool = False,
    thread: bool = False,
    ctx: Context | None = None,
) -> str:
    """Manage mailbox: archive, label, mark read/unread, trash.

    All actions are non-destructive and reversible. Requires source
    level >= modify. Comma-separate IDs for batch operations.

    Args:
        action: archive, unarchive, label, unlabel, read, unread, trash, move, list-labels.
        id: Message ID(s), comma-separated for batch. Use short refs from listings.
        label: Label/category name (required for label/unlabel).
        folder: Folder name (required for move, O365 only).
        dry_run: Preview actions without executing (default false).
        thread: Apply to every message in the thread (Gmail, O365).
    """
    return await commands.manage_message(
        action=action,
        msg_id=id,
        label=label,
        folder=folder,
        dry_run=dry_run,
        ref_table=_refs_for(ctx),
        thread=thread,
    )


@mcp.tool()
async def draft(
    source: str,
    to: str,
    subject: str,
    body: str,
    reply_to: str | None = None,
    ctx: Context | None = None,
) -> str:
    """Create a draft message. NEVER sends. Requires source level >= draft.

    When reply_to is provided, the draft threads as a reply with proper
    headers and blockquoted original message — indistinguishable from
    a manually composed reply.

    Args:
        source: Source prefix (e.g. "g", "o").
        to: Recipient email address.
        subject: Subject line (auto-prefixed with "Re:" for replies).
        body: Message body text.
        reply_to: Message ID or short ref to reply to (optional).
    """
    return await commands.create_draft(
        source=source,
        to=to,
        subject=subject,
        body=body,
        reply_to=reply_to,
        ref_table=_refs_for(ctx),
    )


@mcp.tool()
async def cal(
    view: str = "today",
    ref: str | None = None,
    source: str | None = None,
    count: int = 10,
    from_date: str | None = None,
    to_date: str | None = None,
    format: str = "pipe",
    context: bool | None = None,
    ctx: Context | None = None,
) -> str:
    """Calendar: view events across configured calendar sources (Google Calendar and O365).

    Views: today, tomorrow, week, next, range, event.
    Use ref with view='event' for full detail.

    Args:
        view: View type — "today" (default), "tomorrow", "week", "next", "range", "event".
        ref: Event ref or ID (required for view='event').
        source: Source prefix (e.g. "gc") or None for all.
        count: Number of events for 'next' view (default 10).
        from_date: Start date for 'range' view (YYYY-MM-DD).
        to_date: End date for 'range' view (YYYY-MM-DD).
        format: Output format — "pipe" (default), "json", or "xml".
        context: Per-attendee unread/last-thread context from the local cache
            (no API calls). Default: on for 'event', off for today/tomorrow/week.
    """
    if view == "event" and ref:
        return await commands.cal_event(
            ref_or_id=ref, source=source, fmt=format, ref_table=_refs_for(ctx),
            context=context is not False,
        )
    elif view == "tomorrow":
        r = await commands.cal_tomorrow(
            source=source, fmt=format, ref_table=_refs_for(ctx), context=bool(context),
        )
    elif view == "week":
        r = await commands.cal_week(
            source=source, fmt=format, ref_table=_refs_for(ctx), context=bool(context),
        )
    elif view == "next":
        r = await commands.cal_next(source=source, count=count, fmt=format, ref_table=_refs_for(ctx))
    elif view == "range" and from_date and to_date:
        r = await commands.cal_range(
            source=source, from_date=from_date, to_date=to_date,
            fmt=format, ref_table=_refs_for(ctx),
        )
    else:  # default: today
        r = await commands.cal_today(
            source=source, fmt=format, ref_table=_refs_for(ctx), context=bool(context),
        )

    return r.error if r.error else r.output


@mcp.tool()
async def cal_create(
    source: str,
    title: str,
    start: str,
    end: str,
    description: str | None = None,
    location: str | None = None,
    attendees: str | None = None,
    ctx: Context | None = None,
) -> str:
    """Create a calendar event.

    Requires draft level (no attendees) or send level (with attendees).
    For all-day events, use date format YYYY-MM-DD (inclusive).
    Attendees: comma-separated email addresses.

    Args:
        source: Source prefix (e.g. "gc").
        title: Event title.
        start: Start time (ISO 8601 datetime or YYYY-MM-DD for all-day).
        end: End time (ISO 8601 datetime or YYYY-MM-DD for all-day).
        description: Event description (optional).
        location: Event location (optional).
        attendees: Comma-separated email addresses (optional).
    """
    att_list = [e.strip() for e in attendees.split(",")] if attendees else None
    return await commands.cal_create(
        source=source, title=title, start=start, end=end,
        description=description, location=location,
        attendees=att_list, ref_table=_refs_for(ctx),
    )


@mcp.tool()
async def cal_manage(
    action: str,
    ref: str,
    source: str | None = None,
    status: str | None = None,
    title: str | None = None,
    start: str | None = None,
    end: str | None = None,
    description: str | None = None,
    location: str | None = None,
    ctx: Context | None = None,
) -> str:
    """Modify a calendar event or RSVP.

    Actions: update, rsvp.
    RSVP requires status (accepted/declined/tentative).
    Update accepts any combination of title, start, end, description, location.
    Requires modify level.

    Args:
        action: Action to perform — "update" or "rsvp".
        ref: Event ref or ID.
        source: Source prefix (e.g. "gc"), optional if ref has prefix.
        status: RSVP status — "accepted", "declined", or "tentative" (required for rsvp).
        title: New title (for update).
        start: New start time (for update).
        end: New end time (for update).
        description: New description (for update).
        location: New location (for update).
    """
    if action == "rsvp":
        if not status:
            return "Error: --status required for rsvp (accepted/declined/tentative)"
        return await commands.cal_rsvp(
            ref_or_id=ref, source=source, status=status, ref_table=_refs_for(ctx),
        )
    elif action == "update":
        fields = {}
        for name, val in [("title", title), ("start", start), ("end", end),
                          ("description", description), ("location", location)]:
            if val is not None:
                fields[name] = val
        return await commands.cal_update(
            ref_or_id=ref, source=source, ref_table=_refs_for(ctx), **fields,
        )
    return f"Error: unknown action '{action}'"


# ---------------------------------------------------------------------------
# Admin CLI router
# ---------------------------------------------------------------------------

# Commands allowed through the admin tool
_ADMIN_COMMANDS = {"contacts", "c", "filter", "f", "cache", "preload"}
_admin_lock = asyncio.Lock()


async def _run_cli_command(cmd: str) -> str:
    """Route a CLI command string through the ts4k parser.

    Parses *cmd* with the CLI parser, captures stdout/stderr, and returns
    the output.  Handles both sync and async command handlers.
    """
    from ts4k.cli import _build_parser

    try:
        argv = shlex.split(cmd)
    except ValueError as exc:
        return f"Error: bad quoting in command: {exc}"

    if not argv:
        return "Error: empty command. Try: contacts list, cache stats, filter show"

    if argv[0] not in _ADMIN_COMMANDS:
        return (
            f"Error: '{argv[0]}' is not an admin command. "
            "Available: contacts, filter, cache, preload"
        )

    parser = _build_parser()
    stdout = io.StringIO()
    stderr = io.StringIO()

    # Lock protects the process-global redirect_stdout/redirect_stderr so
    # concurrent MCP requests (possible on HTTP transport) don't interleave.
    async with _admin_lock:
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
                stderr
            ):
                args = parser.parse_args(argv)

                if not hasattr(args, "func") or args.func is None:
                    return f"Error: incomplete command. Try: {argv[0]} --help"

                if inspect.iscoroutinefunction(args.func):
                    await args.func(args)
                else:
                    args.func(args)

        except SystemExit:
            # argparse or handler called sys.exit — return whatever was printed
            err = stderr.getvalue().strip()
            out = stdout.getvalue().strip()
            return err or out or f"Error: command failed: {cmd}"

    return stdout.getvalue().strip() or stderr.getvalue().strip()


# ---------------------------------------------------------------------------
# Context scoping
# ---------------------------------------------------------------------------


def _apply_context(context: str) -> None:
    """Scope watermarks (plain and keyed) and stats to a context subdirectory.

    Sources, contacts, filters and the cache remain in the global config dir.
    A keyed watermark new to the context starts from the global one.
    """
    from ts4k import state
    from ts4k.state import keyed_watermarks

    base = state.get_config_dir().path
    state.StateContext(base / "contexts" / context).apply(state.CONTEXT_SCOPED)
    keyed_watermarks._SEED_DIR = base


# ---------------------------------------------------------------------------
# HTTP transport: bind, auth
# ---------------------------------------------------------------------------

_MIN_TOKEN_LEN = 16


def _is_loopback(host: str) -> bool:
    """True only for hosts that cannot be reached from another machine."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False  # any other hostname may resolve to a routable address


def _resolve_http_token(token_file: str | None) -> str:
    """Resolve the HTTP Bearer token, or ``""`` when none is configured.

    Order: ``--token-file``, ``TS4K_MCP_TOKEN``, ``TS4K_MCP_TOKEN_FILE``.
    A configured-but-unusable source (missing file, empty, too short) is a
    startup error, never a silent fall-through to "no auth".
    """
    source = "--token-file"
    path = token_file
    token = ""
    if not path:
        if "TS4K_MCP_TOKEN" in os.environ:
            # Set-but-blank is a failed secret expansion, not "no auth".
            token = os.environ["TS4K_MCP_TOKEN"].strip()
            source = "TS4K_MCP_TOKEN"
            if not token:
                raise SystemExit("ts4k-mcp: TS4K_MCP_TOKEN is set but empty")
        elif "TS4K_MCP_TOKEN_FILE" in os.environ:
            path = os.environ["TS4K_MCP_TOKEN_FILE"].strip()
            source = "TS4K_MCP_TOKEN_FILE"
            if not path:
                raise SystemExit("ts4k-mcp: TS4K_MCP_TOKEN_FILE is set but empty")
    if path:
        try:
            # utf-8-sig: a BOM from a Windows editor is not part of the token.
            token = Path(path).expanduser().read_text(encoding="utf-8-sig").strip()
        except OSError as exc:
            raise SystemExit(f"ts4k-mcp: cannot read token file ({source}): {exc.strerror}")
        if not token:
            raise SystemExit(f"ts4k-mcp: token file ({source}) is empty")
    if token and len(token) < _MIN_TOKEN_LEN:
        raise SystemExit(
            f"ts4k-mcp: token from {source} is shorter than {_MIN_TOKEN_LEN} characters"
        )
    return token


def _check_http_bind(host: str, token: str) -> None:
    """Fail closed: refuse a weak token, or a non-loopback bind with none."""
    if token and len(token) < _MIN_TOKEN_LEN:
        raise SystemExit(f"ts4k-mcp: token is shorter than {_MIN_TOKEN_LEN} characters")
    if not _is_loopback(host) and not token:
        raise SystemExit(
            f"ts4k-mcp: refusing to bind {host!r} without auth. Set "
            "TS4K_MCP_TOKEN / TS4K_MCP_TOKEN_FILE or pass --token-file, "
            "or bind 127.0.0.1."
        )


class _HTTPGate:
    """ASGI wrapper: ``/healthz`` plus Bearer-token auth on everything else.

    The token is compared as a SHA-256 digest with ``hmac.compare_digest``
    — constant time, and independent of the presented token's length.  It
    is never logged or echoed back.
    """

    def __init__(self, app, token: str) -> None:
        self._app = app
        self._digest = hashlib.sha256(token.encode("utf-8")).digest() if token else None

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":  # websockets: not part of MCP
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope.get("path") == "/healthz" and scope.get("method") in ("GET", "HEAD"):
            await _plain(send, 200, b"ok")
            return
        if self._digest is not None and not self._authorized(scope):
            await _plain(
                send, 401, b"unauthorized",
                [(b"www-authenticate", b'Bearer realm="ts4k"')],
            )
            return
        await self._app(scope, receive, send)

    def _authorized(self, scope) -> bool:
        values = [v for k, v in scope.get("headers", []) if k.lower() == b"authorization"]
        if len(values) != 1:
            return False
        scheme, _, presented = values[0].partition(b" ")
        if scheme.lower() != b"bearer" or not presented.strip():
            return False
        digest = hashlib.sha256(presented.strip()).digest()
        return hmac.compare_digest(digest, self._digest)


async def _plain(send, status: int, body: bytes, extra=()) -> None:
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"text/plain"),
            (b"content-length", str(len(body)).encode()),
            *extra,
        ],
    })
    await send({"type": "http.response.body", "body": body})


def build_http_app(host: str, token: str):
    """Build the gated streamable-HTTP ASGI app for *host*.

    Enforces the fail-closed bind rule itself, so no caller can assemble
    an open non-loopback app by skipping ``main``.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    _check_http_bind(host, token)
    mcp.settings.host = host
    if _is_loopback(host):
        # Set explicitly every time, so an earlier non-loopback build in the
        # same process can't leave the guard off.
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        )
    else:
        # The DNS-rebinding guard only knows loopback Host headers and would
        # 421 every remote client; the Bearer token is the guard here (a
        # rebinding page cannot present it).
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        )
    # A session manager's run() is single-use; give each app its own.
    mcp._session_manager = None
    return _HTTPGate(mcp.streamable_http_app(), token)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """MCP server entry point.  Called by the ``ts4k-mcp`` console script."""
    parser = argparse.ArgumentParser(
        prog="ts4k-mcp",
        description="ts4k MCP server — token-efficient messaging tools for LLM agents.",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="Transport mode (default: stdio)",
    )
    parser.add_argument(
        "--context",
        help="Scope watermarks/stats to a named context (e.g. agent-morning)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="HTTP port (only with --transport http, default: 8000)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="HTTP bind address (default: 127.0.0.1). Non-loopback requires a token.",
    )
    parser.add_argument(
        "--token-file",
        help="File holding the HTTP Bearer token (else TS4K_MCP_TOKEN / TS4K_MCP_TOKEN_FILE)",
    )

    args = parser.parse_args()

    # Resolve and propagate config dir to all state modules
    from ts4k import state

    resolved = state.get_config_dir()
    state.set_config_dir(resolved.path, reason=resolved.reason)

    if args.context:
        # One plain directory name: "../../x" must not leave contexts/.
        from ts4k.core.safe import safe_child_path
        try:
            safe_child_path(Path("contexts"), args.context)
        except ValueError:
            parser.error(f"invalid --context name: {args.context!r}")
        _apply_context(args.context)

    if args.transport == "http":
        import uvicorn

        token = _resolve_http_token(args.token_file)
        app = build_http_app(args.host, token)
        uvicorn.run(
            app, host=args.host, port=args.port,
            log_level=mcp.settings.log_level.lower(),
        )
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

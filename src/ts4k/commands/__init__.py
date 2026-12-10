"""ts4k command router — shared command logic for CLI, MCP server, and Skill.

Each command function takes explicit parameters and returns a string (or
CommandResult dataclass).  No printing, no argparse, no sys.exit — those
belong in the caller (cli, server.py, etc.).

The commands live in domain submodules; this package re-exports every name
the former single ``commands`` module had, and patching a name here reaches
the submodule code that uses it (see ``ts4k._patchable``).
"""

# ruff: noqa: F401 — re-exports

from ts4k import _patchable
from ts4k.adapters import wa_bridge_auth
from ts4k.adapters.caldav_cal import CaldavAdapter, CaldavAdapterConfig
from ts4k.adapters.gcal import GcalAdapter, GcalAdapterConfig
from ts4k.adapters.github import GitHubAdapter, GitHubAdapterConfig
from ts4k.adapters.gmail import GmailAdapter, GmailAdapterConfig
from ts4k.adapters.http import HTTPAdapter, HTTPAdapterConfig
from ts4k.adapters.o365 import O365Adapter, O365AdapterConfig
from ts4k.adapters.o365cal import O365CalAdapter, O365CalAdapterConfig
from ts4k.adapters.whatsapp import WhatsAppAdapter, WhatsAppAdapterConfig
from ts4k.core.filter import apply_filters
from ts4k.core.format import (
    collapse_threads,
    estimate_size,
    format_event_detail,
    format_events,
    format_listing,
    format_mailbox_stats,
    format_message,
    format_overview,
    format_thread,
    format_thread_listing,
)
from ts4k.core.normalize import normalize, normalize_headers
from ts4k.core.tz import display_tzinfo, parse_utc
from ts4k.state import batch, cache, contacts, filters, media, meters, sources, stats
from ts4k.state.refs import RefTable

from ts4k.commands.registry import (
    CommandResult,
    _ensure_sources,
    _CAL_PROVIDERS,
    _NON_MESSAGE_PROVIDERS,
    _make_adapter,
    _resolve_prefixes,
    _mailbox_identity,
    _current_mailboxes,
    _ACTIVITY_ACTIVE_DAYS,
    source_activity,
    cached_headers_by_source,
    _prefix_from_id,
)
from ts4k.commands.messages import (
    _normalize_message,
    _normalize_thread,
    _since_to_gmail_query,
    _since_to_iso,
    _utc_to_gmail_query,
    _resolve_since_to_utc,
    _raw_bytes,
    _record_stats,
    _resolve_ref,
    _matches_post_filters,
    _fetch_for_source,
    _format_rows,
    _fetch_messages,
    updates,
    whatsnew,
    get_message,
    get_media,
    get_thread,
    list_messages,
    get_mailbox_stats,
    create_draft,
    send_message,
)
from ts4k.commands.auth import (
    check_token_health,
    _sources_needing_auth,
)
from ts4k.commands.docs import (
    llm_help,
    _append_commands,
    _append_setup,
    _append_errors,
    _append_mistakes,
    skill_reference,
    skill_template,
)
from ts4k.commands.manage import (
    manage_contacts,
    _plan_contact_import,
    _format_contact_plan,
    sync_contacts,
    manage_filters,
    manage_cache,
    _thread_id_for,
    manage_message,
)
from ts4k.commands.admin import (
    _resolve_o365_username,
    get_status,
    preload,
    _contact_to_query,
    spawn_background_preload,
    manage_preload,
    _SOURCE_LABELS,
    _parse_period,
    _next_month,
    _sibling_prefixes,
    _resolve_sender,
    _filter_by_contact,
    _live_meters,
    _build_top_view,
    _build_source_view,
    _build_period_breakdown,
    _build_contact_view,
    overview,
)
from ts4k.commands.calendar import (
    _cal_fetch_events,
    _CAL_ALL_DAY_MARGIN,
    _cal_display_date,
    _cal_sort_key,
    _cal_trim_all_day,
    _cal_time_bounds,
    cal_today,
    cal_tomorrow,
    cal_week,
    cal_next,
    cal_range,
    cal_event,
    cal_list_calendars,
    cal_list_o365_calendars,
    cal_list_caldav_calendars,
    cal_create,
    cal_update,
    cal_rsvp,
)

_patchable.install(__name__)

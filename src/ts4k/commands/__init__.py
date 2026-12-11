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
from ts4k.commands.admin import (
    _SOURCE_LABELS,
    _build_contact_view,
    _build_period_breakdown,
    _build_source_view,
    _build_top_view,
    _contact_to_query,
    _filter_by_contact,
    _live_meters,
    _next_month,
    _parse_period,
    _resolve_o365_username,
    _resolve_sender,
    _sibling_prefixes,
    get_status,
    manage_preload,
    overview,
    preload,
    spawn_background_preload,
)
from ts4k.commands.auth import (
    _sources_needing_auth,
    check_token_health,
)
from ts4k.commands.calendar import (
    _CAL_ALL_DAY_MARGIN,
    _cal_display_date,
    _cal_fetch_events,
    _cal_sort_key,
    _cal_time_bounds,
    _cal_trim_all_day,
    cal_create,
    cal_event,
    cal_list_caldav_calendars,
    cal_list_calendars,
    cal_list_o365_calendars,
    cal_next,
    cal_range,
    cal_rsvp,
    cal_today,
    cal_tomorrow,
    cal_update,
    cal_week,
)
from ts4k.commands.docs import (
    _append_commands,
    _append_errors,
    _append_mistakes,
    _append_setup,
    llm_help,
    skill_reference,
    skill_template,
)
from ts4k.commands.manage import (
    _format_contact_plan,
    _plan_contact_import,
    _thread_id_for,
    contact_context,
    manage_cache,
    manage_contacts,
    manage_filters,
    manage_message,
    sync_contacts,
)
from ts4k.commands.messages import (
    _fetch_for_source,
    _fetch_messages,
    _format_rows,
    _matches_post_filters,
    _normalize_message,
    _normalize_thread,
    _raw_bytes,
    _record_stats,
    _resolve_ref,
    _resolve_since_to_utc,
    _since_to_gmail_query,
    _since_to_iso,
    _utc_to_gmail_query,
    create_draft,
    get_mailbox_stats,
    get_media,
    get_message,
    get_thread,
    list_messages,
    send_message,
    updates,
    whatsnew,
)
from ts4k.commands.registry import (
    CommandResult,
    ProviderSpec,
    all_specs,
    get_spec,
    providers_with,
    _ensure_sources,
    _CAL_PROVIDERS,
    _NON_MESSAGE_PROVIDERS,
    _CACHEABLE_PROVIDERS,
    _make_adapter,
    _resolve_prefixes,
    _mailbox_identity,
    _current_mailboxes,
    _ACTIVITY_ACTIVE_DAYS,
    source_activity,
    cached_headers_by_source,
    _prefix_from_id,
)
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

_patchable.install(__name__)

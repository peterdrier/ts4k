"""ts4k CLI — token-efficient messaging gateway for LLM agents.

Usage::

    ts4k wn                              # what's new across all sources
    ts4k wn --source g                   # what's new from source "g" only
    ts4k wn --source gmail               # what's new from all Gmail sources
    ts4k wn --since 2d                   # what's new in the last 2 days
    ts4k l -q "from:alice" -n 10         # list 10 messages matching query
    ts4k g g:18f6a2b3c4e5f6a7            # read a Gmail message
    ts4k g w:3EB05C4245618036            # read a WhatsApp message
    ts4k t g:18f6a2b3c4e5f6a8            # read a Gmail thread
    ts4k t w:34620225091@s.whatsapp.net  # read a WhatsApp chat
    ts4k src list                        # show configured sources
    ts4k src add g gmail email=x@y.com   # add a source
    ts4k h                               # help + quick reference

Sources are configured in ~/.config/ts4k/sources.json.  Each source has a
user-chosen prefix (e.g. "g", "gn", "w") that namespaces all its message IDs.

Environment variables:
    TS4K_CONFIG_DIR        Config directory (default: ~/.config/ts4k)
    TS4K_TIMEZONE          Display timezone for calendar times (IANA name).
                           Overrides "timezone" in settings.json; both
                           default to the machine's own zone.

Handlers live in domain submodules; this package re-exports every name the
former single ``cli`` module had that callers or tests use, and patching a
name here reaches the submodule code that uses it (see ``ts4k._patchable``).
"""

# ruff: noqa: F401 — re-exports

import sys

from ts4k import _patchable, commands, state
from ts4k.adapters.o365 import O365Adapter, O365AdapterConfig
from ts4k.state import sources
from ts4k.state.refs import RefTable

from ts4k.cli.common import (
    _SECRET_SOURCE_KEYS,
    _shown,
    _refs_path,
    _suggest_ref_table,
)
from ts4k.cli.messages import (
    _cmd_whatsnew,
    _cmd_get,
    _cmd_thread,
    _cmd_list,
    _cmd_draft_async,
    _cmd_send_async,
)
from ts4k.cli.docs import (
    _cmd_help,
    _cmd_skill,
    _install_skill,
)
from ts4k.cli.manage import (
    _cmd_contacts,
    _cmd_contacts_context,
    _cmd_contacts_sync,
    _cmd_cache,
    _cmd_manage_async,
    _cmd_filter,
)
from ts4k.cli.admin import (
    _cmd_status,
    _local_timezone,
    _prompt_password,
    _ensure_apple_password,
    _cmd_sources,
    _cmd_discover_o365,
    _cmd_preload,
    _cmd_overview,
)
from ts4k.cli.calendar import (
    _cmd_cal,
    _cmd_cal_today,
    _cmd_cal_tomorrow,
    _cmd_cal_week,
    _cmd_cal_next,
    _cmd_cal_range,
    _cmd_cal_event,
    _cmd_cal_create,
    _cmd_cal_update,
    _cmd_cal_rsvp,
    _cmd_cal_setup,
    _suggest_cal_prefix,
)
from ts4k.cli.auth import (
    _cmd_auth,
    _auth_check,
    _auth_interactive,
    _auth_whatsapp,
    _auth_google,
    _auth_o365,
)
from ts4k.cli.parser import (
    _add_common_args,
    _build_parser,
    main,
)

_patchable.install(__name__)

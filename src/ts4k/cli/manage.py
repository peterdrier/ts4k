"""Manage command handlers — contacts, cache, mailbox actions, filters."""

from __future__ import annotations

import argparse

from ts4k import commands, offline
from ts4k.cli.common import _refs_path
from ts4k.state.refs import RefTable


def _cmd_contacts(args: argparse.Namespace) -> None:
    output = commands.manage_contacts(
        action=getattr(args, "action", None),
        alias=getattr(args, "alias", None),
        identifiers=getattr(args, "identifiers", None),
        term=getattr(args, "term", None),
    )
    print(output)


async def _cmd_contacts_sync(args: argparse.Namespace) -> None:
    output = await commands.sync_contacts(
        source=getattr(args, "source", None),
        apply=getattr(args, "apply", False),
    )
    print(output)


def _cmd_contacts_context(args: argparse.Namespace) -> None:
    print(commands.contact_context(" ".join(args.who), fmt=args.format or "pipe"))


def _cmd_cache(args: argparse.Namespace) -> None:
    action = getattr(args, "action", None)
    if action == "prune":
        print(offline.cache_prune(args.max_age_days, args.max_bytes))
        return
    source = getattr(args, "source", None)
    stale = getattr(args, "stale", False)
    print(commands.manage_cache(action=action, source=source, stale=stale))


async def _cmd_manage_async(args: argparse.Namespace) -> None:
    key = getattr(args, "key", None)
    rt = RefTable()
    rt.load(_refs_path(key))
    result = await commands.manage_message(
        action=args.action,
        msg_id=args.id,
        label=getattr(args, "label", None),
        folder=getattr(args, "folder", None),
        dry_run=getattr(args, "dry_run", False),
        ref_table=rt,
        thread=getattr(args, "thread", False),
    )
    print(result)


def _cmd_filter(args: argparse.Namespace) -> None:
    action = getattr(args, "action", None)
    value = getattr(args, "value", None)

    # Default "show" action includes the usage hint
    if action is None:
        output = commands.manage_filters(action="show", value=value)
        print(output)
        print()
        print("Use -F flag on wn/l to apply. Filters are OFF by default.")
        return

    print(commands.manage_filters(action=action, value=value))

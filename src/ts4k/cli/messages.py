"""Message command handlers — whatsnew, get, thread, list, draft, send."""

from __future__ import annotations

import argparse
import sys

from ts4k import commands, offline
from ts4k.cli.common import _refs_path, _suggest_ref_table
from ts4k.state.refs import RefTable

# ---------------------------------------------------------------------------
# Command handlers — thin wrappers around commands.*
# ---------------------------------------------------------------------------


async def _cmd_whatsnew(args: argparse.Namespace) -> None:
    refs = RefTable()
    refs.load(_refs_path(args.key))  # load existing, accumulate
    threads = getattr(args, "threads", False)
    result = await commands.whatsnew(
        key=args.key,
        source=getattr(args, "source", None),
        count=getattr(args, "count", 20) or 20,
        fmt=getattr(args, "format", "pipe") or "pipe",
        filter=getattr(args, "filter", False),
        ref_table=refs,
        threads=threads,
    )
    if result.error:
        print(result.error)
        return
    refs.save(_refs_path(args.key))  # save accumulated
    print(result.output)
    if threads:
        print(f"→ ts4k thread -k {args.key} N to read thread N")
    else:
        print(f"→ ts4k get -k {args.key} N to read message N")


async def _cmd_get(args: argparse.Namespace) -> None:
    msg_id = args.id
    key = getattr(args, "key", None)
    if msg_id.lstrip("#").isdigit():
        rt = RefTable()
        rt.load(_refs_path(key))
        resolved = rt.resolve(msg_id)
        if resolved is None:
            label = f"key '{key}'" if key else "global refs"
            hint = _suggest_ref_table(msg_id, key)
            print(f"Ref {msg_id} not found in {label}.{hint}")
            sys.exit(1)
        msg_id = resolved
    body_mode = getattr(args, "body_mode", None) or (
        "readable" if getattr(args, "readable", False) else "compact"
    )
    media = getattr(args, "media", None)
    if media is not None and media is not False:
        result = await commands.get_media(
            id=msg_id, attachment=0 if media is True else int(media),
            extract=getattr(args, "extract", False),
            fmt=getattr(args, "format", "pipe") or "pipe", body_mode=body_mode,
        )
        if result.error:
            print(result.error)
            sys.exit(1)
        print(result.output)
        return
    if getattr(args, "extract", False):
        print("--extract needs --media")
        sys.exit(1)
    result = await commands.get_message(
        id=msg_id,
        fmt=getattr(args, "format", "pipe") or "pipe",
        body_mode=body_mode,
    )
    if result.error:
        print(result.error)
        sys.exit(1)
    print(result.output)


async def _cmd_thread(args: argparse.Namespace) -> None:
    tid = args.id
    key = getattr(args, "key", None)
    if tid.lstrip("#").isdigit():
        rt = RefTable()
        rt.load(_refs_path(key))
        resolved = rt.resolve(tid)
        if resolved is None:
            label = f"key '{key}'" if key else "global refs"
            hint = _suggest_ref_table(tid, key, cmd="thread")
            print(f"Ref {tid} not found in {label}.{hint}")
            sys.exit(1)
        tid = resolved
    result = await commands.get_thread(
        tid=tid,
        fmt=getattr(args, "format", "pipe") or "pipe",
    )
    if result.error:
        print(result.error)
        sys.exit(1)
    print(result.output)


async def _cmd_list(args: argparse.Namespace) -> None:
    key = getattr(args, "key", None)
    refs = RefTable()
    refs.load(_refs_path(key))
    threads = getattr(args, "threads", False)
    list_fn = offline.list_offline if getattr(args, "offline", False) else commands.list_messages
    result = await list_fn(
        source=getattr(args, "source", None),
        query=getattr(args, "query", None),
        count=getattr(args, "count", 20) or 20,
        fmt=getattr(args, "format", "pipe") or "pipe",
        filter=getattr(args, "filter", False),
        ref_table=refs,
        sender=getattr(args, "sender", None),
        domain=getattr(args, "domain", None),
        since=getattr(args, "since", None),
        threads=threads,
    )
    if result.error:
        print(result.error)
        return
    refs.save(_refs_path(key))
    print(result.output)
    cmd, noun = ("thread", "thread") if threads else ("get", "message")
    if key:
        print(f"→ ts4k {cmd} -k {key} N to read {noun} N")
    else:
        print(f"→ ts4k {cmd} N to read {noun} N")
    if result._continuation_hint:
        print(f"→ {result._continuation_hint}  (older messages)")


async def _cmd_draft_async(args: argparse.Namespace) -> None:
    action = getattr(args, "action", None)
    if action != "create":
        print("Usage: ts4k draft create --source S --to ADDR --subject SUBJ --body TEXT")
        return
    key = getattr(args, "key", None)
    rt = RefTable()
    rt.load(_refs_path(key))
    result = await commands.create_draft(
        source=args.source,
        to=args.to,
        subject=args.subject,
        body=args.body,
        reply_to=getattr(args, "reply_to", None),
        ref_table=rt,
    )
    print(result)


async def _cmd_send_async(args: argparse.Namespace) -> None:
    rt = RefTable()
    rt.load(_refs_path(getattr(args, "key", None)))
    print(await commands.send_message(
        source=args.source,
        body=args.body,
        check_only=args.check,
        to=args.to,
        reply_to=args.reply_to,
        ref_table=rt,
    ))

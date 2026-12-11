"""Help and skill command handlers."""

from __future__ import annotations

import argparse
import sys

from ts4k import commands
from ts4k.state import sources


def _cmd_help(args: argparse.Namespace) -> None:
    """Handle the help / h command — quick reference for commands and flags."""
    if getattr(args, "llm", False):
        print(commands.llm_help())
        return

    all_cfg = sources.list_all()

    print("ts4k — Token Saver 4000")
    print()
    print("Commands:")
    print("  whatsnew KEY [--source S] [-n N]            Check new (keyed watermarks)  [wn]")
    print("  list [--since T] [-q Q] [--source S] [-n N] [--from/--domain] [--threads]  Search [l]")
    print("  get [-k KEY] ID                             Read a message               [g]")
    print("  thread [-k KEY] TID                         Read a thread/chat           [t]")
    print("  overview [--source S] [--contact C]         Cache summary (drill-down)   [o]")
    print("  status                                      Health, stats, efficiency    [st]")
    print()
    print("  src list|add|rm                             Manage sources")
    print("  contacts link|unlink|find|list|sync         Manage contacts              [c]")
    print("  filter show|add-*|rm-*|reset                Manage filters               [f]")
    print("  preload --source S [--query Q] [--bg]       Paginate history into cache")
    print("  cache stats|clear|prune [-s S] [--stale]    Manage message cache")
    print("  auth [source|provider]                       Authenticate or validate tokens")
    print("  skill                                       Agent-oriented command reference")
    print()
    print("Calendar:")
    print("  cal [today|tomorrow|week]                   Calendar events (default: today)")
    print("  cal next [N]                                Next N events (default 10)")
    print("  cal range --from DATE --to DATE             Events in date range")
    print("  cal event REF                               Full event detail")
    print("  cal create -s S --title T --start DT --end DT  Create event")
    print("  cal update REF [--title T] [--start/--end]  Update event")
    print("  cal rsvp REF --status accepted|declined|tentative")
    print("  cal setup                                   Discover & add calendar sources")
    print()
    print("Refs:  listings assign numbers (1, 2, 3...) — use with get/thread/event/manage")
    print("       whatsnew refs accumulate per key; use get -k KEY N to resolve")
    print("       ts4k sources  shows configured source prefixes")
    print()
    print("Threads: list/whatsnew --threads  one row per thread; refs resolve to threads")
    print("         manage ACTION REF --thread  act on every message in the thread (Gmail, O365)")

    if not all_cfg:
        print()
        print("Quick setup:")
        print("  1. ts4k src add g gmail email=you@gmail.com")
        print("  2. ts4k auth g")
        print("  3. ts4k list --since 2d")


async def _cmd_skill(args: argparse.Namespace) -> None:
    """Handle the skill command — machine-readable output for Claude Code.

    Subcommands:
    - ``ts4k skill`` → tier 1 (core commands reference)
    - ``ts4k skill more`` → tier 2 (admin commands reference)
    - ``ts4k skill setup`` → context-aware setup/troubleshooting
    - ``ts4k skill install [--project]`` → install Claude Code skill file
    - ``ts4k skill <cmd> [args]`` → route to command with pipe format
    """
    subcmd = getattr(args, "subcmd", None)
    if not subcmd:
        print(commands.skill_reference("basic"))
        return

    if subcmd == "more":
        print(commands.skill_reference("more"))
        return

    if subcmd == "setup":
        print(commands.llm_help())
        return

    if subcmd == "install":
        project = getattr(args, "project", False)
        _install_skill(project=project)
        return

    argv = [subcmd] + (getattr(args, "skill_args", None) or [])
    # Force pipe format unless explicitly overridden
    if "-f" not in argv and "--format" not in argv:
        argv.extend(["-f", "pipe"])
    from ts4k.cli.parser import _build_parser  # parser imports this module
    parser = _build_parser()
    sub_args = parser.parse_args(argv)

    if not hasattr(sub_args, "func") or sub_args.func is None:
        print(f"Unknown skill subcommand: {subcmd}. Run 'ts4k skill' for command reference.")
        sys.exit(1)

    await sub_args.func(sub_args)


def _install_skill(project: bool = False) -> None:
    """Install the ts4k skill file for Claude Code."""
    from pathlib import Path

    if project:
        target_dir = Path(".claude/skills/ts")
    else:
        claude_dir = Path.home() / ".claude"
        if not claude_dir.is_dir():
            print("Error: ~/.claude/ not found. Is Claude Code installed?")
            sys.exit(1)
        target_dir = claude_dir / "skills" / "ts"

    target_file = target_dir / "SKILL.md"

    if target_file.exists():
        print(f"Warning: {target_file} already exists. Overwriting.")

    target_dir.mkdir(parents=True, exist_ok=True)
    target_file.write_text(commands.skill_template())
    print(f"Installed ts4k skill to {target_file}")

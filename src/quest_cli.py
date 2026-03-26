"""CLI for managing booking quests.

Usage (inside Docker container, via the main entrypoint)::

    # Add a quest
    docker compose run --rm butler quest add \\
        --name weekend-dinner \\
        --desc "Friday or Saturday dinner" \\
        --restaurant "Rolf & Daughters" "https://www.opentable.com/r/rolf-and-daughters-nashville" \\
        --restaurant "Noko" "https://www.opentable.com/r/noko-nashville" \\
        --dates 2026-02-13 2026-02-14 \\
        --time-range "5:00 PM" "8:00 PM" \\
        --party-size 2 \\
        --expires 2026-02-14

    # List all quests
    docker compose run --rm butler quest list

    # Cancel a quest
    docker compose run --rm butler quest cancel weekend-dinner

The quest YAML file is created in the ``quests/`` directory,
which the running daemon monitors automatically.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import yaml

from .quest import EXAMPLE_QUEST_STEM, is_ignored_quest_path

QUESTS_DIR = Path("quests")


# ── Subcommands ───────────────────────────────────────────────────────


def quest_add(args: argparse.Namespace) -> None:
    """Create a new quest YAML file."""
    QUESTS_DIR.mkdir(parents=True, exist_ok=True)

    if args.name == EXAMPLE_QUEST_STEM:
        print(
            f"Error: '{EXAMPLE_QUEST_STEM}' is reserved for the example template "
            f"({QUESTS_DIR}/{EXAMPLE_QUEST_STEM}.yaml) and is ignored by the daemon."
        )
        sys.exit(1)

    quest_data: dict = {
        "description": args.description or "",
        "party_size": args.party_size,
        "restaurants": [
            {"name": name, "url": url} for name, url in args.restaurant
        ],
        "dates": [d.isoformat() for d in args.dates],
        "time_range": args.time_range,
        "poll_interval_minutes": args.poll_interval,
        "notify": True,
    }
    if args.expires:
        quest_data["expires"] = args.expires.isoformat()

    filename = f"{args.name}.yaml"
    path = QUESTS_DIR / filename

    if path.exists():
        print(f"Error: Quest '{args.name}' already exists at {path}")
        sys.exit(1)

    with open(path, "w") as f:
        yaml.dump(quest_data, f, default_flow_style=False, sort_keys=False)

    print(f"✅ Quest '{args.name}' created at {path}")
    print()
    with open(path) as f:
        print(f.read())


def quest_list(args: argparse.Namespace) -> None:
    """List all quests by status."""
    found_any = False

    for status, directory in [
        ("ACTIVE", QUESTS_DIR),
        ("COMPLETED", QUESTS_DIR / "completed"),
        ("EXPIRED", QUESTS_DIR / "expired"),
    ]:
        if not directory.exists():
            continue
        files = sorted(directory.glob("*.yaml")) + sorted(directory.glob("*.yml"))
        files = [f for f in files if not is_ignored_quest_path(f)]
        if not files:
            continue

        found_any = True
        print(f"\n{status}:")
        for f in files:
            try:
                with open(f) as fh:
                    data = yaml.safe_load(fh)
                desc = data.get("description", "(no description)")
                restaurants = ", ".join(
                    r["name"] for r in data.get("restaurants", [])
                )
                dates = ", ".join(str(d) for d in data.get("dates", []))
                time_range = data.get("time_range", ["?", "?"])
                poll = data.get("poll_interval_minutes", 30)
                expires = data.get("expires", "never")
                enabled = data.get("enabled", True)

                print(f"  {f.stem}")
                print(f"    Description : {desc}")
                print(f"    Enabled     : {'yes' if enabled else 'no'}")
                print(f"    Restaurants : {restaurants}")
                print(f"    Dates       : {dates}")
                print(f"    Time range  : {time_range[0]} – {time_range[1]}")
                print(f"    Poll interval: {poll} min")
                print(f"    Expires     : {expires}")
            except Exception as exc:
                print(f"  {f.stem}: (error reading: {exc})")

    if not found_any:
        print("No quests found.")
        print(f"  Create one with: python -m src.main quest add --help")


def quest_cancel(args: argparse.Namespace) -> None:
    """Cancel (delete) a quest YAML file."""
    if args.name == EXAMPLE_QUEST_STEM:
        print(
            f"Error: '{EXAMPLE_QUEST_STEM}' is the example template and is ignored by the daemon. "
            "Refusing to delete it."
        )
        sys.exit(1)

    path = QUESTS_DIR / f"{args.name}.yaml"
    if not path.exists():
        path = QUESTS_DIR / f"{args.name}.yml"

    if not path.exists():
        print(f"Error: Quest '{args.name}' not found in {QUESTS_DIR}/")
        sys.exit(1)

    path.unlink()
    print(f"✅ Quest '{args.name}' cancelled (file removed)")


# ── Argument parsing ──────────────────────────────────────────────────


def _parse_date(s: str) -> date:
    """Parse an ISO date string."""
    return date.fromisoformat(s)


def quest_cli_main(argv: list[str] | None = None) -> None:
    """Entry point for the quest CLI, called from main.py."""
    parser = argparse.ArgumentParser(
        prog="restaurant-butler quest",
        description="Manage one-off booking quests",
    )
    sub = parser.add_subparsers(dest="action")

    # ── quest add ─────────────────────────────────────────────────
    add_p = sub.add_parser("add", help="Create a new quest")
    add_p.add_argument(
        "--name",
        required=True,
        help="Quest identifier (used as filename, e.g. 'weekend-dinner')",
    )
    add_p.add_argument(
        "--description",
        "--desc",
        dest="description",
        help="Human-readable description",
    )
    add_p.add_argument(
        "--restaurant",
        nargs=2,
        action="append",
        required=True,
        metavar=("NAME", "URL"),
        help='Restaurant name and OpenTable URL (repeat for multiple, in preference order)',
    )
    add_p.add_argument(
        "--dates",
        nargs="+",
        required=True,
        type=_parse_date,
        help="Target dates in ISO format (YYYY-MM-DD)",
    )
    add_p.add_argument(
        "--time-range",
        nargs=2,
        required=True,
        metavar=("START", "END"),
        help='Time range, e.g. "5:00 PM" "8:00 PM"',
    )
    add_p.add_argument(
        "--party-size",
        type=int,
        default=2,
        help="Number of guests (default: 2)",
    )
    add_p.add_argument(
        "--poll-interval",
        type=int,
        default=30,
        help="Minutes between availability checks (default: 30)",
    )
    add_p.add_argument(
        "--expires",
        type=_parse_date,
        help="Stop searching after this date (ISO format)",
    )
    add_p.set_defaults(func=quest_add)

    # ── quest list ────────────────────────────────────────────────
    list_p = sub.add_parser("list", help="List all quests (active, completed, expired)")
    list_p.set_defaults(func=quest_list)

    # ── quest cancel ──────────────────────────────────────────────
    cancel_p = sub.add_parser("cancel", help="Cancel (delete) a quest")
    cancel_p.add_argument("name", help="Quest identifier to cancel")
    cancel_p.set_defaults(func=quest_cancel)

    args = parser.parse_args(argv)
    if not args.action:
        parser.print_help()
        sys.exit(1)
    args.func(args)

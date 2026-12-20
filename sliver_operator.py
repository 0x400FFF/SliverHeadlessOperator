#!/usr/bin/env python3
"""
Sliver headless operator -- entry point.

Runs a set of tasks once per host, triggered by session connections. Logic lives
in operator_core.py; this file only resolves configuration and wires things up.

Usage:
    python sliver_operator.py                 # run (config + db from cwd)
    python sliver_operator.py --list          # show the tasks that would run
    python sliver_operator.py --status        # show per-host dedup state
    python sliver_operator.py --forget HOST   # re-run everything on one host

Configuration, all relative to the current directory unless you override it:
    operator.cfg   Sliver client config (from `sliver-server operator -n ...`)
    operator.db    dedup state, created on first run
    tasks.py       optional; define TASKS to replace the defaults

tasks.py example:

    from operator_core import Task

    TASKS = [
        Task("whoami"),
        Task("uname", "-sr"),
        Task("uname", "-r", store="kernel"),
    ]
"""

import argparse
import asyncio
import importlib.util
import logging
import os
import sqlite3
import sys

from operator_core import HostOperator, default_tasks

log = logging.getLogger("sliver_operator")

DEFAULT_CONFIG = "operator.cfg"
DEFAULT_DB = "operator.db"
DEFAULT_TASKS = "tasks.py"

TASKS_HELP = """\
define TASKS in tasks.py, e.g.

    from operator_core import Task, custom_task

    def describe(sess, ctx):
        return f"kernel={ctx.get('kernel', 'unknown')}"

    TASKS = [
        Task("uname", "-r", store="kernel"),
        custom_task("describe", describe, store="description"),
    ]
"""


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="sliver_operator",
        description="Run tasks once per host as Sliver sessions connect.",
        epilog=TASKS_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "-c", "--config", default=DEFAULT_CONFIG,
        help=f"Sliver client config (default: ./{DEFAULT_CONFIG})",
    )
    p.add_argument(
        "-d", "--db", default=DEFAULT_DB,
        help=f"dedup state database (default: ./{DEFAULT_DB})",
    )
    p.add_argument(
        "-t", "--tasks", default=None,
        help=f"python file defining TASKS (default: ./{DEFAULT_TASKS} if present)",
    )
    p.add_argument(
        "--only", metavar="KEY", action="append", default=None,
        help="run only these task keys (repeatable); bypasses the dedup skip "
             "for the keys you name, so use --forget for a clean re-run",
    )
    p.add_argument(
        "--forget", metavar="HOST_UUID", action="append", default=None,
        help="clear dedup state for a host (repeatable) then exit",
    )
    p.add_argument("--list", action="store_true", help="list task keys and exit")
    p.add_argument("--status", action="store_true", help="show dedup state and exit")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return p.parse_args(argv)


def die(message: str, *hints: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    for hint in hints:
        print(f"  {hint}", file=sys.stderr)
    raise SystemExit(2)


def resolve(path: str, what: str, *fallbacks: str) -> str:
    """Resolve a path relative to cwd, falling back to other known locations."""
    if os.path.isfile(path):
        return path
    for candidate in fallbacks:
        if os.path.isfile(candidate):
            return candidate
    looked = "\n  ".join([path, *fallbacks])
    die(
        f"cannot find {what}",
        f"looked in:\n  {looked}",
        f"generate one with:  sliver-server operator -n <name> -l <server-ip>",
    )


def load_tasks(explicit: str | None) -> list:
    """Load TASKS from an explicit path, ./tasks.py, or the built-in defaults."""
    if explicit:
        path = resolve(explicit, "tasks file")
    elif os.path.isfile(DEFAULT_TASKS):
        path = DEFAULT_TASKS
        log.info("loaded tasks from ./%s", DEFAULT_TASKS)
    else:
        return default_tasks()

    spec = importlib.util.spec_from_file_location("user_tasks", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, "TASKS"):
        die(f"{path} does not define TASKS")
    return list(module.TASKS)


def select_tasks(tasks: list, only: list | None) -> list:
    if not only:
        return tasks
    wanted = set(only)
    known = {t.task_key for t in tasks}
    missing = wanted - known
    if missing:
        die(f"unknown task key(s): {', '.join(sorted(missing))}",
            f"available: {', '.join(sorted(known))}")
    return [t for t in tasks if t.task_key in wanted]


def cmd_list(tasks: list) -> None:
    for t in tasks:
        print(t.task_key)


def cmd_status(db_path: str) -> None:
    if not os.path.isfile(db_path):
        print(f"no state yet ({db_path} does not exist)")
        return
    db = sqlite3.connect(db_path)
    rows = db.execute(
        "SELECT host_uuid, task_key, ran_at FROM completed_tasks "
        "ORDER BY host_uuid, task_key"
    ).fetchall()
    if not rows:
        print("no completed tasks recorded yet")
        return
    hosts: dict[str, list] = {}
    for host, key, at in rows:
        hosts.setdefault(host, []).append((key, at))
    for host, entries in hosts.items():
        print(f"{host}  ({len(entries)} tasks)")
        for key, at in entries:
            print(f"    {key:24} {at} UTC")
    print(f"\n{len(rows)} task runs across {len(hosts)} host(s)")
    db.close()


def cmd_forget(db_path: str, hosts: list) -> None:
    if not os.path.isfile(db_path):
        die(f"no state yet ({db_path} does not exist)")
    db = sqlite3.connect(db_path)
    for host in hosts:
        cur = db.execute(
            "DELETE FROM completed_tasks WHERE host_uuid = ? OR host_uuid LIKE ?",
            (host, host + "%"),
        )
        print(f"cleared {cur.rowcount} task(s) for {host}")
    db.commit()
    db.close()


async def run(args: argparse.Namespace, tasks: list) -> None:
    # Imported here so --list/--status/--forget work without a Sliver server or
    # a valid config -- useful for inspecting state on a box with no network.
    from sliver import SliverClient, SliverClientConfig

    config = SliverClientConfig.parse_config_file(args.config)
    client = SliverClient(config)
    await client.connect()

    version = await client.version()
    log.info(
        "connected to %s (sliver %s.%s.%s)",
        client.target, version.Major, version.Minor, version.Patch,
    )
    log.info("%d task(s) armed: %s", len(tasks), ", ".join(t.task_key for t in tasks))

    operator = HostOperator(client, args.db, tasks)
    try:
        await operator.run()
    finally:
        operator.close()


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
    )

    if args.status:
        cmd_status(args.db)
        return 0
    if args.forget:
        cmd_forget(args.db, args.forget)
        return 0

    tasks = load_tasks(args.tasks)
    tasks = select_tasks(tasks, args.only)

    if args.list:
        cmd_list(tasks)
        return 0

    if not tasks:
        die("no tasks to run", "define TASKS in ./tasks.py or drop --only")

    args.config = resolve(args.config, "Sliver client config")
    try:
        asyncio.run(run(args, tasks))
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

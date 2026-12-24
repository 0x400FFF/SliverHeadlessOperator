"""
Tasks the headless operator runs once per host.

Task() is a command plus its arguments. Each argument is one literal value,
exactly as you would pass it to a shell:

    Task("uname", "-sr")
    Task("sh", "-c", "echo out; echo err >&2")

store="name" saves a command's stdout in a per-host variable. Later
custom_task() functions can read it from ctx:

    Task("uname", "-r", store="kernel")

    def describe(sess, ctx):
        return f"kernel={ctx.get('kernel', 'unknown')}"

    custom_task("describe", describe, store="description")

task arguments.
Task arguments themselves are literal; ctx is not substituted into them.
Use custom_task() when a later command needs an earlier value.

custom_task() runs Python instead of one command. Return a string to log/store
it, or return a dict to set several variables at once. Functions may be sync
or async.

Fileless tasks stage a local executable in a memfd. For interpreted scripts,
add interpreter="sh" / "python3" / ... so the local file is passed to that
interpreter via -c instead (no target file is written).

Each task runs once per host. operator.db remembers what already ran; use
--forget <host-uuid> to re-run a host.
"""

from operator_core import Task, custom_task


def describe(sess, ctx):
    """Return a summary built from variables collected by earlier tasks."""
    kernel = ctx.get("kernel", "unknown")
    uid = ctx.get("uid", "unknown")
    return f"kernel={kernel} uid={uid}"


TASKS = [
    # Plain commands: output is logged.
    Task("hostname"),
    Task("uname", "-sr"),

    # Store stdout in per-host variables for later tasks.
    Task("uname", "-r", store="kernel"),
    Task("id", "-u", store="uid"),

    # Python task: return a string and store it in ctx["description"].
    custom_task("describe", describe, store="description"),

    # Redirect output to files on the target as well as logging it.
    Task("whoami", stdout="/tmp/whoami.out", stderr="/tmp/whoami.err"),

    # Fileless: stage a payload in an anonymous memfd and exec it. Linux only.
    # Task("./payloads/probe", "--verbose", fileless=True, stdout="/tmp/probe.log"),

    # Background: return the pid immediately.
    # Task("scanner", "-q", background=True, stdout="/tmp/scan.log"),

    # Fileless execution: stage the payload (local to the operator host) into
    # an anonymous memfd on the target and exec it without writing to disk.
    # Linux-only; non-Linux hosts self-skip this task.
    Task("./payloads/probe", "--verbose", fileless=True, stdout="/tmp/probe.log"),

    # Fileless interpreted script: run a local script through interpreter's
    # -c instead of a memfd (sh/bash/fish/ash/python support -c).
    # Task("./payloads/probe.py", "arg", fileless=True, interpreter="python3"),
]
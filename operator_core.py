#!/usr/bin/env python3
"""
Core logic for the Sliver headless operator.

Everything here is importable and testable without touching configuration:
    - Task          what to run, and its dedup identity
    - exec_cmd      Execute with redirect/background control
    - MemfileRunner fileless execution via memfd (Linux)
    - HostOperator  event-driven, once-per-host orchestration + dedup store

The CLI lives in sliver_operator.py. To add your own automation, write a
tasks.py next to it that defines TASKS (see the module docstring there).
"""

import asyncio
import inspect
import logging
import os
import shlex
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from sliver import InteractiveSession, SliverClient
from sliver.pb.sliverpb import sliver_pb2
from grpc import RpcError

log = logging.getLogger("sliver_operator")

# Per-host scratch space. Tasks read and write it by name; it is created fresh
# for each host run and discarded when the run finishes.
Context = Dict[str, Any]

# How many hosts we talk to at once. Keeps a session flood from stampeding the
# server while still letting slow hosts run in parallel.
MAX_CONCURRENT_HOSTS = 4

# Per-command server-side timeout. Anything under 1s gets floored to 30s by the
# server (server/rpc/rpc.go), so we want this comfortably above that.
COMMAND_TIMEOUT = 120


def _format_os_error(exc: OSError) -> str:
    """Render an OSError concisely, without a traceback."""
    message = exc.strerror or str(exc)
    if exc.filename is not None and str(exc.filename) not in message:
        message = f"{message}: {exc.filename}"
    return message


def _format_rpc_error(exc: RpcError) -> str:
    """Render a gRPC RpcError concisely, without a traceback."""
    code = exc.code() if hasattr(exc, "code") else None
    details = exc.details() if hasattr(exc, "details") else ""
    name = getattr(code, "name", None) or (str(code) if code is not None else "")
    message = f"RPC {name}" if name else "RPC error"
    if details:
        message = f"{message}: {details}"
    return message


class FixedTimeoutSession(InteractiveSession):
    """InteractiveSession with the nanosecond timeout bug patched.

    sliver-py's _request() writes `self.timeout - 1` straight into
    commonpb.Request.Timeout, which is a nanosecond field. With the default
    timeout of 60 that puts 59 *nanoseconds* on the wire, which the server
    silently floors to its 30s minimum -- so big transfers die at 30s while
    the client is still waiting for its own 60s deadline.

    Keeping self.timeout in seconds means the asyncio deadline stays correct;
    we only fix the wire encoding.
    """

    def _request(self, pb):
        pb.Request.SessionID = self._session.ID
        pb.Request.Timeout = int(self.timeout * 1e9) - 1
        return pb


@dataclass(init=False)
class Task:
    """One command to run once per host.

        Task("uname", "-sr")
        Task("sh", "-c", "echo out; echo err >&2")
        Task("uname", "-r", store="kernel")

    Every argument after the command is one literal argv element. There is no
    string splitting or shell parsing, so quoting is whatever the target
    program expects.

    store="name" saves the command's stdout in the per-host ctx under "name"
    (leading/trailing whitespace stripped). For background=True it saves the
    pid instead. If the command exits non-zero and default is set, default is
    stored instead.

    With fileless=True and interpreter="sh" (or python3, bash, fish, ash, ...),
    the local payload is read as UTF-8 text and run as
    `<interpreter> -c <script> *args` instead of being staged in a memfd.
    """

    path: str
    args: Tuple[str, ...]
    stdout: str
    stderr: str
    background: bool
    fileless: bool
    interpreter: str
    is_ioc: bool
    key: str
    store: str
    default: str

    def __init__(
        self,
        path: str,
        *args: str,
        stdout: str = "",
        stderr: str = "",
        background: bool = False,
        fileless: bool = False,
        interpreter: str = "",
        key: str = "",
        store: str = "",
        default: str = "",
        is_ioc: bool = True,
    ) -> None:
        if not isinstance(path, str):
            raise TypeError(f"Task() path must be a string, got {type(path).__name__}")
        for arg in args:
            if not isinstance(arg, str):
                raise TypeError(
                    f"Task() argument must be a string, got {arg!r} "
                    f"({type(arg).__name__})"
                )
        if not isinstance(interpreter, str):
            raise TypeError(
                f"Task() interpreter must be a string, got {type(interpreter).__name__}"
            )
        if interpreter and not fileless:
            raise ValueError("Task() interpreter= requires fileless=True")
        self.path = path
        self.args = args
        self.stdout = stdout
        self.stderr = stderr
        self.background = background
        self.fileless = fileless
        self.interpreter = interpreter
        self.is_ioc = is_ioc
        self.key = key
        self.store = store
        self.default = default

    @property
    def task_key(self) -> str:
        """Dedup identity. Persisted in the state DB, so keep it stable."""
        cmd = shlex.join([self.path, *self.args])
        if self.interpreter:
            cmd += f" [interpreter={self.interpreter}]"
        if not self.store:
            return self.key or cmd
        # Include store so renaming the variable re-runs the task instead of
        # skipping it and leaving ctx without the new name.
        return self.key or f"{cmd} [store={self.store}]"

    async def run(self, sess: InteractiveSession, ctx: Context) -> str:
        if self.fileless:
            if getattr(sess, "_session", None) is not None and sess.os.lower() != "linux":
                return f"skipped: fileless is Linux-only (host is {sess.os})"
            result = await MemfileRunner(
                self.path, is_ioc=self.is_ioc, interpreter=self.interpreter
            ).run(
                sess,
                args=list(self.args),
                stdout_path=self.stdout,
                stderr_path=self.stderr,
                background=self.background,
            )
        else:
            result = await exec_cmd(
                sess,
                self.path,
                *self.args,
                stdout_path=self.stdout,
                stderr_path=self.stderr,
                background=self.background,
            )

        if self.store:
            if self.background:
                value = str(result.pid) if result.ok else self.default
            else:
                value = result.stdout.strip() if result.ok else self.default
            ctx[self.store] = value
            if not result.ok and not self.default:
                log.warning(
                    "task %s exited %s; stored empty string in %r",
                    self.task_key,
                    result.status,
                    self.store,
                )
        return str(result)


def custom_task(
    key: str,
    fn: Callable[[InteractiveSession, Context], Any],
    *,
    store: str = "",
    default: str = "",
) -> "TaskLike":
    """Task that runs arbitrary Python and can save its result in ctx.

    fn may be sync or async and receives (session, ctx). Return a string to
    log it and, when store is set, save it; return a dict to merge several
    values into ctx; return None to log/save nothing.

        def describe(sess, ctx):
            return f"kernel={ctx.get('kernel', 'unknown')}"

        TASKS = [custom_task("describe", describe, store="description")]

    Use a dict return for multiple variables, not store+dict.
    """
    return _CustomTask(key, fn, store=store, default=default)


class _CustomTask:
    def __init__(
        self,
        key: str,
        fn: Callable[[InteractiveSession, Context], Any],
        store: str = "",
        default: str = "",
    ) -> None:
        self.task_key = key
        self._fn = fn
        self.store = store
        self.default = default

    async def run(self, sess: InteractiveSession, ctx: Context) -> Optional[str]:
        # Allow a plain sync callable -- no need to force async def for a
        # tiny computation.
        result = self._fn(sess, ctx)
        if inspect.isawaitable(result):
            result = await result

        if isinstance(result, dict):
            ctx.update(result)
            summary = ", ".join(f"{k}={v}" for k, v in sorted(result.items()))
            if self.store:
                log.warning(
                    "custom_task %s returned a dict; ignoring store=%s "
                    "(return a string instead, or omit store)",
                    self.task_key,
                    self.store,
                )
            return f"{self.task_key} -> {summary}"

        if self.store:
            value = self.default if result is None else result
            if not isinstance(value, str):
                value = str(value)
            ctx[self.store] = value
            return f"{self.store}={value}"

        return None if result is None else str(result)


@dataclass
class ExecResult:
    """Outcome of an Execute RPC.

    A non-zero exit code is NOT an RPC failure -- the implant reports it in
    Status and leaves Response.Err empty (handlers.go:1225). So callers that
    only check Response.Err will treat `exit 1` as success.
    """

    status: int
    pid: int
    stdout: str
    stderr: str
    backgrounded: bool = False

    @property
    def ok(self) -> bool:
        return self.status == 0

    def __str__(self) -> str:
        if self.backgrounded:
            return f"backgrounded pid={self.pid}"
        body = self.stdout or self.stderr or "(no output)"
        tail = f" exit={self.status}" if self.status else ""
        return f"{body.strip()}{tail}"


async def exec_cmd(
    sess: InteractiveSession,
    path: str,
    *args: str,
    stdout_path: str = "",
    stderr_path: str = "",
    background: bool = False,
) -> ExecResult:
    """Execute on the target, with optional output redirection.

    sliver-py's own execute() only exposes `output` (capture in memory); the
    redirect paths and backgrounding are only reachable through the stub, so we
    build the request ourselves.

    Output redirection semantics, from the implant:
      - Foreground with Stdout/Stderr set: the RPC tees the stream, so you get
        the bytes back in the response AND a file on the target (handlers.go:1190).
      - Background with Stdout/Stderr set: startExecuteChild os.Create()s each
        path and hands them to the child, then returns the pid immediately
        (execute_children.go:75). Note os.Create truncates, so reusing a path
        clobbers the previous run.
      - Background with no paths: no capture at all. The implant only captures
        when `Output && !Background` (handlers.go:1185), so the child's output
        goes to the implant's own inherited stdout.
    """
    resp = await sess._stub.Execute(
        sess._request(
            sliver_pb2.ExecuteReq(
                Path=path,
                Args=list(args),
                Output=not background,
                Stdout=stdout_path,
                Stderr=stderr_path,
                Background=background,
            )
        ),
        timeout=sess.timeout,
    )
    if resp.Response.Err:
        raise RuntimeError(f"execute {path}: {resp.Response.Err}")
    return ExecResult(
        status=resp.Status,
        pid=resp.Pid,
        stdout=resp.Stdout.decode(errors="replace"),
        stderr=resp.Stderr.decode(errors="replace"),
        backgrounded=background,
    )


async def shell(sess: InteractiveSession, exe: str, *args: str) -> str:
    """Run a command and return its output as a task result string."""
    return str(await exec_cmd(sess, exe, *args))


class MemfileRunner:
    """Fileless execution: stage an ELF into an anonymous memfd and exec it.

    The three RPCs this needs (MemfilesList/Add/Rm) are absent from the stubs
    sliver-py ships -- they predate them -- so this calls the RPC stub directly.
    Same for Chmod. Regenerate the stubs against a current checkout first (see
    scripts/setup.sh).

    Sequence mirrors what an operator types by hand:
        memfiles add                  -> fd
        upload  /proc/self/fd/<fd>    <- payload
        chmod   /proc/self/fd/<fd> 0755
        execute /proc/self/fd/<fd>

    Every task handler runs as a goroutine inside the implant process, so
    /proc/self is the implant's own pid and resolves to the same fd across all
    four calls.

    Linux only -- the memfiles handlers are registered solely in
    implant/sliver/handlers/handlers_linux.go, so other OSes answer with
    UnknownMessageType.
    """

    def __init__(
        self,
        payload_path: str,
        is_ioc: bool = True,
        interpreter: str = "",
    ):
        self.payload_path = payload_path
        self.is_ioc = is_ioc
        self.interpreter = interpreter

    async def run(
        self,
        sess: InteractiveSession,
        args: Optional[List[str]] = None,
        mode: str = "0755",
        stdout_path: str = "",
        stderr_path: str = "",
        background: bool = False,
    ) -> ExecResult:
        with open(self.payload_path, "rb") as fh:
            payload = fh.read()

        if self.interpreter:
            # Scripts do not execute reliably from a memfd path: the kernel
            # hands the path to the interpreter, which then has to reopen it
            # (and the memfd may be close-on-exec). Pass the script text to
            # the interpreter via -c instead; nothing is staged on the target.
            script = payload.decode("utf-8")
            return await exec_cmd(
                sess,
                self.interpreter,
                "-c",
                script,
                *(args or []),
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                background=background,
            )

        stub = sess._stub

        added = await stub.MemfilesAdd(
            sess._request(sliver_pb2.MemfilesAddReq()), timeout=sess.timeout
        )
        if added.Response.Err:
            raise RuntimeError(f"memfiles add: {added.Response.Err}")

        fd = added.Fd
        path = f"/proc/self/fd/{fd}"
        try:
            # Straight to the stub: sliver-py's upload() has no Overwrite
            # parameter, and we need it. The memfd already exists from
            # MemfilesAdd, so the implant's overwrite guard
            # (handlers.go:1067) rejects the write without this flag.
            up = await stub.Upload(
                sess._request(
                    sliver_pb2.UploadReq(
                        Path=path, Data=payload, IsIOC=self.is_ioc, Overwrite=True
                    )
                ),
                timeout=sess.timeout,
            )
            if up.Response.Err:
                raise RuntimeError(f"upload to {path}: {up.Response.Err}")

            # chmod follows the /proc symlink and lands on the memfd inode.
            # Without the exec bit the execve below is refused. Safe to do after
            # the upload: memfd_create gives the inode owner rwx, so reopening
            # it by path for writing above works without any chmod.
            ch = await stub.Chmod(
                sess._request(sliver_pb2.ChmodReq(Path=path, FileMode=mode)),
                timeout=sess.timeout,
            )
            if ch.Response.Err:
                raise RuntimeError(f"chmod {path}: {ch.Response.Err}")

            return await exec_cmd(
                sess,
                path,
                *(args or []),
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                background=background,
            )
        finally:
            # Closes the fd in the implant. Safe even after a completed exec --
            # the child holds its own reference to the inode. Also safe for a
            # backgrounded run: the child already holds the inode open.
            try:
                await stub.MemfilesRm(
                    sess._request(sliver_pb2.MemfilesRmReq(Fd=fd)),
                    timeout=sess.timeout,
                )
            except OSError as exc:
                log.error(
                    "failed to close memfd %s on implant: %s",
                    fd,
                    _format_os_error(exc),
                )
            except RpcError as exc:
                log.error(
                    "failed to close memfd %s on implant: %s",
                    fd,
                    _format_rpc_error(exc),
                )
            except Exception:
                log.exception("failed to close memfd %s on implant", fd)

    async def list_memfiles(self, sess: InteractiveSession) -> str:
        """Debug helper: show the memfd-backed descriptors the implant holds."""
        res = await sess._stub.MemfilesList(
            sess._request(sliver_pb2.MemfilesListReq()), timeout=sess.timeout
        )
        if res.Response.Err:
            raise RuntimeError(f"memfiles list: {res.Response.Err}")
        names = [f.Name for f in res.Files if f.Name != "."]
        return f"{len(names)} memfd(s): {' '.join(names)}" if names else "(none)"


TaskLike = Union[Task, "_CustomTask"]


def default_tasks() -> List[Task]:
    """Baseline tasks used when you have not supplied a tasks.py."""
    return [
        Task("whoami"),
        Task("hostname"),
        Task("pwd"),
    ]


class HostOperator:
    """Runs a task list once per host, driven by server events.

    Dedup is keyed on the implant's host UUID (Session.UUID), never the session
    ID: the server mints a fresh random session ID on every registration, so
    keying on that would re-run everything on each reconnect.
    """

    def __init__(self, client: SliverClient, db_path: str, tasks: List[TaskLike]):
        self.client = client
        self.tasks = tasks
        # Per-host variables, reused across reconnects within this process. A
        # task that stores a value and a later task that fails will not lose
        # that value when the host reconnects and retries.
        self._ctx: Dict[str, Context] = {}
        # One lock per host UUID. A reconnecting implant can briefly have two
        # live sessions; without this both would run the tasks and the second
        # set of side effects would land even though the DB dedup only records
        # after the fact.
        self._host_locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._slots = asyncio.Semaphore(MAX_CONCURRENT_HOSTS)
        self._db = sqlite3.connect(db_path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS completed_tasks ("
            "  host_uuid TEXT NOT NULL,"
            "  task_key  TEXT NOT NULL,"
            "  ran_at    TEXT NOT NULL DEFAULT (datetime('now')),"
            "  PRIMARY KEY (host_uuid, task_key)"
            ")"
        )
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    def _done(self, host_uuid: str, task_key: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM completed_tasks WHERE host_uuid = ? AND task_key = ?",
            (host_uuid, task_key),
        ).fetchone()
        return row is not None

    def _mark_done(self, host_uuid: str, task_key: str) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO completed_tasks (host_uuid, task_key) VALUES (?, ?)",
            (host_uuid, task_key),
        )
        self._db.commit()

    async def handle_session_connected(self, session_pb) -> None:
        host_uuid = session_pb.UUID
        # The server assigns a random UUID when the implant sends an
        # unparseable one, so this is always populated. The guard is belt and
        # braces -- without it we'd collapse every such host into one bucket.
        if not host_uuid:
            log.warning("session %s has no host UUID, skipping", session_pb.ID)
            return

        if all(self._done(host_uuid, t.task_key) for t in self.tasks):
            log.info("all tasks already ran for host %s, skipping", host_uuid)
            return

        async with self._slots:
            async with self._host_locks[host_uuid]:
                await self._run_tasks(host_uuid, session_pb)

    async def _run_tasks(self, host_uuid: str, session_pb) -> None:
        log.info("running tasks for host %s (%s)", host_uuid, session_pb.Hostname)
        # Pass the protobuf Session we already have instead of re-fetching it.
        sess = FixedTimeoutSession(session_pb, self.client._channel, timeout=COMMAND_TIMEOUT)
        # Reuse variables from a previous attempt in this process so a retry
        # after a partial failure does not lose earlier stores. A full operator
        # restart still starts fresh; see the README caveat.
        ctx = self._ctx.setdefault(host_uuid, {})

        for task in self.tasks:
            if self._done(host_uuid, task.task_key):
                log.debug(
                    "skipping %s for host %s (already done)", task.task_key, host_uuid
                )
                continue

            # One failed task must not abandon the rest, so we record each
            # success individually. A host that keeps failing a task retries it
            # on the next connection instead of being written off entirely.
            try:
                output = await task.run(sess, ctx)
            except OSError as exc:
                log.error(
                    "task %s failed for host %s: %s",
                    task.task_key,
                    host_uuid,
                    _format_os_error(exc),
                )
                continue
            except RpcError as exc:
                log.error(
                    "task %s failed for host %s: %s",
                    task.task_key,
                    host_uuid,
                    _format_rpc_error(exc),
                )
                continue
            except Exception:
                log.exception("task %s failed for host %s", task.task_key, host_uuid)
                continue

            self._mark_done(host_uuid, task.task_key)

            if output is None:
                continue
            if isinstance(output, dict):
                # A task returning a dict populates context silently -- useful
                # when the values are for later tasks, not for the log.
                ctx.update(output)
                log.info(
                    "[%s] -> %s",
                    task.task_key,
                    ", ".join(f"{k}={v}" for k, v in sorted(output.items())),
                )
            else:
                log.info("[%s] %s", task.task_key, str(output).replace("\n", " | ")[:2000])

    async def run(self) -> None:
        log.info("waiting for new sessions")
        async for event in self.client.on("session-connected"):
            if event.Session is None:
                continue
            # Don't await inline: a slow host shouldn't stall the event stream
            # and make us miss the sessions behind it.
            asyncio.create_task(self.handle_session_connected(event.Session))

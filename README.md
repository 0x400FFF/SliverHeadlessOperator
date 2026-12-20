# Sliver headless operator

Runs a set of commands **once per host**, automatically, as Sliver sessions
connect. Linux targets only.

Written against [Sliver](https://github.com/BishopFox/sliver) 1.8.0 and
[sliver-py](https://github.com/moloch--/sliver-py) 0.0.19, with the protobuf
stubs regenerated from the separate Sliver checkout at `../sliver` (or
`$SLIVER_SRC`) by the Nix derivation in `default.nix`.

---

## 1.8.0 baseline

The sibling `../sliver` checkout and the generated stubs are expected to
match the Nix flake's 1.8.0 main-branch revision (`42770b9`); upstream has no
v1.8.0 release tag yet (latest release 1.7.9). The RPCs/handlers this operator
uses are byte-identical to 1.7.7. 1.8.0 adds hostmetrics RPCs and newer
embedded toolchains, none of which this operator uses. The live checks below
were originally run on 1.7.7; re-run them against 1.8.0 before relying on them.

---

## Quick start

The Sliver checkout is split out of this repo. `scripts/setup.sh` builds the
stubs with the Nix derivation in `default.nix`, then installs them into the
local, ignored `pylibs/` directory. This repo tracks source only.

```bash
nix-shell                                    # python + grpcio, built from nixpkgs
./scripts/setup.sh                           # uses ../sliver by default

cp /path/to/your/operator.cfg .              # from: sliver-server operator -n <name> -l <ip>
$EDITOR tasks.py                             # define TASKS

python sliver_operator.py
```

Use `./scripts/setup.sh --sliver /path/to/sliver` (or `SLIVER_SRC=...`) if the
Sliver checkout is not the sibling `../sliver`.

Everything resolves relative to the current directory:

| path | what |
|---|---|
| `operator.cfg` | Sliver client config — certs, token, server address |
| `operator.db`  | dedup state, created on first run |
| `tasks.py`     | optional; define `TASKS` to replace the defaults |

---

## Defining tasks

`tasks.py` is a working example; copy or edit it to define `TASKS`. A `Task`
is a command plus its arguments. Each argument after the command is one
literal value, exactly as you would pass it to a shell:

```python
from operator_core import Task

TASKS = [
    Task("whoami"),
    Task("uname", "-sr"),
    Task("sh", "-c", "echo out; echo err >&2"),
    Task("id", stdout="/tmp/id.out", stderr="/tmp/id.err"),

    # fileless: stage a payload in an anonymous memfd and exec it
    Task("./payloads/probe", "--verbose", fileless=True, stdout="/tmp/probe.log"),

    # background: return the pid immediately
    Task("scanner", "-q", background=True, stdout="/tmp/scan.log"),
]
```

| field | meaning |
|---|---|
| `path` | command on the target (or payload path when `fileless=True`) |
| `args` | one argument per value; no string splitting or shell parsing |
| `stdout` / `stderr` | if set, also write to that path **on the target** |
| `background` | start and return the pid instead of waiting |
| `fileless` | memfd staging + exec, leaves no file on disk. Linux only |
| `store` | save stdout (or pid for `background=True`) in a per-host variable |
| `default` | value stored by `store` if the command exits non-zero |
| `key` | override the dedup identity (defaults to the command, plus `store` if set) |

Each task runs **once per host**. The dedup identity defaults to the command
string, so you rarely need `key=`. If you set `store`, the variable name is
part of the identity, so renaming it re-runs the task.

### Variables

`store="name"` puts a command's stdout into `ctx["name"]` for the rest of that
host's run. The value is stdout with leading/trailing whitespace stripped;
for a background task it is the pid instead. Task arguments themselves are
literal — `ctx` is not substituted into them — so use a later `custom_task()`
when a command needs an earlier value:

```python
from operator_core import Task, custom_task

def describe(sess, ctx):
    kernel = ctx.get("kernel", "unknown")
    uid = ctx.get("uid", "unknown")
    return f"kernel={kernel} uid={uid}"

TASKS = [
    Task("uname", "-r", store="kernel"),
    Task("id", "-u", store="uid"),
    custom_task("describe", describe, store="description"),
]
```

`custom_task(key, fn, store=...)` runs Python instead of one command. `fn`
receives the target session and the per-host `ctx`; it may be sync or async.
Return a string to log it and store it when `store` is set; return a dict to
set several variables at once; return `None` to log/save nothing. Don't set
`store` when returning a dict.

If a command exits non-zero and no `default` is set, `store` saves an empty
string and the operator logs a warning. Set `default=` when a non-zero exit is
expected and acceptable.

Variables are kept in memory per host for the life of the operator process;
restarting the operator starts them empty. Custom logic that runs commands or
branches can be added later; for now, `custom_task()` is mainly for deriving
values from variables.

---

## Commands

```bash
python sliver_operator.py                  # run
python sliver_operator.py --list           # show task keys
python sliver_operator.py --status         # per-host dedup state
python sliver_operator.py --forget <uuid>  # re-arm one host (prefixes work)
python sliver_operator.py --only uname     # just one task
python sliver_operator.py -v               # debug logging
```

`--list`, `--status` and `--forget` work with **no server and no config** —
`sliver` is imported lazily, so you can inspect state on an air-gapped box.

---

## Layout

| file | role |
|---|---|
| `sliver_operator.py` | entry point — CLI, config resolution, wiring |
| `operator_core.py`   | `Task`, `exec_cmd`, `MemfileRunner`, `HostOperator` |
| `tasks.py`           | yours — drop in a file defining `TASKS` |
| `shell.nix`          | python + grpcio from nixpkgs |
| `default.nix`        | Nix derivation that generates the stubs from Sliver protos |
| `scripts/setup.sh`   | installs sliver-py, builds the Nix generator, installs stubs |
| `scripts/generate_protos.py` | protoc/import rewrite used by `default.nix` |
| `pylibs/`            | local sliver-py install + generated stubs (ignored) |

`../sliver` is the separate Sliver checkout; it is not part of this repo.
Generated stubs are build artifacts and are not committed.

---

## How it works

```
Events gRPC stream ──► HostOperator.handle_session_connected
                          │
                          ├─ dedup check  (operator.db, keyed on host UUID)
                          ├─ per-host asyncio.Lock  (reconnect races)
                          └─ for each task not yet done:
                                 exec_cmd ──► Execute RPC
                                               └─ Session.Request ──► Envelope ──► implant
```

**Dedup is keyed on the implant's host UUID, never the session ID.** The server
mints a *fresh random session ID on every registration*
(`server/core/sessions.go:354`), so keying on that re-runs everything on each
reconnect. Verified: session `29dc465f…` → `3db64c6c…` with host UUID
`0941450a…` unchanged across a reconnect.

A per-host lock is held across the whole task run. A reconnecting implant can
briefly have two live sessions; the DB's `PRIMARY KEY` would stop double
*recording* but not double *executing*, so the lock is what actually prevents
duplicate side effects.

Each task is recorded on its own success, so one failure doesn't write the host
off — it retries on the next connection.

---

## Environment notes

### Why Nix

`grpcio` ships Cython extension modules that link `libstdc++` at runtime. On
NixOS the manylinux wheels from PyPI either can't find a compatible
`libstdc++` or pick up an ABI-incompatible one and die with
`*** stack smashing ***`. Pulling grpcio from nixpkgs means it's built against
this system's toolchain, so the C++ ABI always matches.

`scripts/setup.sh` installs sliver-py with `--no-deps --target pylibs` —
`--no-deps` is what stops pip pulling the broken manylinux wheel back in.

Verified in the current nix-shell: `grpcio 1.85.1 | protobuf 7.36.2 | python 3.14.10` (nixpkgs floats; rerun `setup.sh`/`--list` after updating nixpkgs).

### Regenerating stubs

sliver-py ships stubs generated in 2023 against upstream Sliver. They're stale
two ways: they predate ~70 RPCs (including the memfiles ones), and they were
built by a protoc old enough that protobuf ≥ 4 can't load them.

`./scripts/setup.sh` installs sliver-py, builds the generator with the Nix
derivation in `default.nix`, runs it against `../sliver/protobuf` (or the
`--sliver`/`SLIVER_SRC` checkout), and copies the result into ignored
`pylibs/sliver/pb`. The derivation uses `grpcio-tools` from the same
`<nixpkgs>` as `shell.nix`. You can also build it directly:

```bash
nix-build default.nix --arg sliverProto ../sliver/protobuf --no-out-link
```

**Regeneration fixes missing RPCs, not stale field references.** sliver-py's
high-level methods still break where the current proto removed a field — see
below.

---

## sliver-py gotchas worked around

These are real, hit during development. All are in Sliver server/impl code, not
in this project.

| symptom | cause | here |
|---|---|---|
| every command dies at ~30s | `_request()` writes `timeout - 1` into `commonpb.Request.Timeout`, a **nanosecond** field; 60 becomes 59ns, floored to the server's 30s minimum | `FixedTimeoutSession` |
| `Execute` has no `.Output` | that's a field on the **request**; response is `Status/Stdout/Stderr/Pid` | `ExecResult` |
| non-zero exit reads as success | implant puts exit code in `Status` and leaves `Response.Err` empty | `ExecResult.ok` |
| upload rejected: *"exists, but the overwrite flag was not set"* | `UploadReq.Overwrite` defaults to false; memfds already exist from `MemfilesAdd` | `MemfileRunner` sets `Overwrite=True` |
| `start_mtls_listener()` raises `ValueError` | sets `Persistent` on `MTLSListenerReq`; that field no longer exists | call the stub directly |
| `implant_builds()` isn't a protobuf | returns `dict[str, ImplantConfig]` | noted |

Anything not in this table will likely bite too — sliver-py's high-level layer
drifts from the current protos in both directions.

---

## Verified behaviour

Originally verified against Sliver 1.7.7 on a Debian 13 / kernel 6.12 target;
the 1.8.0 core handlers/protos used here are identical, and the stubs are now
generated from 1.8.0. Re-run these checks on 1.8.0 before relying on them.

- **Fileless exec works.** A freestanding `-nostdlib -static` binary staged into
  a memfd reported `/proc/self/exe -> /memfd:… (deleted)` — no disk artifact,
  exit 0, stderr captured, fd cleaned up afterwards. `MFD_CLOEXEC` and the
  `execve` on `/proc/self/fd/N` path compose fine on this kernel.
- **Redirects** write the file on the target *and* return the bytes.
- **Background** returns a pid and leaves the child running after the memfd is
  closed.
- **Dedup** skips on reconnect; adding a new task runs only the new one.
- **Task variables work end-to-end.** `Task(..., store="name")` feeds a later
  `custom_task(..., store="...")`, and dedup still skips on reconnect. Tested
  against the local 1.7.9 server (the 1.8.0 server is not running).

Use a `-nostdlib -static` payload when testing memfd staging — it isolates the
exec question from loader/ABI issues.

---

## Scope

Linux only. `Task` always sends `ExecuteReq`; `ExecuteWindowsReq` (with
`UseToken` / `HideWindow`) is not wired up. The memfiles handlers aren't
registered on non-Linux implants, so `fileless=True` self-skips elsewhere.

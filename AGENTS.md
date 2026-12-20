# AGENTS.md

Sliver headless operator — runs a command set once per host as sessions connect.
Linux targets. See `README.md` for usage; this file is what you can't infer.

Baseline: Sliver 1.8.0 (Nix flake main, commit `42770b9`); the sibling
`../sliver` checkout and the generated stubs in `pylibs/sliver/pb` match it.
The RPCs/handlers used here are identical to 1.7.7; 1.8.0 adds hostmetrics
RPCs and newer toolchains.

## Environment: Nix is mandatory

**Everything runs under `nix-shell`.** `python` outside it has no grpcio:

```
ModuleNotFoundError: No module named 'grpc'
```

**Never `pip install grpcio` on this box.** The PyPI manylinux wheels link
`libstdc++` at runtime and this NixOS host has no ABI-compatible one — you get
`*** stack smashing detected ***` at import, or if you "fix" it by pointing
`LD_LIBRARY_PATH` at some other libstdc++ (e.g. a flatpak runtime), you get the
same crash from an ABI mismatch. grpcio comes from nixpkgs, built against this
system's toolchain. Don't work around this; use the shell.

```bash
nix-shell                                    # python 3.14 + grpcio, PYTHONPATH=./pylibs
./scripts/setup.sh                           # uses ../sliver by default
python sliver_operator.py
```

`scripts/setup.sh --sliver /path/to/sliver` (or `SLIVER_SRC=...`) overrides the
checkout path.

`shellHook` puts `./pylibs` on `PYTHONPATH`. Don't `sys.path` hack around that.

`nix-shell` resolves `shell.nix` from the **current directory**, so enter it from
the project root or pass the path: `nix-shell /path/to/shell.nix`. The shellHook's
`PYTHONPATH` is `$PWD/pylibs`, so running the operator from somewhere else won't
find the stubs.

## Regenerating stubs

`../sliver` is the separate Sliver checkout; `pylibs/` is the local sliver-py
install plus **regenerated** protobuf stubs. Neither is source — never
hand-edit `pylibs/`.

`./scripts/setup.sh` builds the generator with Nix (`default.nix`), runs it
against `../sliver/protobuf` (or `--sliver`/`SLIVER_SRC`), and copies the
result into `pylibs/sliver/pb`. Rerun it whenever the Sliver protos change,
including after pulling the `../sliver` checkout. It must run inside
`nix-shell` (for pip/grpc); the generation step itself is `nix-build`.

**Regeneration adds missing RPCs; it does not fix stale field references in
sliver-py's high-level methods.** Those still break against current protos —
see below.

## sliver-py traps

Verified failures. All are upstream, not ours. When a sliver-py convenience
method raises `ValueError`/`AttributeError` on a field, the field was renamed or
removed upstream — bypass it and call `sess._stub.<Method>()` directly.

| symptom | cause | use instead |
|---|---|---|
| every command dies at ~30s | `_request()` writes `timeout - 1` into `commonpb.Request.Timeout`, a **nanosecond** field → 60 becomes 59ns → server floors to its 30s minimum | `FixedTimeoutSession` |
| `Execute` has no `.Output` | that's on the **request**; response is `Status/Stdout/Stderr/Pid` | `ExecResult` |
| non-zero exit looks like success | implant sets `Status`, leaves `Response.Err` empty | check `.ok` |
| upload: *"exists, but the overwrite flag was not set"* | `UploadReq.Overwrite` defaults false; memfds already exist | `MemfileRunner` sets `Overwrite=True` |
| `start_mtls_listener()` → `ValueError` | sets `Persistent` on `MTLSListenerReq`; field removed upstream | `sess._stub.StartMTLSListener` |
| `implant_builds()` isn't a protobuf | returns `dict[str, ImplantConfig]` | noted |

Expect more of these; the high-level layer drifts in both directions.

## Invariants — these look like bugs, they're not

**Dedup keys on `Session.UUID`, never `Session.ID`.** The server mints a fresh
random session ID on *every* registration (`sliver/server/core/sessions.go:354`),
so keying on session ID re-runs every task on each reconnect. If you "simplify"
this, dedup breaks silently.

**A per-host `asyncio.Lock` is held across the whole task run.** The DB
`PRIMARY KEY` stops double-*recording* but not double-*executing*. A reconnecting
implant briefly has two live sessions; without the lock, duplicate side effects.

**Tasks record individually on success**, not as a batch — one failure retries
that task next connection instead of writing the host off.

**`background=True` with no `stdout`/`stderr` captures nothing** — the implant
only captures when `Output && !Background`. And `os.Create` truncates, so reusing
a redirect path clobbers the prior run.

## Scope

Linux only. `Task` sends `ExecuteReq`; `ExecuteWindowsReq` (`UseToken`,
`HideWindow`) is not wired up. `fileless=True` self-skips off Linux — memfiles
handlers are registered only in `handlers_linux.go`.

## Task authoring

User-facing task definitions live in `tasks.py` (or any file passed with `-t`).
Keep the API beginner-friendly:

- `Task("cmd", "arg", ...)` — literal argv, no shlex splitting or shell parsing.
- `Task(..., store="var")` — store stdout (or the pid for `background=True`)
  in the per-host context; `default=` is used on non-zero exit.
- `custom_task(key, fn, store=...)` — `fn` may be sync or async, receives
  `(sess, ctx)`, and returns a string (store it), a dict (merge into ctx), or
  `None` (nothing).
- Task variables are per-host and kept in memory for the operator process; a
  full restart starts them empty.

See README "Defining tasks" for the beginner example. Do not reintroduce a
string `args` field or a separate `capture()` helper; that caused ambiguity.

## Verifying changes

No test suite. Verification is live-implant:

```bash
python sliver_operator.py --status                     # dedup state, no server needed
python sliver_operator.py --list                       # task keys, no server needed
python sliver_operator.py --forget <uuid-prefix>       # re-arm a host
python sliver_operator.py &                            # then restart the implant
```

`--list` / `--status` / `--forget` deliberately work with **no server and no
config** (lazy `sliver` import; config resolution is never reached) — use them
to inspect state on an air-gapped box.

Use a `-nostdlib -static` test payload when checking memfd staging; it isolates
the exec question from loader/ABI issues.

## Secrets

`operator.cfg` holds a client private key, cert and API token **in plaintext**.
`.gitignore` excludes it. This directory is a git repo: keep `operator.cfg`,
`operator.db`, and `pylibs/` ignored, and don't commit them.

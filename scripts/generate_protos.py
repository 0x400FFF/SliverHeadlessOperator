#!/usr/bin/env python3
"""Generate sliver-py protobuf stubs from a Sliver checkout.

The output layout matches pylibs/sliver/pb: one directory per proto package,
with __init__.py files. This is what the Nix derivation in default.nix builds;

scripts/setup.sh copies the result into pylibs/sliver/pb.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

PACKAGES = ("commonpb", "sliverpb", "clientpb", "dnspb")
SERVICES_PROTO = Path("rpcpb") / "services.proto"


def run_protoc(proto_in: Path, out: Path, extra: list[str], protos: list[Path]) -> None:
    cmd = [
        sys.executable,
        "-m",
        "grpc_tools.protoc",
        "-I",
        str(proto_in),
        f"--python_out={out}",
        f"--pyi_out={out}",
        *extra,
        *(str(p) for p in protos),
    ]
    subprocess.run(cmd, check=True)


def rewrite_imports(gen: Path) -> None:
    """protoc emits `from commonpb import ...`; the installed package is
    sliver.pb.<pkg>, so rewrite those to relative imports.

    This mirrors the old setup.sh heredoc, but as a testable script.
    """
    for path in gen.rglob("*_pb2*.py*"):
        if not path.is_file():
            continue
        text = path.read_text()
        depth = len(path.relative_to(gen).parts) - 1
        rel = "." * (depth + 1)

        for pkg in ("commonpb", "sliverpb", "clientpb", "dnspb"):
            text = re.sub(
                rf"^from {pkg} import (\w+)",
                rf"from {rel}{pkg} import \1",
                text,
                flags=re.M,
            )

        text = text.replace("commonpb.common_pb2", f"{rel}commonpb.common_pb2")
        text = text.replace("sliverpb.sliver_pb2", f"{rel}sliverpb.sliver_pb2")
        text = text.replace("clientpb.client_pb2", f"{rel}clientpb.client_pb2")
        text = text.replace("dnspb.dns_pb2", f"{rel}dnspb.dns_pb2")
        path.write_text(text)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proto-dir", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    args = parser.parse_args()

    proto_in = args.proto_dir
    out = args.out_dir

    if not proto_in.is_dir():
        print(f"error: proto directory not found: {proto_in}", file=sys.stderr)
        return 1

    if out.exists():
        if any(out.iterdir()):
            print(f"error: output directory is not empty: {out}", file=sys.stderr)
            return 1
    else:
        out.mkdir(parents=True)

    for pkg in PACKAGES:
        protos = sorted((proto_in / pkg).glob("*.proto"))
        if not protos:
            print(f"error: no .proto files in {proto_in / pkg}", file=sys.stderr)
            return 1
        run_protoc(proto_in, out, [], protos)

    services = proto_in / SERVICES_PROTO
    if not services.is_file():
        print(f"error: missing {services}", file=sys.stderr)
        return 1
    run_protoc(proto_in, out, [f"--grpc_python_out={out}"], [services])

    rewrite_imports(out)

    for pkg in (*PACKAGES, "rpcpb"):
        (out / pkg / "__init__.py").write_text("")

    print(f"generated protobuf stubs into {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
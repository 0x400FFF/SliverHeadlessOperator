#!/usr/bin/env bash
# Regenerates the sliver-py protobuf stubs from a local Sliver checkout.
#
# sliver-py ships stubs generated in 2023 against upstream Sliver. Two problems:
#   1. They predate ~70 RPCs, including the memfiles ones we need.
#   2. They were built by an old protoc and are not loadable by protobuf >= 4.
# So we regenerate every time rather than patching.
#
# Run inside `nix-shell`.
set -euo pipefail

SLIVER_SRC="${SLIVER_SRC:?set SLIVER_SRC to your sliver checkout}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIB="$HERE/pylibs"

if [ ! -d "$SLIVER_SRC/protobuf" ]; then
  echo "no protobuf/ under $SLIVER_SRC" >&2
  exit 1
fi

echo "==> installing sliver-py (no deps: grpcio comes from nix)"
python -m pip install -q --no-deps --target "$LIB" --upgrade sliver-py

echo "==> regenerating stubs from $SLIVER_SRC/protobuf"
GEN="$(mktemp -d)"
PROTO_IN="$SLIVER_SRC/protobuf"

# Generate in dependency order; protoc resolves the cross-imports from -I.
for pkg in commonpb sliverpb clientpb dnspb; do
  python -m grpc_tools.protoc \
    -I "$PROTO_IN" \
    --python_out="$GEN" --pyi_out="$GEN" \
    "$PROTO_IN/$pkg"/*.proto
done
python -m grpc_tools.protoc \
  -I "$PROTO_IN" \
  --python_out="$GEN" --pyi_out="$GEN" \
  --grpc_python_out="$GEN" \
  "$PROTO_IN/rpcpb/services.proto"

echo "==> rewriting flat imports to package-relative"
# protoc emits `from commonpb import common_pb2`; the installed package lays the
# four proto packages out as sliver.pb.<pkg>, so they have to be relative.
python - "$GEN" <<'PY'
import pathlib, re, sys
gen = pathlib.Path(sys.argv[1])
for path in gen.rglob("*_pb2*.py*"):
    text = path.read_text()
    for pkg in ("commonpb", "sliverpb", "clientpb", "dnspb"):
        depth = len(path.relative_to(gen).parts) - 1
        rel = "." * (depth + 1)
        # import form: from commonpb import common_pb2
        text = re.sub(
            rf"^from {pkg} import (\w+)", rf"from {rel}{pkg} import \1", text, flags=re.M
        )
        # dotted form: commonpb.common_pb2.X
        text = text.replace(f"{pkg}.common_pb2", f"{rel}{pkg}.common_pb2")
        text = text.replace(f"{pkg}.sliver_pb2", f"{rel}{pkg}.sliver_pb2")
        text = text.replace(f"{pkg}.client_pb2", f"{rel}{pkg}.client_pb2")
        text = text.replace(f"{pkg}.dns_pb2", f"{rel}{pkg}.dns_pb2")
    path.write_text(text)
PY

echo "==> installing stubs into $LIB/sliver/pb"
rm -rf "$LIB/sliver/pb"
mkdir -p "$LIB/sliver/pb"
cp -r "$GEN"/* "$LIB/sliver/pb/"

for pkg in commonpb sliverpb clientpb dnspb rpcpb; do
  : > "$LIB/sliver/pb/$pkg/__init__.py"
done

rm -rf "$GEN"
echo "==> done"

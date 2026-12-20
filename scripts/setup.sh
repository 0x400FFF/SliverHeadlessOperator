#!/usr/bin/env bash
# Install sliver-py into ./pylibs and regenerate its protobuf stubs.
#
# The Sliver checkout is split out of this repo by default:
#
#   operator-headless/
#     headless/   <- this repo
#     sliver/     <- separate Sliver checkout
#
# Default protos: ../sliver/protobuf. Override with --sliver DIR or
# SLIVER_SRC=DIR. Generation itself is a Nix derivation (default.nix); this
# script installs sliver-py and copies the generated stubs into pylibs.
#
# Run inside `nix-shell`.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/setup.sh [--sliver DIR]

Install sliver-py into ./pylibs and regenerate the protobuf stubs from a
Sliver checkout.

Default Sliver checkout: ../sliver (sibling of this project).
Override with: --sliver DIR or SLIVER_SRC=DIR.
EOF
}

SLIVER_ARG=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --sliver)
      [ "$#" -ge 2 ] || { echo "error: --sliver needs a directory" >&2; exit 2; }
      SLIVER_ARG="$2"
      shift 2
      ;;
    --sliver=*)
      SLIVER_ARG="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIB="${PYLIBS:-$HERE/pylibs}"

make_writable() {
  if [ -d "$1" ]; then
    chmod -R u+w "$1" 2>/dev/null || true
  fi
}

if [ -n "$SLIVER_ARG" ]; then
  SLIVER="$SLIVER_ARG"
elif [ -n "${SLIVER_SRC:-}" ]; then
  SLIVER="$SLIVER_SRC"
elif [ -d "$HERE/../sliver/protobuf" ]; then
  SLIVER="$HERE/../sliver"
elif [ -d "$HERE/sliver/protobuf" ]; then
  SLIVER="$HERE/sliver"
else
  echo "error: no Sliver checkout found." >&2
  echo "looked for \$SLIVER_SRC, $HERE/../sliver, and $HERE/sliver" >&2
  echo "pass --sliver /path/to/sliver or set SLIVER_SRC." >&2
  exit 1
fi

if [ ! -d "$SLIVER" ]; then
  echo "error: Sliver checkout not found: $SLIVER" >&2
  exit 1
fi
SLIVER="$(cd "$SLIVER" && pwd)"

if [ ! -d "$SLIVER/protobuf" ]; then
  echo "error: no protobuf/ under $SLIVER" >&2
  exit 1
fi

if ! command -v nix-build >/dev/null 2>&1; then
  echo "error: nix-build not found; run this under nix-shell or with Nix installed" >&2
  exit 1
fi

if ! python -c 'import pip' >/dev/null 2>&1; then
  echo "error: python/pip not available; run this under nix-shell" >&2
  exit 1
fi

echo "==> Sliver protos: $SLIVER/protobuf"
if git -C "$SLIVER" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "    commit: $(git -C "$SLIVER" rev-parse --short HEAD)"
fi

echo "==> installing sliver-py (no deps: grpcio comes from nix)"
make_writable "$LIB/sliver"
python -m pip install -q --no-deps --target "$LIB" --upgrade sliver-py

echo "==> generating stubs with Nix"
GEN="$(nix-build --no-out-link --arg sliverProto "$SLIVER/protobuf" "$HERE/default.nix")"
if [ -z "$GEN" ] || [ ! -d "$GEN" ]; then
  echo "error: protobuf generation failed" >&2
  exit 1
fi

echo "==> installing stubs into $LIB/sliver/pb"
rm -rf "$LIB/sliver/pb"
mkdir -p "$LIB/sliver/pb"
cp -r "$GEN"/. "$LIB/sliver/pb/"
chmod -R u+w "$LIB/sliver/pb"

if git -C "$HERE" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  if ! git -C "$HERE" check-ignore -q pylibs/sliver/pb; then
    echo "warning: pylibs/sliver/pb is not git-ignored; generated stubs may get committed." >&2
  fi
fi

echo "==> done"
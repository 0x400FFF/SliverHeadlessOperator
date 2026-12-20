{ pkgs ? import <nixpkgs> { } }:

# Why this exists instead of a plain venv + pip install:
#
# grpcio ships Cython extension modules that link against libstdc++ at runtime.
# On NixOS the manylinux wheels from PyPI either can't find a compatible
# libstdc++ or pick up an ABI-incompatible one and die with "stack smashing
# detected". Pulling grpcio/grpcio-tools/protobuf from nixpkgs instead means
# they are built against this system's own toolchain, so the C++ ABI always
# matches.
#
# sliver-py is not in nixpkgs, so it gets pip-installed with --no-deps --target
# into ./pylibs. --no-deps is the important part: it stops pip from pulling the
# broken manylinux grpcio wheel on top of the nix one.
pkgs.mkShell {
  name = "sliver-operator";

  packages = [
    (pkgs.python3.withPackages (ps: with ps; [ grpcio grpcio-tools protobuf pip setuptools wheel ]))
    pkgs.protobuf
  ];

  shellHook = ''
    export PYTHONPATH="$PWD/pylibs''${PYTHONPATH:+:$PYTHONPATH}"
    export PATH="$PWD/pylibs/bin:$PATH"

    if [ ! -d pylibs/sliver ]; then
      echo "sliver-py not found in ./pylibs -- run scripts/setup.sh"
    fi
  '';
}

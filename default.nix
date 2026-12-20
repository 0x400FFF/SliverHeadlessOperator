# Build the Python protobuf stubs used by pylibs/sliver/pb from a Sliver
# protobuf checkout. The output is laid out like pylibs/sliver/pb.
#
#   nix-build default.nix --arg sliverProto ../sliver/protobuf
#
# scripts/setup.sh wraps this with the sliver-py install/copy step.
{ sliverProto ? ../sliver/protobuf }:
let
  pkgs = import <nixpkgs> {};
  python = pkgs.python3.withPackages (ps: [ ps.grpcio-tools ]);
in
pkgs.stdenv.mkDerivation {
  pname = "sliver-proto-gen";
  version = "1.8.0";

  src = ./scripts;
  buildInputs = [ python ];

  buildPhase = ''
    runHook preBuild
    python3 "$src/generate_protos.py" \
      --proto-dir "${sliverProto}" \
      --out-dir "$out"
    runHook postBuild
  '';
}
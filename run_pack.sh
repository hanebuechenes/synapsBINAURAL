#!/usr/bin/env bash
set -euo pipefail
ROOT="$HOME/synaps_binaural_render"
BIN="$ROOT/build/synaps_binaural_render"
OUT="$ROOT/out"
DST="/mnt/nfs/musik/1MIXES/binaural"
DUR="${1:-1800}"

for cfg in "$ROOT"/profiles/*.json; do
  [ -e "$cfg" ] || continue
  "$BIN" --config "$cfg" --out-dir "$OUT" --duration-override "$DUR" --flac --move-to "$DST"
done

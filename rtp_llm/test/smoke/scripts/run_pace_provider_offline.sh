#!/usr/bin/env bash
set -euo pipefail
scripts=$(cd -- "$(dirname -- "$0")" && pwd)
cd -- "$scripts/../../../.."
cache_dir=${PACE_SMOKE_CACHE_DIR:-$HOME/.cache/rtp-llm/pace-smoke}
python3 "$scripts/prepare_pace_smoke.py" "$cache_dir"
startup=(--batch)
if [[ -n ${BAZEL_OUTPUT_USER_ROOT:-} ]]; then startup+=("--output_user_root=$BAZEL_OUTPUT_USER_ROOT"); fi
exec "${BAZEL:-bazelisk}" "${startup[@]}" test --config=pace_provider_offline --distdir="$cache_dir/distfiles" \
    "$@" //rtp_llm/test/smoke:remote_cache_pace_provider_offline

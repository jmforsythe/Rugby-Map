#!/usr/bin/env bash
# Per-season CI: distances, then maps ∥ match_day while pyramid PNGs run one-at-a-time,
# then per-map share images (og.jpg / og-portrait.jpg).
# rugby.distances writes data/rugby/distance_cache/<season>.json (official league travel
# stats: OSRM routed km/min when the committed global cache exists, else Haversine).
# deploy.yml packs that file into the season tarball for custom_map at assemble time.
# Parallel pyramid_image --png launches multiple Chromium instances and causes runner
# OOM / Playwright screenshot timeouts (especially pyramid_All_Leagues).
# Full PNGs: pyramid + pyramid_All_Leagues (+ *_Labels). Other stems: *.preview.png only.
# --skip-all-leagues-regen on the per-competition loop avoids re-rasterising the (large,
# slow) All Leagues diagram once per merit competition; the --pyramid-all-leagues-only
# pass below does that once, after every competition has been rendered.
# Set PYRAMID_RASTER_CACHE_RESTORED=1 (deploy.yml) to skip raster when cache is valid.
set -euo pipefail

SEASON="${1:?usage: ci_rugby_season.sh YYYY-YYYY}"

python -m rugby.distances --season="$SEASON"

pids=()
fail=0

run_bg() {
  "$@" &
  pids+=("$!")
}

run_pyramid() {
  if ! "$@"; then
    fail=1
  fi
}

run_bg python -m rugby.maps --no-debug --season="$SEASON" --production

if [[ -d "data/rugby/fixture_data/$SEASON" ]]; then
  run_bg python -m rugby.match_day --season="$SEASON" --production
fi

if [[ "${PYRAMID_RASTER_CACHE_RESTORED:-0}" == "1" ]]; then
  echo "Pyramid raster cache hit for ${SEASON} — skipping Playwright export"
else
  run_pyramid python -m rugby.pyramid_image --season="$SEASON" --png --png-scale 2 --no-interactive-on-warnings
  run_pyramid python -m rugby.pyramid_image --womens --season="$SEASON" --png --png-scale 2 --no-interactive-on-warnings

  merit_comps=()
  if find "data/rugby/league_data/$SEASON/merit" -mindepth 2 -name "*.json" -print -quit 2>/dev/null | grep -q .; then
    mapfile -t merit_comps < <(
      python -c "from rugby.pyramid_image import discover_merit_competitions as d; print('\n'.join(d('${SEASON}')))" | tr -d '\r'
    )
    for comp in "${merit_comps[@]}"; do
      [[ -n "$comp" ]] || continue
      run_pyramid python -m rugby.pyramid_image --merit "$comp" --season="$SEASON" --png --png-scale 2 --no-interactive-on-warnings --skip-all-leagues-regen
    done
    run_pyramid python -m rugby.pyramid_image --pyramid-all-leagues-only --season="$SEASON" --png --png-scale 2 --no-interactive-on-warnings
  fi
fi

for pid in "${pids[@]}"; do
  if ! wait "$pid"; then
    fail=1
  fi
done

# Share images last, once no other Chromium is running. Unchanged maps reuse
# images from _og_image_cache/<season> (restored/saved by deploy.yml).
if [[ "$fail" == "0" ]]; then
  python -m rugby.og_images --season="$SEASON" --cache-dir _og_image_cache --workers 3
fi

exit "$fail"

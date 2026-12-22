#!/usr/bin/env bash
# Per-season CI (deploy.yml runs rugby.distances first): maps ∥ match_day while pyramid
# PNGs run one-at-a-time, then per-map share images (og.jpg / og-portrait.jpg).
# SEASON_MAPS_DIGEST set: restore maps + match_day output from rugby.season_ci_cache.
# Pyramid PNGs come from rugby.pyramid_ci_cache where the SVG is unchanged; Chromium is
# installed only when a pyramid or share image actually needs rendering.
# Parallel pyramid_image --png launches multiple Chromium instances and causes runner
# OOM / Playwright screenshot timeouts (especially pyramid_All_Leagues).
# Full PNGs: pyramid + pyramid_All_Leagues (+ *_Labels). Other stems: *.preview.png only.
# --skip-all-leagues-regen on the per-competition loop avoids re-rasterising the (large,
# slow) All Leagues diagram once per merit competition; the --pyramid-all-leagues-only
# pass below does that once, after every competition has been rendered.
set -euo pipefail

SEASON="${1:?usage: ci_rugby_season.sh YYYY-YYYY}"
RASTER_CACHE="_pyramid_raster_cache/${SEASON}"
OG_CACHE="_og_image_cache"

pids=()
fail=0
chromium_ready=0

run_bg() {
  "$@" &
  pids+=("$!")
}

ensure_chromium() {
  if [[ "$chromium_ready" == "1" ]]; then
    return 0
  fi
  pip install --quiet "playwright>=1.40"
  # --with-deps runs apt-get, whose mirrors occasionally stall for 15+ minutes.
  for attempt in 1 2; do
    if timeout 300 python -m playwright install chromium --with-deps; then
      chromium_ready=1
      return 0
    fi
    echo "Chromium install attempt ${attempt} failed"
  done
  return 1
}

run_pyramids() {
  local rc=0
  local common=(--season="$SEASON" --png --png-scale 2 --no-interactive-on-warnings
    --raster-cache-dir "$RASTER_CACHE" "$@")
  python -m rugby.pyramid_image "${common[@]}" || rc=1
  python -m rugby.pyramid_image --womens "${common[@]}" || rc=1
  if [[ "$has_merit" == "1" ]]; then
    local comp
    for comp in "${merit_comps[@]}"; do
      [[ -n "$comp" ]] || continue
      python -m rugby.pyramid_image --merit "$comp" "${common[@]}" --skip-all-leagues-regen || rc=1
    done
    python -m rugby.pyramid_image --pyramid-all-leagues-only "${common[@]}" || rc=1
  fi
  return "$rc"
}

has_merit=0
merit_comps=()
if find "data/rugby/league_data/$SEASON/merit" -mindepth 2 -name "*.json" -print -quit 2>/dev/null | grep -q .; then
  has_merit=1
  mapfile -t merit_comps < <(
    python -c "from rugby.pyramid_image import discover_merit_competitions as d; print('\n'.join(d('${SEASON}')))" | tr -d '\r'
  )
fi

maps_restored=0
if [[ -n "${SEASON_MAPS_DIGEST:-}" ]] \
  && python -m rugby.season_ci_cache restore "$SEASON" --digest "$SEASON_MAPS_DIGEST"; then
  maps_restored=1
else
  run_bg python -m rugby.maps --no-debug --season="$SEASON" --production
  if [[ -d "data/rugby/fixture_data/$SEASON" ]]; then
    run_bg python -m rugby.match_day --season="$SEASON" --production
  fi
fi

rm -f "$RASTER_CACHE/misses.txt"
run_pyramids --raster-cache-offline || fail=1
if [[ -s "$RASTER_CACHE/misses.txt" ]]; then
  echo "Rasterising $(wc -l < "$RASTER_CACHE/misses.txt") changed pyramid diagram(s)"
  rm -f "$RASTER_CACHE/misses.txt"
  if ensure_chromium; then
    run_pyramids || fail=1
  else
    fail=1
  fi
else
  echo "Every pyramid SVG for ${SEASON} matches a cached raster — Chromium not needed"
fi
python -m rugby.pyramid_ci_cache prune "$RASTER_CACHE"

for pid in "${pids[@]}"; do
  if ! wait "$pid"; then
    fail=1
  fi
done

# Before og_images, which patches each map's index.html.
if [[ "$fail" == "0" && "$maps_restored" == "0" && -n "${SEASON_MAPS_DIGEST:-}" ]]; then
  python -m rugby.season_ci_cache save "$SEASON" --digest "$SEASON_MAPS_DIGEST"
fi

# Share images last, once no other Chromium is running. Unchanged maps reuse
# images from _og_image_cache/<season> (restored/saved by deploy.yml).
if [[ "$fail" == "0" ]]; then
  pending="$(python -m rugby.og_images --season="$SEASON" --cache-dir "$OG_CACHE" --count-pending)"
  if [[ "$pending" == "0" ]] || ensure_chromium; then
    python -m rugby.og_images --season="$SEASON" --cache-dir "$OG_CACHE" --workers 3
  else
    fail=1
  fi
fi

exit "$fail"

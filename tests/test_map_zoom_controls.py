"""Map pages expose quarter-step Leaflet zoom and a zoom stepper UI."""

from __future__ import annotations

import tempfile
from pathlib import Path

import folium

from core.basemap_tiles import CARTO_TILE_URL_LIGHT, folium_carto_attribution
from core.map_builder import MAP_ZOOM_DELTA, MAP_ZOOM_SNAP, MapConfig, _build_base_map


def test_build_base_map_emits_fractional_leaflet_zoom_options() -> None:
    config = MapConfig(title="Zoom test", color_palette=["#336699"])
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "map.html"
        m = _build_base_map(config)
        m.save(out)
        html = out.read_text(encoding="utf-8")

    assert '"zoomSnap": 0.25' in html
    assert '"zoomDelta": 0.25' in html
    assert MAP_ZOOM_SNAP == 0.25
    assert MAP_ZOOM_DELTA == 0.25


def test_map_header_includes_zoom_stepper_script_and_styles() -> None:
    config = MapConfig(title="Zoom test", color_palette=["#336699"])
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "map.html"
        m = _build_base_map(config)
        m.save(out)
        html = out.read_text(encoding="utf-8")

    assert "rugby-zoom-stepper" in html
    assert "rugbyZoomStepper" in html
    assert "applyMapZoomOptions" in html
    assert "rugbyStepZoom" in html
    assert "7x</span>" in html
    assert "leaflet-control-zoom" in html
    assert '"zoomControl": false' in html


def test_match_day_map_constructor_accepts_quarter_step_zoom() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "matchday.html"
        m = folium.Map(
            location=[52.5, -1.5],
            zoom_start=7,
            tiles=None,
            zoom_snap=MAP_ZOOM_SNAP,
            zoom_delta=MAP_ZOOM_DELTA,
        )
        folium.TileLayer(
            tiles=CARTO_TILE_URL_LIGHT,
            attr=folium_carto_attribution(),
            control=False,
        ).add_to(m)
        m.save(out)
        html = out.read_text(encoding="utf-8")

    assert '"zoomSnap": 0.25' in html


def test_map_markers_defer_real_team_images_until_after_render() -> None:
    config = MapConfig(
        title="Zoom test",
        color_palette=["#336699"],
        fallback_icon_url="https://example.com/fallback.svg",
    )
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "deferred-images.html"
        m = _build_base_map(config)
        m.save(out)
        html = out.read_text(encoding="utf-8")

    assert "data-crest-url" in html
    assert 'querySelectorAll("[data-crest-url]:not([data-crest-ready])")' in html
    assert "batchSize = 16" in html
    assert "requestAnimationFrame" in html
    assert "rugby-map-presentation-ready" in html
    assert "rugbyLoadedCrests" in html
    assert "rugbyCrestClusterInner" in html
    assert "rugbyCrestsEnabled" in html
    assert "rugbyRefreshMarkerClusters" in html
    assert "rugbyClusterIconCache" in html
    assert "clusterRefreshPending" in html
    assert "primeCrestStyleRules" in html
    assert "rugby-crest-marker" in html
    for forbidden in (
        "rugbyReapplyKnownCrests",
        "hookCrestResync",
        "classList.add(ensureCrestStyleRule",
    ):
        assert forbidden not in html, f"reintroduced {forbidden!r}"


def test_custom_map_template_defers_team_images_until_after_render() -> None:
    custom_map_path = (
        Path(__file__).resolve().parents[1] / "rugby" / "custom_map_assets" / "index.html"
    )
    html = custom_map_path.read_text(encoding="utf-8")

    assert "data-crest-url" in html
    assert 'querySelectorAll("[data-crest-url]:not([data-crest-ready])")' in html
    assert "const batchSize = 16" in html
    assert "requestAnimationFrame" in html
    assert "rugby-map-presentation-ready" in html
    assert "rugbyLoadedCrests" in html
    assert "rugbyCrestsEnabled" in html
    assert "rugbyRefreshMarkerClusters" in html
    assert "rugbyClusterIconCache" in html
    assert "rugby-crest-marker" in html
    assert "renderTerritories(cachedAllPlaced, finishMapPresentation)" in html
    assert "mapPresentationPending" in html
    assert "PRESENTATION_FALLBACK_MS" in html
    const_pos = html.index("const PRESENTATION_FALLBACK_MS")
    timeout_pos = html.index("}, PRESENTATION_FALLBACK_MS);")
    assert const_pos != -1 and timeout_pos != -1
    assert (
        const_pos < timeout_pos
    ), "PRESENTATION_FALLBACK_MS must be declared before setTimeout uses it"


def test_hatch_pane_renders_with_svg_while_map_prefers_canvas() -> None:
    """Canvas cannot paint ``url(#pattern)`` fills, so merit stripes need SVG."""
    from core.map_builder import HATCH_PANE

    m = _build_base_map(MapConfig(title="t", color_palette=["#000000"]))
    html = m.get_root().render()

    assert "preferCanvas" in html
    assert f"._paneRenderers['{HATCH_PANE}'] = L.svg({{pane: '{HATCH_PANE}'}});" in html


def test_custom_map_widens_vector_renderer_buffer_for_panning() -> None:
    custom_map_path = (
        Path(__file__).resolve().parents[1] / "rugby" / "custom_map_assets" / "index.html"
    )
    html = custom_map_path.read_text(encoding="utf-8")

    assert "L.Canvas.mergeOptions({ padding: 3 })" in html
    assert "vectorRenderer = L.canvas({ padding: 3 })" in html
    assert "preferCanvas: true" in html
    assert "renderer: vectorRenderer" in html
    assert "map._renderer.options.padding = 3" in html


def test_territory_loader_prefetches_before_leaflet_init() -> None:
    from core.map_builder import _get_territory_loader_script

    script = _get_territory_loader_script("territories.json", "abc123def456")
    assert "territoryDataPromise" in script
    assert "territories.json?v=abc123def456" in script
    assert "fetchTerritories(0)" in script
    assert "rugby-map-presentation-ready" in script
    assert "rugbyMarkFoliumBootComplete" in script
    assert "foliumBootComplete" in script
    assert "GROUPS_PER_FRAME" in script
    assert "applyTerritoriesProgressive" in script
    assert "PRESENTATION_FALLBACK_MS" in script
    assert "presentationReadySent" in script


def test_territory_render_waits_for_folium_boot_before_applying() -> None:
    """Rendering must be gated on the boot hook, not a wall-clock retry budget.

    The sidecar fetch can resolve while the parser is still blocked on the
    vendor <script> tags, so polling for layer variables raced the boot script
    on large maps (see the repeated fixes in git history).
    """
    from core.map_builder import _get_territory_loader_script

    script = _get_territory_loader_script("territories.json", "abc123def456")
    assert "if (!cachedLayers || !foliumBootComplete) return;" in script
    assert "MAX_RENDER_ATTEMPTS" not in script
    assert "refetchSidecarAfterMismatch" in script


def test_inject_territory_boot_hook_appends_to_folium_boot_script() -> None:
    from core.map_builder import _inject_territory_boot_hook

    with tempfile.TemporaryDirectory() as tmp:
        html_path = Path(tmp) / "map.html"
        html_path.write_text(
            "<script>\nvar marker_cluster_abc123 = L.markerClusterGroup({});\n"
            "var fg = L.featureGroup({});\n"
            "fg.addTo(map_1);\n"
            "</script>",
            encoding="utf-8",
        )
        _inject_territory_boot_hook(html_path)
        text = html_path.read_text(encoding="utf-8")
        hook_pos = text.find("rugbyMarkFoliumBootComplete")
        cluster_pos = text.find("var marker_cluster_")
        fg_pos = text.find("fg.addTo(map_1)")
        assert hook_pos != -1
        assert cluster_pos != -1
        assert fg_pos != -1
        assert cluster_pos < fg_pos < hook_pos


def test_sidecar_maps_do_not_emit_a_redundant_territories_preload() -> None:
    """The loader script is inlined in <head>, so a preload adds no head start.

    It only produced a second, unmatched cache entry, which is what triggered
    Chrome's "preloaded but not used" warning on live map pages.
    """
    import core.map_builder as map_builder
    from core.map_builder import _get_territory_loader_script

    script = _get_territory_loader_script("territories.json", "abc123def456")
    assert 'rel="preload"' not in script
    assert not hasattr(map_builder, "_get_territories_preload_link")


def test_territory_sidecar_version_fingerprint_changes_with_layer_keys() -> None:
    from core.map_builder import _territory_sidecar_version

    layers_a = {"feature_group_a": {"groups": {}}, "feature_group_b": {"groups": {}}}
    layers_b = {"feature_group_a": {"groups": {}}, "feature_group_c": {"groups": {}}}
    assert _territory_sidecar_version(layers_a) != _territory_sidecar_version(layers_b)
    assert len(_territory_sidecar_version(layers_a)) == 12


def test_territory_sidecar_version_changes_with_shading() -> None:
    from core.map_builder import _territory_sidecar_version

    layers_a = {"feature_group_a": {"groups": {"North": {"style": {"fillColor": "#f00"}}}}}
    layers_b = {"feature_group_a": {"groups": {"North": {"style": {"fillColor": "#00f"}}}}}
    assert _territory_sidecar_version(layers_a) != _territory_sidecar_version(layers_b)


def test_seeded_element_ids_repeat_per_seed() -> None:
    import folium

    from core.map_builder import seeded_element_ids

    def names(seed: str) -> list[str]:
        with seeded_element_ids(seed):
            return [folium.FeatureGroup().get_name() for _ in range(3)]

    first = names("dist/2026-2027/Counties_1/index.html")
    assert names("dist/2026-2027/Counties_1/index.html") == first
    assert len(set(first)) == 3
    assert names("dist/2026-2027/Counties_2/index.html") != first
    assert folium.FeatureGroup().get_name() != folium.FeatureGroup().get_name()


def test_inject_presentation_ready_hook_appends_to_saved_map() -> None:
    from folium.plugins import FeatureGroupSubGroup

    from core.map_builder import _add_marker, _add_marker_cluster, _finalize_map_html

    config = MapConfig(
        title="Inline territory",
        color_palette=["#336699"],
        fallback_icon_url="https://example.com/fallback.svg",
    )
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "inline.html"
        m = _build_base_map(config)
        fg_t = folium.FeatureGroup(name="League - Territory", show=True)
        m.add_child(fg_t)
        cluster = _add_marker_cluster(m, fallback_icon_url=config.fallback_icon_url)
        fg_m = FeatureGroupSubGroup(cluster, name="League - Markers", show=True)
        m.add_child(fg_m)
        item = {
            "name": "A",
            "latitude": 51.5,
            "longitude": -1.0,
            "group": "League",
            "tier": "T",
            "tier_num": 5,
            "icon_url": "https://example.com/crest.png",
            "popup_html": None,
            "category": None,
            "crest_badge": None,
            "structure": "pyramid",
            "itl0": None,
            "itl1": None,
            "itl2": None,
            "itl3": None,
            "lad": None,
            "ward": None,
        }
        _add_marker(fg_m, item, "#336699", fallback_icon_url=config.fallback_icon_url)
        m.save(out)
        _finalize_map_html(out, territory_export=False)
        html = out.read_text(encoding="utf-8")

    ready_pos = html.rfind("rugby-map-presentation-ready")
    map_pos = html.rfind("L.map(")
    cluster_pos = html.rfind("var marker_cluster_")
    assert ready_pos != -1
    assert map_pos != -1
    assert cluster_pos != -1
    assert map_pos < ready_pos
    assert cluster_pos < ready_pos


def test_finalize_map_html_injects_territory_boot_on_sidecar_maps() -> None:
    from core.map_builder import _finalize_map_html

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "sidecar.html"
        out.write_text(
            "<script>var marker_cluster_x = L.markerClusterGroup({});\n"
            "var fg = L.featureGroup({}); fg.addTo(map_1);\n</script>",
            encoding="utf-8",
        )
        _finalize_map_html(out, territory_export=True)
        text = out.read_text(encoding="utf-8")
        assert "rugbyMarkFoliumBootComplete" in text
        assert text.find("rugbyMarkFoliumBootComplete") > text.find("var marker_cluster_")
        assert text.find("rugbyMarkFoliumBootComplete") > text.find("fg.addTo(map_1)")


def test_layer_control_hook_refreshes_overlay_panel_after_update() -> None:
    from core.map_builder import _LAYER_CONTROL_HOOK_JS

    assert "rugbyNotifyOverlayPanelRefresh" in _LAYER_CONTROL_HOOK_JS
    assert "window.rugbyRefreshOverlayPanel" in _LAYER_CONTROL_HOOK_JS
    assert "L.Control.Layers.prototype._update" in _LAYER_CONTROL_HOOK_JS
    assert "rugbyApplyOverlayBulkFiltered(mapInst, true, null)" in _LAYER_CONTROL_HOOK_JS


def test_add_marker_renders_reserve_xv_crest_badge() -> None:
    from folium.plugins import FeatureGroupSubGroup

    from core.map_builder import _add_marker, _add_marker_cluster, _finalize_map_html

    config = MapConfig(
        title="Reserve badge",
        color_palette=["#336699"],
        fallback_icon_url="https://example.com/fallback.svg",
    )
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "reserve.html"
        m = _build_base_map(config)
        cluster = _add_marker_cluster(m, fallback_icon_url=config.fallback_icon_url)
        fg_m = FeatureGroupSubGroup(cluster, name="League - Markers", show=True)
        m.add_child(fg_m)
        item = {
            "name": "Avon RFC II",
            "latitude": 51.5,
            "longitude": -1.0,
            "group": "League",
            "tier": "T",
            "tier_num": 5,
            "icon_url": "https://example.com/crest.png",
            "popup_html": None,
            "category": None,
            "crest_badge": "II",
            "structure": "pyramid",
            "itl0": None,
            "itl1": None,
            "itl2": None,
            "itl3": None,
            "lad": None,
            "ward": None,
        }
        _add_marker(fg_m, item, "#336699", fallback_icon_url=config.fallback_icon_url)
        m.save(out)
        _finalize_map_html(out, territory_export=False)
        html = out.read_text(encoding="utf-8")

    assert "rugby-crest-badge" in html
    assert "II" in html
    assert "crestBadge" in html


def test_match_day_registers_overlay_panel_refresh_callback() -> None:
    from rugby.match_day import build_matchday_control_html

    html = build_matchday_control_html(
        dropdown_options="<option>2026-09-06</option>",
        updated_display="1 Sep 2026",
        date_info_json="{}",
        all_dates_json="[]",
        tier_proxy_vars_json="{}",
        tier_label_json="{}",
        data_base_url_json='"/data/"',
        parent_cluster_var_json='"marker_cluster"',
        historic_archive_js="false",
        fixture_data_version_json='"2026-09-01T00:00:00"',
    )

    assert "window.rugbyRefreshOverlayPanel = function()" in html
    assert "applyMatchdayLayerSectionHeadings();" in html
    assert "rugbyNotifyOverlayPanelRefresh" in html


def test_matchday_crest_markers_use_img_onerror_fallback() -> None:
    from rugby.match_day import (
        RFU_FALLBACK_ICON,
        _matchday_crest_div,
        matchday_cluster_icon_create_js,
    )

    div = _matchday_crest_div(RFU_FALLBACK_ICON, 24)
    assert "rugby-crest-marker" in div
    assert "<img" in div
    assert RFU_FALLBACK_ICON in div
    assert "onerror" in div

    badge_div = _matchday_crest_div(RFU_FALLBACK_ICON, 24, "II")
    assert "rugby-crest-wrap" in badge_div
    assert "rugby-crest-badge" in badge_div
    assert ">II</span>" in badge_div

    cluster_js = matchday_cluster_icon_create_js(32)
    assert "rugbyClusterIconCache" in cluster_js
    assert "onerror" in cluster_js
    assert "crestBadge" in cluster_js
    assert "rugby-crest-badge" in cluster_js

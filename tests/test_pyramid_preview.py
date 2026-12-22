"""Tests for pyramid index-page preview PNGs and season index wiring."""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image

from rugby import pyramid_image as pi
from rugby.webpages import _build_pyramid_diagram_preview_html, _detect_pyramid_diagram_pair


def test_write_pyramid_preview_png_downscales(tmp_path: Path) -> None:
    full = tmp_path / "pyramid.png"
    preview = tmp_path / "pyramid.preview.png"
    Image.new("RGB", (1520, 800), color=(240, 240, 240)).save(full)

    assert pi.write_pyramid_preview_png(full, preview, max_width=760) is True
    assert preview.is_file()
    with Image.open(preview) as im:
        assert im.size[0] == 760
        assert im.size[1] == 400


def test_detect_pyramid_diagram_pair_prefers_preview(tmp_path: Path) -> None:
    (tmp_path / "pyramid.svg").write_text("<svg></svg>", encoding="utf-8")
    (tmp_path / "pyramid.png").write_bytes(b"full")
    (tmp_path / "pyramid.preview.png").write_bytes(b"preview")

    pair = _detect_pyramid_diagram_pair(tmp_path, "pyramid")
    assert pair["thumb_src"] == "pyramid.preview.png"
    assert pair["full_href"] == "pyramid.svg"
    assert pair["full_png_href"] == "pyramid.png"


def test_parse_svg_dimensions() -> None:
    svg = '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="800"></svg>'
    assert pi._parse_svg_dimensions(svg) == (1200, 800)


def test_stitch_png_tiles(tmp_path: Path) -> None:
    red = Image.new("RGBA", (10, 4), (255, 0, 0, 255))
    blue = Image.new("RGBA", (10, 6), (0, 0, 255, 255))
    out = tmp_path / "out.png"
    pi._stitch_png_tiles([red, blue], out)
    merged = Image.open(out)
    assert merged.size == (10, 10)
    assert merged.getpixel((5, 2)) == (255, 0, 0, 255)
    assert merged.getpixel((5, 7)) == (0, 0, 255, 255)


def test_stem_wants_full_png_only_national_and_all_leagues() -> None:
    assert pi.stem_wants_full_png(Path("pyramid.png"))
    assert pi.stem_wants_full_png(Path("pyramid-labels.png"))
    assert pi.stem_wants_full_png(Path("pyramid-all-leagues.png"))
    assert pi.stem_wants_full_png(Path("pyramid-all-leagues-labels.png"))
    assert pi.stem_wants_full_png(Path("pyramid_Labels.png"))
    assert pi.stem_wants_full_png(Path("pyramid_All_Leagues.png"))
    assert not pi.stem_wants_full_png(Path("pyramid-women.png"))
    assert not pi.stem_wants_full_png(Path("pyramid_womens.png"))
    assert not pi.stem_wants_full_png(Path("pyramid-merit-hampshire.png"))
    assert not pi.stem_wants_full_png(Path("pyramid-merit-hampshire-labels.png"))


def test_pyramid_png_output_mode_preview_only_for_merit() -> None:
    args = argparse.Namespace(
        png=True,
        png_force_full=False,
        output=None,
        png_output=None,
    )
    assert pi._pyramid_png_output_mode(Path("pyramid.png"), args) == "full"
    assert pi._pyramid_png_output_mode(Path("pyramid_merit_Essex.png"), args) == "preview_only"
    args.png = False
    assert pi._pyramid_png_output_mode(Path("pyramid.png"), args) == "none"


def test_effective_preview_raster_scale() -> None:
    assert pi._effective_preview_raster_scale(760, 760) == 1.0
    assert pi._effective_preview_raster_scale(1520, 760) == 0.5


def test_write_pyramid_preview_png_accepts_large_football_labels_size(tmp_path: Path) -> None:
    """Regression: scale-2 football Labels PNG exceeds Pillow's default bomb limit."""
    full = tmp_path / "pyramid_Labels.png"
    preview = tmp_path / "pyramid_Labels.preview.png"
    # 9000×5500 ≈ 49.5 MP — below our 512 MP policy but above default ~89 MP limit
    Image.new("RGB", (9000, 5500), color=(200, 200, 200)).save(full)

    assert pi.write_pyramid_preview_png(full, preview, max_width=760) is True
    assert preview.is_file()
    with Image.open(preview) as im:
        assert im.size[0] == 760


_SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="600"></svg>'


def _png_args(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "png": True,
        "png_force_full": False,
        "output": None,
        "png_output": None,
        "png_scale": 2.0,
        "no_png_preview": False,
        "png_preview_max_width": pi.PYRAMID_PREVIEW_MAX_WIDTH,
        "png_image_timeout_ms": 1000.0,
        "raster_cache_dir": None,
        "raster_cache_offline": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _fake_rasteriser(monkeypatch, calls: list[str]) -> None:
    def fake(svg_path: Path, png_path: Path, *, scale: float = 1.0, **_kwargs: object) -> None:
        calls.append(png_path.name)
        w, h = pi._parse_svg_dimensions(svg_path.read_text(encoding="utf-8"))
        Image.new("RGBA", (int(w * scale), int(h * scale)), (10, 20, 30, 255)).save(png_path)

    monkeypatch.setattr(pi, "rasterise_svg_to_png", fake)


def test_full_png_preview_is_downscaled_not_rasterised_again(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    _fake_rasteriser(monkeypatch, calls)
    svg_path, png_path = tmp_path / "pyramid-all-leagues.svg", tmp_path / "pyramid-all-leagues.png"

    assert pi._write_pyramid_svg_and_png(_SVG, svg_path, png_path, _png_args()) == 0

    assert calls == ["pyramid-all-leagues.png"]
    with Image.open(tmp_path / "pyramid-all-leagues.preview.png") as im:
        assert im.size == (pi.PYRAMID_PREVIEW_MAX_WIDTH_WIDE, 912)


def test_raster_cache_reuses_png_for_unchanged_svg(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    _fake_rasteriser(monkeypatch, calls)
    args = _png_args(raster_cache_dir=tmp_path / "cache")
    svg_path, png_path = tmp_path / "pyramid.svg", tmp_path / "pyramid.png"

    assert pi._write_pyramid_svg_and_png(_SVG, svg_path, png_path, args) == 0
    png_path.unlink()
    (tmp_path / "pyramid.preview.png").unlink()
    assert pi._write_pyramid_svg_and_png(_SVG, svg_path, png_path, args) == 0

    assert calls == ["pyramid.png"]
    assert png_path.is_file()
    assert (tmp_path / "pyramid.preview.png").is_file()


def test_offline_raster_cache_records_changed_svg_without_rasterising(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[str] = []
    _fake_rasteriser(monkeypatch, calls)
    cache_dir = tmp_path / "cache"
    svg_path, png_path = tmp_path / "pyramid.svg", tmp_path / "pyramid.png"
    pi._write_pyramid_svg_and_png(_SVG, svg_path, png_path, _png_args(raster_cache_dir=cache_dir))
    png_path.unlink()

    changed = _SVG.replace("</svg>", "<rect/></svg>")
    offline = _png_args(raster_cache_dir=cache_dir, raster_cache_offline=True)
    assert pi._write_pyramid_svg_and_png(changed, svg_path, png_path, offline) == 0

    assert calls == ["pyramid.png"]
    assert not png_path.exists()
    assert svg_path.read_text(encoding="utf-8") == changed
    assert (cache_dir / "misses.txt").read_text(encoding="utf-8") == "pyramid.svg\n"


def test_preview_html_links_svg_and_swaps_png_on_contextmenu() -> None:
    html = _build_pyramid_diagram_preview_html(
        thumb_src="pyramid.preview.png",
        full_href="pyramid.svg",
        full_png_href="pyramid.png",
        alt="alt",
        aria_label="Open pyramid",
    )
    assert 'href="pyramid.svg"' in html
    assert 'src="pyramid.preview.png"' in html
    assert 'data-full-png="pyramid.png"' in html
    assert "oncontextmenu" in html
    assert "dataset.fullPng" in html


def test_season_without_womens_leagues_writes_no_pyramid(tmp_path: Path, monkeypatch) -> None:
    svg = tmp_path / "pyramid-women.svg"
    png = tmp_path / "pyramid-women.png"
    monkeypatch.setattr(
        "sys.argv",
        ["pyramid_image", "--season", "2008-2009", "--womens", "--output", str(svg), "--png"]
        + ["--png-output", str(png), "--no-interactive-on-warnings"],
    )
    assert pi.main() == 0
    assert not svg.exists()
    assert not png.exists()


def test_womens_pyramid_title_names_womens(tmp_path: Path, monkeypatch) -> None:
    svg = tmp_path / "pyramid-women.svg"
    monkeypatch.setattr(
        "sys.argv",
        ["pyramid_image", "--season", "2025-2026", "--womens", "--output", str(svg)]
        + ["--no-interactive-on-warnings"],
    )
    assert pi.main() == 0
    text = svg.read_text(encoding="utf-8")
    assert "ENGLISH WOMEN&#x27;S RUGBY PYRAMID" in text or "ENGLISH WOMEN'S RUGBY PYRAMID" in text

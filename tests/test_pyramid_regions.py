import dataclasses

from rugby import DATA_DIR
from rugby.pyramid_image import (
    MERIT_COMPETITION_COLORS,
    PAGE_BG,
    REGION_ACCENT_COLORS,
    LeagueData,
    _hex_relative_luminance,
    _league_region_accent_fill,
    _merit_competition_accent_fill,
    _region_mode_scope,
    _render_league_cell,
    league_rfu_region,
)


def _league(tier: int, name: str, competition: str) -> LeagueData:
    return LeagueData(
        tier_num=tier,
        tier_name=f"Tier {tier}",
        league_name=name,
        teams=[],
        team_count=0,
        league_url=(
            "https://www.englandrugby.com/fixtures-and-results/search-results"
            f"?competition={competition}&season=2026-2027&division=1#tables"
        ),
    )


def test_region_comes_from_competition_id() -> None:
    assert league_rfu_region(_league(5, "Regional 1 South West", "1699")) == "South West"
    assert league_rfu_region(_league(7, "Counties 1 Hampshire", "261")) == "London & SE"
    assert league_rfu_region(_league(9, "Counties 3 Yorkshire A", "1623")) == "North"
    assert league_rfu_region(_league(10, "Counties 4 Midlands West (North)", "1597")) == "Midlands"
    assert league_rfu_region(_league(8, "Hampshire Premier", "202")) == "London & SE"


def test_national_and_unknown_competitions_have_no_area() -> None:
    assert league_rfu_region(_league(4, "National League 2 North", "1605")) is None
    assert league_rfu_region(_league(6, "Regional 2 Mystery", "99999")) is None


def test_accent_only_in_region_mode_from_regional_1_down() -> None:
    r1 = _league(5, "Regional 1 South West", "1699")
    nl2 = _league(4, "National League 2 West", "1699")
    assert _league_region_accent_fill(r1) is None
    with _region_mode_scope(True):
        assert _league_region_accent_fill(r1) == REGION_ACCENT_COLORS["South West"]
        assert _league_region_accent_fill(nl2) is None


def test_every_merit_competition_has_a_distinct_colour() -> None:
    folders = {p.name for p in DATA_DIR.glob("league_data/*/merit/*") if p.is_dir()}
    assert folders <= MERIT_COMPETITION_COLORS.keys()
    colours = [c.lower() for c in MERIT_COMPETITION_COLORS.values()]
    assert len(set(colours)) == len(colours)
    assert not set(colours) & {c.lower() for c in REGION_ACCENT_COLORS.values()}


def test_merit_competition_colour_only_in_region_mode() -> None:
    merit = dataclasses.replace(
        _league(9, "Surrey Championship", "1729"), merit_geocoded_competition="Surrey"
    )
    assert _merit_competition_accent_fill(merit) is None
    with _region_mode_scope(True):
        assert _merit_competition_accent_fill(merit) == MERIT_COMPETITION_COLORS["Surrey"]
        assert _merit_competition_accent_fill(_league(9, "Surrey 1", "1729")) is None


def test_merit_cell_outline_is_solid_in_competition_colour() -> None:
    merit = dataclasses.replace(
        _league(9, "Surrey Championship", "1729"), merit_geocoded_competition="Surrey"
    )
    with _region_mode_scope(True):
        out = _render_league_cell(merit, 0.0, 0.0, 240.0, 120.0, "#ffffff", "#000000", "2026-2027")
    svg = out if isinstance(out, str) else "".join(str(part) for part in out)
    assert f'stroke="{MERIT_COMPETITION_COLORS["Surrey"]}"' in svg
    assert "stroke-dasharray" not in svg


def test_merit_border_colours_read_on_the_page_background() -> None:
    page = _hex_relative_luminance(PAGE_BG)
    for comp, colour in MERIT_COMPETITION_COLORS.items():
        contrast = (_hex_relative_luminance(colour) + 0.05) / (page + 0.05)
        assert contrast >= 3.0, f"{comp} border {colour} only {contrast:.2f}:1 on the page"


def test_merit_cell_border_has_dark_keyline() -> None:
    merit = dataclasses.replace(
        _league(9, "Surrey Championship", "1729"), merit_geocoded_competition="Surrey"
    )
    with _region_mode_scope(True):
        out = _render_league_cell(merit, 0.0, 0.0, 240.0, 120.0, "#ffffff", "#000000", "2026-2027")
    assert f'stroke="{PAGE_BG}"' in out

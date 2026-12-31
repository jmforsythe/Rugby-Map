"""
Tier extraction logic for mapping league filenames to tier numbers and names.

Supports both current (2022+) and historical filename formats for men's and women's leagues.

Merit competitions return **local** tier numbers (1-based within the competition).
Use :func:`get_competition_offset` to translate back to absolute pyramid positions.
"""

import functools
import logging
from collections import Counter, defaultdict
from pathlib import Path

from core.config import CURRENT_SEASON, REPO_ROOT
from core.slugs import normalize_filename_stem, normalize_league_filepath, slugify_content

logger = logging.getLogger(__name__)


def _tier_startswith(path: str, prefix: str) -> bool:
    """Prefix match after applying slug filename normalization to both operands."""
    return normalize_league_filepath(path).startswith(normalize_league_filepath(prefix))


def _filename_override(
    filename: str, overrides: dict[str, tuple[int, str]]
) -> tuple[int, str] | None:
    normalized = normalize_league_filepath(filename).split("/")[-1]
    return overrides.get(normalized) or overrides.get(filename)


MENS_CURRENT_TIER_NAMES: dict[int, str] = {
    1: "Premiership",
    2: "Championship",
}

WOMENS_CURRENT_TIER_NAMES: dict[int, str] = {
    101: "Premiership Women's",
}

COMPETITION_OFFSETS: dict[str, int] = {
    # Verified against the national pyramid (apex parent's actual absolute tier as literally
    # recorded in tier_mappings): every historical CANDY season needs offset 7, not 8 — the old
    # default silently mis-resolved via fuzzy digit-stripped matching (see _SEASON_OFFSETS note
    # for the Nottinghamshire/East_Midlands re-anchors for the general pattern).
    "CANDY": 7,
    "Devon": 9,
    "East_Midlands": 8,
    "Eastern_Counties": 8,
    "Essex": 8,
    "GRFU_District": 9,
    "Hampshire": 5,
    "Herts_Middlesex": 9,
    "Leicestershire": 8,
    # Lancashire merit (historic comp 230): one tier band above NOWIRUL;
    # subsumes Lancs-area Counties pyramid rows in pyramid_All_Leagues.svg — see pyramid_image.
    "Lancashire": 7,
    "Middlesex": 9,
    "Midlands_Reserve": 8,
    "NOWIRUL": 8,
    "Nottinghamshire": 9,
    "Rural_Kent": 9,
    "Surrey": 9,
    "Sussex": 5,
}

# Season-specific overrides: (start_season, end_season, offset).
# Empty end_season means open-ended (all subsequent seasons).
# Checked before COMPETITION_OFFSETS when a season is provided.
_SEASON_OFFSETS: dict[str, list[tuple[str, str, int]]] = {
    # Modern-era merit ladders below are anchored one tier under their own county's highest
    # Counties league, lowered only where reserve-XV ordering forces it and never so deep
    # that the apex loses a same-county parent.  See rugby.analysis.merit_pyramid_crossovers.
    "Devon": [
        ("2009-2010", "2009-2010", 8),
        # (2012-2013, 2013-2014, 2017-2018 previously had a wrong 10 override here — the
        # apex parent Tribute Devon 1 sits at tier 9 those seasons too, matching the default.)
        # Apex under Counties 2 Devon (tier 8) at abs 9.
        ("2022-2023", "", 8),
    ],
    "East_Midlands": [
        # Bombardier local 1 → absolute 8, one tier under its recorded apex parent's actual
        # absolute tier that season: Midlands 3 East (South) at tier 7 in 2008-2009, tier 8 in
        # 2009-2010 (abs 9), and Midlands 2 East (South) at tier 7 in 2010-2011.  A naive offset
        # of 9/10/9 looks warning-free but silently mis-resolves via digit-stripped fuzzy
        # matching to the wrong same-pattern league (e.g. Midlands 5 East (South) instead of
        # Midlands 3 East (South)) — confirmed by tracing the exact resolved parent, not just
        # absence of warnings, same method as the Nottinghamshire re-anchor above.
        ("2008-2009", "2008-2009", 7),
        ("2009-2010", "2009-2010", 8),
        # Verified against each season's national pyramid (apex parent's actual absolute tier
        # as literally recorded in tier_mappings — trusted as ground truth from the merit
        # apex-parent review tooling), same method as the Nottinghamshire re-anchor above.
        ("2010-2011", "2021-2022", 7),
        ("2022-2023", "2024-2025", 8),
        ("2025-2026", "", 7),
    ],
    "Essex": [
        # Verified against each season's national pyramid (apex parent's actual absolute tier
        # as literally recorded in tier_mappings), same method as the Nottinghamshire re-anchor.
        ("2008-2009", "2008-2009", 8),
        ("2010-2011", "2017-2018", 9),
        ("2018-2019", "2021-2022", 8),
        ("2022-2023", "2024-2025", 9),
        ("2025-2026", "", 7),
    ],
    "GRFU_District": [
        # Verified against each season's national pyramid (apex parent's actual absolute tier
        # as literally recorded in tier_mappings), same method as the Nottinghamshire re-anchor.
        ("2010-2011", "2011-2012", 8),
        ("2012-2013", "2015-2016", 9),
        ("2016-2017", "2017-2018", 8),
        ("2018-2019", "2019-2020", 9),
        # 2021-2022: apex parents are Tribute Gloucestershire 1 South/North at tier 9 — the old
        # offset 10 coincidentally fuzzy-matched a different real league (Tribute
        # Gloucestershire 2 South/North) at tier 10 instead.
        ("2021-2022", "2021-2022", 9),
        ("2022-2023", "", 10),
    ],
    "Hampshire": [
        ("2008-2009", "2008-2009", 7),
        # Verified against each season's national pyramid (apex parent's actual absolute tier
        # as literally recorded in tier_mappings), same method as the Nottinghamshire re-anchor.
        ("2009-2010", "2015-2016", 5),
        ("2016-2017", "2017-2018", 4),
        ("2019-2020", "2021-2022", 6),
        ("2022-2023", "2022-2023", 8),
        ("2023-2024", "2023-2024", 7),
        ("2024-2025", "2024-2025", 6),
        ("2025-2026", "2025-2026", 6),
    ],
    "Herts_Middlesex": [
        # Verified against each season's national pyramid (apex parent's actual absolute tier
        # as literally recorded in tier_mappings), same method as the Nottinghamshire re-anchor:
        # the apex parent Herts/Middlesex 1 sits at tier 9 in every one of these seasons, which
        # is what the default (9) already gives — the removed overrides here (12/11/10 for
        # 2008-2009..2009-2010, 2011-2012..2013-2014, 2017-2018..2021-2022) were all wrong.
        # 2010-2011 alone is a genuine exception: its apex is local 2, not 1, so it needs 8.
        ("2010-2011", "2010-2011", 8),
        ("2020-2021", "2020-2021", 6),
        ("2022-2023", "2022-2023", 7),
        ("2023-2024", "2023-2024", 8),
        ("2024-2025", "", 7),
    ],
    "Leicestershire": [
        # Verified against the national pyramid: apex parent Midlands 5 East (South) sits at
        # tier 9, so local 1 → absolute 10 (not 11), same method as the Nottinghamshire re-anchor.
        ("2009-2010", "2009-2010", 10),
        # Verified against each season's national pyramid (apex parent's actual absolute tier
        # as literally recorded in tier_mappings), same method as the Nottinghamshire re-anchor:
        # apex parent Midlands 2 East (South) sits at tier 7 every season here — the previous
        # 9/8 overrides (through 2021-2022) were all wrong, silently mis-resolving via fuzzy
        # matching to Midlands 3/4 East (South) instead.
        ("2010-2011", "2021-2022", 7),
        ("2022-2023", "2022-2023", 10),
        ("2023-2024", "2023-2024", 9),
        ("2024-2025", "2025-2026", 10),
    ],
    # Lancashire county merit: apex sits immediately above NOWIRUL (offset −1 per era).
    "Lancashire": [
        ("2010-2011", "2014-2015", 8),
        ("2017-2018", "2017-2018", 8),
        # Apex at national tier 7; stem to North One West (tier 6) in tier_mappings.
        ("2018-2019", "2019-2020", 6),
        ("2021-2022", "2021-2022", 6),
        ("2022-2023", "2023-2024", 9),
        ("2024-2025", "2025-2026", 8),
    ],
    "Middlesex": [
        # Verified against the national pyramid: apex parent Herts/Middlesex 1 sits at tier 9,
        # so local 0 → absolute 10 (not 9), same method as the Nottinghamshire re-anchor above.
        ("2018-2019", "2021-2022", 10),
        # Apex under Counties 1 Herts/Middx (tier 7) at abs 8.
        ("2022-2023", "", 7),
    ],
    # 2011-2012 geographic apex feeds Midlands 5 West (abs 10); local 1 → 11 under nationals.
    # 2013-2014+ West / Midlands Reserve apex feeds Midlands 5 West (North/South).
    "Midlands_Reserve": [
        # Verified against each season's national pyramid (apex parent's actual absolute tier
        # as literally recorded in tier_mappings), same method as the Nottinghamshire re-anchor.
        # 2021-2022 was previously missing from this range and silently fell back to the wrong
        # default (8) — its apex parent (Midlands 5 West (South), tier 9) needs 10 like every
        # other season here.
        ("2011-2012", "2023-2024", 10),
        ("2024-2025", "", 7),
    ],
    "NOWIRUL": [
        # Verified against each season's national pyramid (apex parents' actual absolute tier
        # as literally recorded in tier_mappings): North Lancs/Cumbria and South Lancs/Cheshire
        # Division One sit at tier 7 every season from 2010-2011 through 2017-2018 — the old
        # offset 9 (2010-2011..2014-2015) and default 8 (2016-2017) looked warning-free but
        # silently mis-resolved "South Lancs/Cheshire Division One" via fuzzy matching to the
        # wrong same-pattern league (Division Two/Three instead of Division One), same trap as
        # the East_Midlands fix above.
        ("2010-2011", "2015-2016", 7),
        # 2016-2017 alone: apex (Cotton Traders Conference A) is local 2, not 1, so it needs 6
        # to keep the same tier-7 parents.
        ("2016-2017", "2016-2017", 6),
        ("2017-2018", "2017-2018", 7),
        ("2018-2019", "2018-2019", 8),
        ("2019-2020", "2019-2020", 7),
        # Cluster-only COVID season: local 1 (A) → absolute 7, bracketed with 2021-2022 (6).
        ("2020-2021", "2020-2021", 6),
        # 2021-2022: apex parent "North One West" (as literally recorded in tier_mappings —
        # this entry was missing from an earlier read of the file and only surfaced on a
        # fresh regen) sits at tier 6, not 7.
        ("2021-2022", "2021-2022", 6),
        # Verified against each season's national pyramid: the literally-recorded apex parent
        # ("Counties 1 adm Lancashire & Cheshire") sits at tier 7 both seasons.
        ("2022-2023", "2023-2024", 5),
        ("2024-2025", "", 7),
    ],
    # Nottinghamshire is 90%+ reserve XVs (discontinued after 2021-2022): those clubs already
    # sit in the pyramid with their principal XV via the Notts, Lincs & Derbyshire CB's shared
    # "Midlands East (North)" leagues.  Verified against each season's national pyramid: the
    # apex parent (Midlands 2/3 East (North), as literally recorded in tier_mappings) sits at
    # tier 7 in every one of these seasons, so offset 7 is uniform — the previous alternating
    # 7/8 design (2013-2014 and 2017-2018 have no Nottinghamshire merit data) silently
    # mis-resolved half its seasons via fuzzy digit-stripped matching to Midlands 3/4 East
    # (North) instead of the actually-declared Midlands 2/3 East (North).
    "Nottinghamshire": [
        ("2008-2009", "2021-2022", 7),
    ],
    "Rural_Kent": [
        # Verified against each season's national pyramid (apex parent's actual absolute tier
        # as literally recorded in tier_mappings), same method as the Nottinghamshire re-anchor.
        # The apex parent (Kent 1 / Shepherd Neame Kent 1) sits at tier 9 every season here
        # except 2009-2010, a genuine exception at tier 10.
        ("2008-2009", "2008-2009", 9),
        ("2009-2010", "2009-2010", 10),
        ("2010-2011", "2010-2011", 9),
        ("2011-2012", "2012-2013", 7),
        ("2013-2014", "2018-2019", 8),
        ("2019-2020", "2019-2020", 7),
        ("2021-2022", "2021-2022", 8),
        # Rural Kent is ~73% reserve XVs, so it runs alongside the Kent ladder rather than
        # below its foot: apex under Counties 2 Kent (tier 8) at abs 9.
        ("2022-2023", "", 8),
    ],
    "Surrey": [
        # Verified against each season's national pyramid (apex parent's actual absolute tier
        # as literally recorded in tier_mappings), same method as the Nottinghamshire re-anchor:
        # the apex parent (Surrey 1, tier 9) is the same real league every season from
        # 2009-2010 through 2021-2022 — the offset here just tracks the apex's shifting local
        # tier number so the absolute anchor (tier 10, one below Surrey 1) stays constant.
        # The previous offsets (12/11/10) were consistently 2-3 tiers too high, silently
        # mis-resolving via fuzzy matching to Surrey 4 instead of the declared Surrey 1.
        ("2009-2010", "2012-2013", 9),
        ("2013-2014", "2014-2015", 7),
        ("2015-2016", "2017-2018", 8),
        ("2018-2019", "2019-2020", 8),
        ("2021-2022", "2021-2022", 9),
        # Verified against each season's national pyramid: the literally-recorded apex parent
        # ("Counties 2 Surrey") sits at tier 8 across all four seasons, same method as the
        # Nottinghamshire re-anchor above.
        ("2022-2023", "", 8),
    ],
    "Sussex": [
        # The Sussex merit folder holds Harvey's-sponsored Counties 3/4 Sussex, which are
        # pyramid rungs in all but filing, so offset 6 keeps Counties 3 Sussex at its own
        # absolute 9 under Counties 2 Sussex.  Skipped by the reserve-XV re-anchoring.
        ("2022-2023", "", 6),
    ],
}

# COVID-era NOWIRUL cluster leagues exist in league_data and all-leagues maps but are omitted
# from season-page merit listings and club tier-history charts.
EXCLUDED_MERIT_COMPETITIONS: dict[str, frozenset[str]] = {
    "2020-2021": frozenset({"NOWIRUL"}),
}

# Seasons where per-tier "+ Merit" / "(Merit)" column links are hidden (All Leagues stays).
SEASONS_WITHOUT_MERIT_COLUMN_LINKS: frozenset[str] = frozenset({"2020-2021"})


def merit_competition_public_excluded(season: str, competition: str) -> bool:
    """True when merit data should not appear on season pages or tier-history stats."""
    return competition in EXCLUDED_MERIT_COMPETITIONS.get(season, frozenset())


def get_competition_offset(comp_name: str, season: str = "") -> int:
    """Return the pyramid tier offset for a merit competition.

    Adding this offset to a local tier number gives the absolute pyramid position.
    Checks season-specific overrides before falling back to the default.
    """
    if season:
        ranges = _SEASON_OFFSETS.get(comp_name)
        if ranges:
            for start, end, offset in ranges:
                if season >= start and (not end or season <= end):
                    return offset
    return COMPETITION_OFFSETS.get(comp_name, 0)


LANCASHIRE_COUNTY_MERIT_SUBSUMES_PYRAMID_FILENAME_PREFIXES: tuple[str, ...] = (
    # Lancs merit (RFU competition 230) occupies this ladder historically; pyramid files
    # would duplicate geography — skip when merit/Lancashire/ has data (maps + pyramid_All_Leagues).
    "Euromanx_South_Lancs_Cheshire",
    "North_Lancashire",
    "North_Lancs_Cumbria",
    "South_Lancs_Cheshire",
    "Lancs_Cheshire",
    "NC_Lancashire",
    "Merseyside",
)


def lancashire_merit_geocoded_nonempty(geocoded_season_dir: Path | str) -> bool:
    """True when ``merit/Lancashire`` under the season folder has at least one JSON league."""
    root = Path(geocoded_season_dir)
    d = root / "merit" / "Lancashire"
    if not d.is_dir():
        return False
    return next(d.glob("*.json"), None) is not None


def pyramid_json_stem_supplanted_by_lancashire_county_merit(league_filepath_stem: str) -> bool:
    """True if this men's top-level pyramid JSON stem duplicates Lancashire county merit ladders."""
    return any(
        league_filepath_stem.startswith(p)
        for p in LANCASHIRE_COUNTY_MERIT_SUBSUMES_PYRAMID_FILENAME_PREFIXES
    )


def mens_current_tier_name(tier: int, season: str = "") -> str:
    """Return the display name for an absolute men's pyramid tier number.

    Before 2008-2009 the Championship (tier 2) did not exist; tiers 2-4 were
    National League 1 through 3.
    """
    pre_champ = bool(season) and season < "2009-2010"
    if tier == 1:
        return "Premiership"
    if pre_champ and 2 <= tier <= 4:
        return f"National League {tier - 1}"
    if tier == 2:
        return "Championship"
    if 3 <= tier <= 4:
        return f"National League {tier - 2}"
    if 5 <= tier <= 6:
        return f"Regional {tier - 4}"
    if 7 <= tier <= 11:
        return f"Counties {tier - 6}"
    return f"Level {tier}"


def _mens_pyramid_map_tier_display_name_heuristic(tier: int, season: str) -> str:
    """Fallback map title when league_data for *season* is unavailable."""
    if season >= "2022-2023":
        return mens_current_tier_name(tier, season)
    pre_champ = season < "2009-2010"
    if tier == 1:
        return "Premiership"
    if tier == 2 and not pre_champ:
        return "Championship"
    if pre_champ and 2 <= tier <= 4:
        return f"National League {tier - 1}"
    if 3 <= tier <= 4:
        return f"National League {tier - 2}"
    return f"Level {tier}"


@functools.lru_cache(maxsize=128)
def mens_pyramid_map_tier_names(season: str) -> dict[int, str]:
    """Absolute men's pyramid tier → map page title for *season*.

    Derived from ``extract_tier`` on root ``league_data/<season>/*.json`` files —
    the same names ``rugby.maps`` uses when grouping pyramid tier maps (e.g.
    tier 5 is ``National League 3`` in 2009-2016, ``Level 5`` from 2017, and
    ``Regional 1`` from 2022).
    """
    league_dir = REPO_ROOT / "data" / "rugby" / "league_data" / season
    if not league_dir.is_dir():
        return {}
    counts: dict[int, Counter[str]] = defaultdict(Counter)
    for filepath in league_dir.glob("*.json"):
        if filepath.name.startswith("_"):
            continue
        tier_num, tier_name = extract_tier(filepath.name, season)
        if tier_num == 999:
            continue
        counts[tier_num][tier_name] += 1
    return {num: names.most_common(1)[0][0] for num, names in counts.items()}


def mens_pyramid_map_tier_display_name(tier: int, season: str) -> str:
    """Men's pyramid tier map title for *season* (source of map URL slugs)."""
    names = mens_pyramid_map_tier_names(season)
    if tier in names:
        return names[tier]
    return _mens_pyramid_map_tier_display_name_heuristic(tier, season)


def mens_pyramid_map_tier_slug(tier: int, season: str) -> str:
    """Map page slug (PascalSnake) for absolute men's pyramid tier *tier*."""
    return slugify_content(mens_pyramid_map_tier_display_name(tier, season))


def _merit_tier_name(comp_display: str, local_tier: int) -> str:
    """Return a display name for a merit competition tier."""
    return f"{comp_display} {local_tier}"


def womens_current_tier_name(tier: int) -> str:
    """Return the display name for an absolute women's pyramid tier number (101+)."""
    if tier in WOMENS_CURRENT_TIER_NAMES:
        return WOMENS_CURRENT_TIER_NAMES[tier]
    if 102 <= tier <= 103:
        return f"Championship {tier - 101}"
    return f"National Challenge {tier - 103}"


_womens_current_tier_name = womens_current_tier_name


_WOMENS_FILENAME_OVERRIDES: dict[str, tuple[int, str]] = {
    "NC_Midlands_Merit.json": (104, "National Challenge 1"),
    "NC_Lancashire_Merit.json": (104, "National Challenge 1"),
    "Eastern_Counties_Women's_Merit_Table.json": (104, "National Challenge 1"),
    "Eastern_Counties_Women_Merit_Table.json": (104, "National Challenge 1"),
}

# Men's end-of-season play-off fixture files (RFU competition 2319) under
# fixture_data/<season>/.
#
# Basenames match ``clean_filename(RFU competition title)`` from the fixtures/results page
# (same rule as ``rugby.scrape`` league JSON). When RFU retitles a play-off, filenames change —
# add the new basename here (and/or keep old keys for historical fixture_data trees).
#
# Must run before generic ``Regional`` / ``National_League`` filename matching.
_PLAYOFF_FIXTURE_FILENAME_OVERRIDES: dict[str, tuple[int, str]] = {
    "Championship_Relegation_and_National_1_Promotion.json": (
        3,
        "Play-off: Championship Relegation / National League 1 Promotion",
    ),
    "National_1_Relegation_and_National_2_Promotion.json": (
        4,
        "Play-off: National League 1 Relegation / National League 2 Promotion",
    ),
    "National_Two_Relegation_and_Regional_1_Promotion.json": (
        5,
        "Play-off: National League 2 Relegation / Regional 1 Promotion",
    ),
    "Regional_1_Relegation_and_Regional_2_Promotion.json": (
        6,
        "Play-off: Regional 1 Relegation / Regional 2 Promotion",
    ),
    "Regional_2_Relegation.json": (
        6,
        "Play-off: Regional 2 Relegation",
    ),
}


# Per-season East Midlands tier assignments derived from shared-club analysis.
#
# For every season, ``rugby.analysis.east_midlands_hierarchy`` walks the geocoded
# data and builds confirmed ordering relationships: if a club had its 2nd XV in
# league A and 3rd XV in league B, then A ranks above B.  A level-based
# topological sort over those relationships produces sequential local tiers
# with no gaps; leagues that are tied or that the data cannot separate share a
# tier.  See that module for the supporting evidence.
#
# Keys are filename prefixes (matched after stripping leading sponsor prefixes
# from :data:`_SPONSOR_PREFIXES`).  Longest-prefix-first matching applies,
# with a boundary requirement (the prefix must be followed by ``.``, ``_``, or
# end of string) to avoid e.g. ``East_Midlands_1`` swallowing ``East_Midlands_10``.
_EAST_MIDLANDS_TIERS: dict[str, dict[str, int]] = {
    "2008-2009": {
        "Bombardier": 1,
        "Eagle_IPA": 2,
        "Courage_Best": 3,
        "Directors": 4,
        "Waggledance": 5,
        "Winter_Warmer": 6,
    },
    "2009-2010": {
        "Bombardier": 1,
        "Eagle_IPA": 2,
        "Directors": 3,
        "Waggledance": 4,
        "Winter_Warmer": 5,
    },
    "2010-2011": {
        "Bombardier": 1,
        "Eagle_IPA": 2,
        "Courage_Best": 3,
        "Directors": 4,
        "Waggledance": 5,
        "Winter_Warmer": 6,
    },
    "2011-2012": {
        "Bombardier": 1,
        "Eagle_IPA": 2,
        "Courage_Best": 3,
        "Directors": 4,
        "Waggledance": 5,
        "Winter_Warmer": 6,
        "Red_Stripe": 7,
    },
    # 2012-2013: no Bombardier file in the data.
    "2012-2013": {
        "Eagle_IPA": 1,
        "Courage_Best": 2,
        "Directors": 3,
        "Waggledance": 4,
        "Winter_Warmer": 5,
        "Red_Stripe": 6,
    },
    "2013-2014": {
        "Bombardier": 1,
        "Eagle_IPA": 2,
        "Youngs_Bitter": 3,
        "Directors": 4,
        "Dogs_Head": 5,
        "Youngs_London_Stout": 5,
        "Estrella_Damm": 6,
    },
    "2014-2015": {
        "Bombardier": 1,
        "Eagle_IPA": 2,
        "Youngs_Bitter": 3,
        "Directors": 4,
        "Youngs_London_Stout": 5,
        "Estrella_Damm": 6,
    },
    "2015-2016": {
        "Bombardier": 1,
        "Eagle_IPA": 2,
        "Youngs_Bitter": 3,
        "Directors": 4,
        "Youngs_London_Stout": 5,
        "Estrella_Damm": 6,
    },
    "2016-2017": {
        "Bombardier": 1,
        "Eagle_IPA": 2,
        "Youngs_Bitter": 3,
        "Directors": 4,
        "Youngs_London_Stout": 5,
        "Estrella_Damm": 6,
        "Waggledance": 7,
    },
    # Collapsed ladder: only four leagues survive.
    "2017-2018": {
        "Bombardier": 1,
        "Eagle_IPA": 2,
        "Directors": 3,
        "Estrella_Damm": 4,
    },
    # Bombardier and Youngs London Gold tie at the top: no shared-club
    # observations link them in either direction this season.
    "2018-2019": {
        "Bombardier": 1,
        "Youngs_London_Gold": 1,
        "Banana_Bread": 2,
        "Directors": 2,
        "Estrella_Damm": 3,
    },
    "2019-2020": {
        "Bombardier": 1,
        "Banana_Bread": 2,
        "Directors": 2,
        "Youngs_London_Stout": 3,
        "Estrella_Damm": 4,
    },
    # Modern numbered format: sponsor prefix is stripped before matching, so
    # e.g. ``Webb_Ellis_East_Midlands_1`` → ``East_Midlands_1``.
    "2021-2022": {
        "East_Midlands_1": 1,
        "East_Midlands_2": 2,
        "East_Midlands_3_East": 3,
        "East_Midlands_3_South": 3,
        "East_Midlands_3_West": 3,
    },
    # 2022-2023 data has no East_Midlands_2 file; only two tiers present.
    "2022-2023": {
        "East_Midlands_1": 1,
        "East_Midlands_3_South": 2,
        "East_Midlands_3_West": 2,
    },
    "2023-2024": {
        "East_Midlands_1": 1,
        "East_Midlands_2": 2,
        "East_Midlands_3": 3,
    },
    # EM 2 - Bedfordshire has no shared clubs with EM 1, so the data cannot
    # distinguish them; they tie at tier 1.
    "2024-2025": {
        "East_Midlands_1": 1,
        "East_Midlands_2_-_Bedfordshire": 1,
        "East_Midlands_2_-_Northants_A": 2,
        "East_Midlands_2_-_Northants_B": 3,
    },
    # 2025-2026: no East_Midlands_1 file; the three "EM 2 - X" branches have no shared-club
    # links between them, so all tie; only Northants B is confirmed below Northants A. They
    # stay at local 2 (as in 2024-2025) because the apex stems to Counties 3 Midlands East
    # (South South) at tier 9 — local 1 would place them alongside their own parent.
    "2025-2026": {
        "East_Midlands_2_-_Bedfordshire_(North)": 2,
        "East_Midlands_2_-_Bedfordshire_(South)": 2,
        "East_Midlands_2_-_Northants_A": 2,
        "East_Midlands_2_-_Northants_B": 3,
    },
    # 2026-2027 renames the ladder to Merit A / Merit B1 / Merit B2, keeping the 2025-2026 anchor.
    "2026-2027": {
        "East_Midlands_Merit_A": 2,
        "East_Midlands_Merit_B1": 3,
        "East_Midlands_Merit_B2": 3,
    },
}


def _lookup_east_midlands_tier(path: str, season: str) -> tuple[int, str] | None:
    """Look up an East Midlands merit league's local tier for ``season``.

    Strips leading sponsor prefixes from the filename portion, then matches
    against ``_EAST_MIDLANDS_TIERS[season]`` longest-prefix-first with a
    boundary requirement so e.g. ``East_Midlands_1`` does not match
    ``East_Midlands_10``.
    """
    table = _EAST_MIDLANDS_TIERS.get(season)
    if table is None:
        return None
    prefix = "merit/East_Midlands/"
    if not _tier_startswith(path, prefix):
        return None
    filename = normalize_league_filepath(path)[len(prefix) :]
    stem = _strip_sponsor_prefix(filename)
    norm_stem = normalize_filename_stem(stem.removesuffix(".json"))
    for key, tier in sorted(table.items(), key=lambda kv: len(kv[0]), reverse=True):
        norm_key = normalize_filename_stem(key)
        if norm_stem.startswith(norm_key) and (
            len(norm_stem) == len(norm_key) or norm_stem[len(norm_key)] in "._"
        ):
            return (tier, f"Level {tier}")
    return None


_NAMED_MERIT_LEAGUES: dict[str, int] = {
    # Values are **local** tiers (absolute minus competition offset).
    # East Midlands merit leagues are handled by _EAST_MIDLANDS_TIERS (per-season
    # tables derived from shared-club analysis) — see _lookup_east_midlands_tier.
    # NOWIRUL (offset 8): Premier (1) > Championship/Conference A (2) >
    # Conference B (3); generic Divisions use zeroth_tier_map offset 2
    "merit/NOWIRUL/Cotton_Traders_Premier": 1,
    "merit/NOWIRUL/NOWIRUL_Cotton_Traders_Premier": 1,
    "merit/NOWIRUL/NOWIRUL_COTTON_TRADERS_PREMIER": 1,
    "merit/NOWIRUL/Bateman_BMW_Premier": 1,
    "merit/NOWIRUL/NOWIRUL_BATHTIME_PREMIER": 1,
    "merit/NOWIRUL/Cotton_Traders_Championship": 2,
    "merit/NOWIRUL/NOWIRUL_Cotton_Traders_Championship": 2,
    "merit/NOWIRUL/Cotton_Traders_Conference_A": 2,
    "merit/NOWIRUL/Cotton_Traders_Conference_B": 3,
    # Hampshire (offset 5): Senior Merit (5); Hampshire 2/3/4 sit directly
    # below pyramid Hampshire 1 (abs 10), not at offset+number.
    "merit/Hampshire/Hampshire_Senior": 5,
    "merit/Hampshire/Hampshire_2": 6,
    "merit/Hampshire/Hampshire_3": 7,
    "merit/Hampshire/Hampshire_4": 8,
    # Leicestershire (offset 8): Invitation Merit (2)
    "merit/Leicestershire/Leicestershire_Invitation": 2,
    # GRFU District (2026-2027): Bristol 1+2 merged into one unnumbered Combination band.
    "merit/GRFU_District/Bristol_and_District_Combination": 1,
    # Essex (2026-2027): Flex sits below Division 3 as local tier 4.
    "merit/Essex/Flex": 4,
    # Surrey (offset 9): Premier (1) > Championship (2) > Alliance (3) >
    # Conference (4) > Combination 1 (5) > Combination 2 (6) >
    # Combination 3 / Foundation (7). 2009-2010 JONAP and 2010-2011..2012-2013 ``Surrey_*`` files
    # use nine separate local bands; see _NAMED_MERIT_LEAGUES_SURREY_2009_2010 and
    # _NAMED_MERIT_LEAGUES_SURREY_PREMIER_NINE_RUNG.
    "merit/Surrey/Surrey_Premier": 1,
    "merit/Surrey/Surrey_Chamionship": 2,
    "merit/Surrey/Surrey_Championship": 2,
    "merit/Surrey/Surrey_Alliance": 3,
    "merit/Surrey/Surrey_East_Conference": 4,
    "merit/Surrey/Surrey_West_Conference": 4,
    "merit/Surrey/Surrey_Conference": 4,
    "merit/Surrey/Surrey_Combination_1": 5,
    "merit/Surrey/Surrey_Combination_2": 6,
    "merit/Surrey/Surrey_Combination_3": 7,
    "merit/Surrey/Surrey_Foundation": 7,
    "merit/Surrey/Surrey_JONAP_Premier": 1,
    "merit/Surrey/Surrey_JONAP_Alliance": 3,
    "merit/Surrey/Surrey_JONAP_Conference": 4,
    "merit/Surrey/Surrey_JONAP_Combination_1": 5,
    "merit/Surrey/Surrey_JONAP_Combination_2": 6,
    "merit/Surrey/Surrey_JONAP_Combination_3": 7,
    "merit/Surrey/Surrey_JONAP_Foundation": 7,
    "merit/Surrey/London_Counties": 1,
    "merit/Surrey/London_1_South": 1,
    # Herts & Middlesex (offset 9): numbered North/South divisions sit directly
    # below Championship (local 1), one tier above the unnumbered variants.
    "merit/Herts_Middlesex/Merit_North_1": 2,
    "merit/Herts_Middlesex/Merit_North_2": 3,
    "merit/Herts_Middlesex/Merit_South_1": 2,
    # Midlands Reserve: some seasons use ``North_-_West_…`` / ``South_-_West_…`` filenames without
    # ``Div_N``; :func:`get_number_from_tier_name` would yield 0 → local tier 0, and merit SVGs
    # only draw bands ``range(1, max+1)``, so those leagues vanished from diagrams.
    "merit/Midlands_Reserve/North": 1,
    "merit/Midlands_Reserve/South": 1,
}

# 2009-2010 only: JONAP ladder uses separate local tiers for each Conference and
# Combination band, with Foundation below Combination 3 (see ``tier_mappings/2009-2010.json``).
# Longest-prefix match first (tuple order).
_NAMED_MERIT_LEAGUES_SURREY_2009_2010: tuple[tuple[str, int], ...] = (
    ("merit/Surrey/Surrey_JONAP_Foundation_League", 9),
    ("merit/Surrey/Surrey_JONAP_Foundation", 9),
    ("merit/Surrey/Surrey_JONAP_Combination_3", 8),
    ("merit/Surrey/Surrey_JONAP_Combination_2", 7),
    ("merit/Surrey/Surrey_JONAP_Combination_1", 6),
    ("merit/Surrey/Surrey_JONAP_Conference_3", 5),
    ("merit/Surrey/Surrey_JONAP_Conference_2", 4),
    ("merit/Surrey/Surrey_JONAP_Conference_1", 3),
    ("merit/Surrey/Surrey_JONAP_Alliance", 2),
    ("merit/Surrey/Surrey_JONAP_Premier", 1),
)

# 2010-2011 only: Invicta Three is the Rural Kent apex above Divisions A–C (all feed below Invicta).
_NAMED_MERIT_LEAGUES_RURAL_KENT_2010_2011: tuple[tuple[str, int], ...] = (
    ("merit/Rural_Kent/Division_C", 4),
    ("merit/Rural_Kent/Division_B", 3),
    ("merit/Rural_Kent/Division_A", 2),
    ("merit/Rural_Kent/Invicta_Three", 1),
)

# 2010-2011 .. 2012-2013: same nine-rung layout as 2009-2010 JONAP but ``Surrey_*`` filenames
# (Premier, Alliance, Conference 1–3, Combination 1–3, Foundation); see tier_mappings those seasons.
_SURREY_NINE_RUNG_PREMIER_SEASONS = frozenset({"2010-2011", "2011-2012", "2012-2013"})
_NAMED_MERIT_LEAGUES_SURREY_PREMIER_NINE_RUNG: tuple[tuple[str, int], ...] = (
    ("merit/Surrey/Surrey_Foundation_League", 9),
    ("merit/Surrey/Surrey_Combination_3", 8),
    ("merit/Surrey/Surrey_Combination_2", 7),
    ("merit/Surrey/Surrey_Combination_1", 6),
    ("merit/Surrey/Surrey_Conference_3", 5),
    ("merit/Surrey/Surrey_Conference_2", 4),
    ("merit/Surrey/Surrey_Conference_1", 3),
    ("merit/Surrey/Surrey_Alliance", 2),
    ("merit/Surrey/Surrey_Premier", 1),
)
_SURREY_FOUR_CONF_SEASONS = frozenset({"2013-2014", "2014-2015"})
_NAMED_MERIT_LEAGUES_SURREY_FOUR_CONF: tuple[tuple[str, int], ...] = (
    ("merit/Surrey/Surrey_Foundation_League", 10),
    ("merit/Surrey/Surrey_Foundation", 10),
    ("merit/Surrey/Surrey_Combination_3", 9),
    ("merit/Surrey/Surrey_Combination_2", 8),
    ("merit/Surrey/Surrey_Combination_1", 7),
    ("merit/Surrey/Surrey_Conference_4", 6),
    ("merit/Surrey/Surrey_Conference_3", 5),
    ("merit/Surrey/Surrey_Conference_2", 4),
    ("merit/Surrey/Surrey_Conference_1", 3),
)
_SURREY_CHAMP_THREE_CONF_SEASONS = frozenset({"2015-2016"})
_NAMED_MERIT_LEAGUES_SURREY_CHAMP_THREE_CONF: tuple[tuple[str, int], ...] = (
    ("merit/Surrey/Surrey_Foundation_League", 8),
    ("merit/Surrey/Surrey_Foundation", 8),
    ("merit/Surrey/Surrey_Combination_2", 7),
    ("merit/Surrey/Surrey_Combination_1", 6),
    ("merit/Surrey/Surrey_Conference_3", 5),
    ("merit/Surrey/Surrey_Conference_2", 4),
    ("merit/Surrey/Surrey_Conference_1", 3),
    ("merit/Surrey/Surrey_Championship", 2),
    ("merit/Surrey/Surrey_Chamionship", 2),
)
_SURREY_CHAMP_EASTWEST_SEASONS = frozenset({"2016-2017", "2017-2018"})
_NAMED_MERIT_LEAGUES_SURREY_CHAMP_EASTWEST: tuple[tuple[str, int], ...] = (
    ("merit/Surrey/Surrey_Combination_2", 5),
    ("merit/Surrey/Surrey_Combination_1", 4),
    ("merit/Surrey/Surrey_West_Conference", 3),
    ("merit/Surrey/Surrey_East_Conference", 3),
    ("merit/Surrey/Surrey_Championship", 2),
    ("merit/Surrey/Surrey_Chamionship", 2),
)
_SURREY_PREMIER_CHAMP_NS_SEASONS = frozenset({"2018-2019", "2019-2020"})
_NAMED_MERIT_LEAGUES_SURREY_PREMIER_CHAMP_NS: tuple[tuple[str, int], ...] = (
    ("merit/Surrey/Surrey_Foundation", 7),
    ("merit/Surrey/Surrey_Combination_2", 6),
    ("merit/Surrey/Surrey_Combination_1", 5),
    ("merit/Surrey/Surrey_Conference_South", 4),
    ("merit/Surrey/Surrey_Conference_North", 4),
    ("merit/Surrey/Surrey_Championship", 3),
    ("merit/Surrey/Surrey_Chamionship", 3),
    ("merit/Surrey/Surrey_Premiership", 2),
    ("merit/Surrey/Surrey_Premier", 2),
)


def _match_named_merit_leagues(path: str, season: str) -> tuple[int, str] | None:
    """Match merit paths with sponsor-named leagues before sponsor stripping.

    East Midlands merit leagues use sponsor names (Bombardier, Eagle IPA, etc.)
    as league identifiers. Sponsor stripping destroys this identity, so we match
    the original path first to assign distinct local tiers within the hierarchy.
    """
    # East Midlands: all seasons routed through the per-season table derived
    # from shared-club analysis (see _EAST_MIDLANDS_TIERS).
    em_result = _lookup_east_midlands_tier(path, season)
    if em_result is not None:
        return em_result
    if season == "2009-2010" and _tier_startswith(path, "merit/Surrey/Surrey_JONAP"):
        for prefix, local_tier in _NAMED_MERIT_LEAGUES_SURREY_2009_2010:
            if _tier_startswith(path, prefix):
                return (local_tier, f"Level {local_tier}")
    if season == "2010-2011" and _tier_startswith(path, "merit/Rural_Kent/"):
        for prefix, local_tier in _NAMED_MERIT_LEAGUES_RURAL_KENT_2010_2011:
            if _tier_startswith(path, prefix):
                return (local_tier, f"Level {local_tier}")
    if season in _SURREY_NINE_RUNG_PREMIER_SEASONS and _tier_startswith(path, "merit/Surrey/"):
        for prefix, local_tier in _NAMED_MERIT_LEAGUES_SURREY_PREMIER_NINE_RUNG:
            if _tier_startswith(path, prefix):
                return (local_tier, f"Level {local_tier}")
    if season in _SURREY_FOUR_CONF_SEASONS and _tier_startswith(path, "merit/Surrey/"):
        for prefix, local_tier in _NAMED_MERIT_LEAGUES_SURREY_FOUR_CONF:
            if _tier_startswith(path, prefix):
                return (local_tier, f"Level {local_tier}")
    if season in _SURREY_CHAMP_THREE_CONF_SEASONS and _tier_startswith(path, "merit/Surrey/"):
        for prefix, local_tier in _NAMED_MERIT_LEAGUES_SURREY_CHAMP_THREE_CONF:
            if _tier_startswith(path, prefix):
                return (local_tier, f"Level {local_tier}")
    if season in _SURREY_CHAMP_EASTWEST_SEASONS and _tier_startswith(path, "merit/Surrey/"):
        for prefix, local_tier in _NAMED_MERIT_LEAGUES_SURREY_CHAMP_EASTWEST:
            if _tier_startswith(path, prefix):
                return (local_tier, f"Level {local_tier}")
    if season in _SURREY_PREMIER_CHAMP_NS_SEASONS and _tier_startswith(path, "merit/Surrey/"):
        for prefix, local_tier in _NAMED_MERIT_LEAGUES_SURREY_PREMIER_CHAMP_NS:
            if _tier_startswith(path, prefix):
                return (local_tier, f"Level {local_tier}")
    # 2022-2023 / 2023-2024: no Championship / Conference rungs; ladder matches 2017-2020 positions
    # (Premier local 3, Division N at 3+N). Visible bands 1–6 after load_merit restamp.
    if season in ("2022-2023", "2023-2024") and _tier_startswith(path, "merit/NOWIRUL/"):
        for stem, local_tier in (
            ("NOWIRUL_BATHTIME", 3),
            ("NOWIRUL_COTTON_TRADERS_PREMIER", 3),
            ("BAINES", 4),
            ("Division_2", 5),
            ("Division_3", 6),
            ("Division_4", 7),
            ("Division_5", 8),
        ):
            if stem in path:
                return (local_tier, f"NOWIRUL {local_tier}")
    # 2016-2017: unnumbered ``Solent League`` is the merit apex (local 6), like ``Solent 1`` from
    # 2017-2018. Zeroth-map offset 5 + num 0 placed it at local 5 while ``Solent_League_2`` used
    # num 2 → local 7, leaving a gap at local 6.
    if season == "2016-2017" and _tier_startswith(path, "merit/Hampshire/Solent_League"):
        for suffix, local_tier in (
            ("Solent_League_4", 9),
            ("Solent_League_3", 8),
            ("Solent_League_2", 7),
            ("Solent_League", 6),
        ):
            stem = f"merit/Hampshire/{suffix}"
            norm_path = normalize_league_filepath(path)
            norm_stem = normalize_league_filepath(stem)
            if norm_path.startswith(norm_stem) and (
                len(norm_path) == len(norm_stem) or norm_path[len(norm_stem)] in "./"
            ):
                return (local_tier, f"Level {local_tier}")
    for prefix, local_tier in sorted(
        _NAMED_MERIT_LEAGUES.items(), key=lambda kv: len(kv[0]), reverse=True
    ):
        if _tier_startswith(path, prefix):
            return (local_tier, f"Level {local_tier}")
    return None


@functools.lru_cache(maxsize=8192)
def extract_tier(path_or_filename: str, season: str = CURRENT_SEASON) -> tuple[int, str]:
    """Extract tier from a league path or filename.

    Accepts either a bare filename (``"Premiership.json"``) or a relative path
    that includes the merit competition directory
    (``"merit/CANDY/Conference_1.json"``).  Merit paths are matched by
    ``"merit/<competition>"`` entries in each era's zeroth_tier_map.

    For merit paths, the returned tier number is **local** to the competition
    (1-based) and the name is competition-qualified (e.g. ``"Essex 2"``).
    """
    raw_path = path_or_filename.replace("\\", "/")
    raw_filename = raw_path.split("/")[-1]
    # Scrape sidecars under league_data/ (fixture-only index, meta URL cache, …) are not leagues.
    if raw_filename.startswith("_"):
        return (999, "Unknown Tier")

    normalized = normalize_league_filepath(raw_path)
    filename = normalized.split("/")[-1]

    override = _filename_override(filename, _WOMENS_FILENAME_OVERRIDES)
    if override is not None:
        return override

    playoff = _filename_override(filename, _PLAYOFF_FIXTURE_FILENAME_OVERRIDES)
    if playoff is not None:
        return playoff

    is_merit = normalized.startswith("merit/")

    result = _match_named_merit_leagues(normalized, season)
    if result is not None:
        if is_merit:
            comp = normalized.split("/")[1].replace("_", " ")
            return (result[0], _merit_tier_name(comp, result[0]))
        return result

    parts = normalized.split("/")
    parts[-1] = _strip_sponsor_prefix(parts[-1])
    cleaned = "/".join(parts)

    tier = extract_tier_men(cleaned, season)
    if tier is None:
        tier = extract_tier_women(cleaned, season)
    if tier is None:
        logger.warning(
            "Could not extract tier from: %s for season: %s",
            path_or_filename,
            season,
        )
        return (999, "Unknown Tier")

    if is_merit:
        comp = normalized.split("/")[1].replace("_", " ")
        return (tier[0], _merit_tier_name(comp, tier[0]))
    return tier


def extract_tier_men(filename: str, season: str) -> tuple[int, str] | None:
    season_start_year = int(season.split("-")[0])
    if season_start_year <= 2021:
        return extract_tier_men_pre_2021(filename, season)
    else:
        return extract_tier_men_current(filename, season)


def extract_tier_women(filename: str, season: str) -> tuple[int, str] | None:
    season_start_year = int(season.split("-")[0])
    if season_start_year <= 2018:
        return extract_tier_women_pre_2018(filename, season)
    else:
        return extract_tier_women_current(filename, season)


_SPONSOR_PREFIXES = [
    "Harvey's_Brewery_",
    "Harveys_Brewery_",
    "Harvey's_Wharf_IPA_",
    "Harveys_Wharf_IPA_",
    "Harvey's_Olympia_",
    "Harveys_Olympia_",
    "Harvey's_of_",
    "Harveys_of_",
    "Harvey\u2019s_Brewery_",
    "Bateman_BMW_",
    "Cotton_Traders_",
    "Group_1_Automotive_",
    "Tribute_",
    "Wadworth_",
    "Greene_King_IPA_",
    "Greene_King_",
    "Shepherd_Neame_",
    "6X_",
    "Snows_Group_",
    "SSE_",
    "Alban_Wise_Insurance_",
    "Ellis_Mediation_",
    "Fill_Your_Boots_",
    "Webb_Ellis_",
    "Sale_Sharks_",
    "County_Courier_Services_",
    "Howell_&_Co_",
    "Howell_and_Co_",
    "INDEPENDENT_E-NRG_",
    "Waterfall_",
    "Freshnet_",
    "Raging_Bull_",
    "UBS_",
    "Howell&_Co_",
    "High_Bridge_Jewellers_",
    "Euromanx_",
    "Five_Grain_",
]


def _league_title_sponsor_phrases_longest_first() -> tuple[str, ...]:
    """Human-readable sponsor labels (from :data:`_SPONSOR_PREFIXES`) for diagram title cleanup.

    Longest phrases first so e.g. ``Greene King IPA`` is removed before ``Greene King``.
    Apostrophes are normalised to ASCII for consistent matching against RFU titles.
    """
    seen_cf: set[str] = set()
    phrases: list[str] = []
    for p in _SPONSOR_PREFIXES:
        q = p.rstrip("_").replace("_", " ").strip().replace("\u2019", "'").replace("\u2018", "'")
        if not q:
            continue
        cf = q.casefold()
        if cf in seen_cf:
            continue
        seen_cf.add(cf)
        phrases.append(q)
    phrases.sort(key=len, reverse=True)
    return tuple(phrases)


LEAGUE_TITLE_SPONSOR_PHRASES = _league_title_sponsor_phrases_longest_first()

_NORMALIZED_SPONSOR_PREFIXES = tuple(
    normalize_filename_stem(s.rstrip("_")) for s in _SPONSOR_PREFIXES
)


@functools.lru_cache(maxsize=65536)
def _strip_sponsor_prefix(filename: str) -> str:
    """Remove known sponsor prefixes from league filenames."""
    if "/" in filename:
        dir_part, base = filename.rsplit("/", 1)
        prefix = f"{dir_part}/"
    else:
        base = filename
        prefix = ""
    suffix = ".json" if base.endswith(".json") else ""
    stem = base[: -len(suffix)] if suffix else base
    norm_stem = normalize_filename_stem(stem)
    for norm_sponsor in _NORMALIZED_SPONSOR_PREFIXES:
        token = f"{norm_sponsor}_"
        if norm_stem.startswith(token):
            norm_stem = norm_stem[len(token) :]
            break
        if norm_stem == norm_sponsor:
            norm_stem = ""
            break
    return f"{prefix}{norm_stem}{suffix}"


def extract_tier_men_current(filename: str, season: str) -> tuple[int, str] | None:
    """Extract tier from 2022-2023 onwards filename format."""
    if filename == "Premiership.json":
        return (1, "Premiership")
    if filename == "Championship.json":
        return (2, "Championship")

    cleaned = _strip_sponsor_prefix(filename)

    zeroth_tier_map = {
        "National_League": 2,
        "Regional": 4,
        "Cumbria_Conference": 7,
        "Counties": 6,
        # Merit entries: values are local offsets (absolute - COMPETITION_OFFSETS)
        "merit/East_Midlands/East_Midlands": 0,
        "merit/Hampshire/Counties": 0,
        "merit/Herts_Middlesex/Merit_Championship": 1,
        "merit/Herts_Middlesex/Merit_North": 2,
        "merit/Herts_Middlesex/Merit_South": 2,
        "merit/Sussex/Counties": 0,
        "merit/CANDY": 0,
        "merit/Devon": (1 if season >= "2025-2026" else 0),
        "merit/East_Midlands": 1,
        "merit/Eastern_Counties": 0,
        # Essex 2022-2023 renamed Division_1 to Premier_Division (no Division_1 that
        # season). Specific prefix gives "Premier_Division" → 1+0=1 so it slots into
        # the merit pyramid as local tier 1 instead of tier 0 (which created a gap).
        "merit/Essex/Premier": 1,
        "merit/Essex": 0,
        "merit/GRFU_District": 0,
        "merit/Hampshire/Solent": 5,
        "merit/Hampshire": 6,
        "merit/Herts_Middlesex": 0,
        "merit/Leicestershire": 0,
        "merit/Middlesex": 1,
        "merit/Midlands_Reserve": 0,
        "merit/Lancashire/Premier": 1,
        # Lancashire merit always uses offset 1: it never has a Championship-style
        # second-named tier above the divisions (unlike NOWIRUL 2017-2020), so the
        # Premier league is local 1 directly. Without this, ADM_Premier_Division
        # in 2018-2020 was misplaced at local 2, leaving a gap at local 1.
        "merit/Lancashire": 1,
        "merit/NOWIRUL/Premier": 1,
        "merit/NOWIRUL": (
            2 if "2016-2017" <= season <= "2019-2020" else 0 if season == "2020-2021" else 1
        ),
        "merit/Nottinghamshire": 0,
        "merit/Rural_Kent": 0,
        "merit/Surrey": 1,
        "merit/Sussex": 3,
    }
    for prefix, offset in zeroth_tier_map.items():
        if _tier_startswith(cleaned, prefix):
            num = get_number_from_tier_name(cleaned, prefix)
            tier = offset + num
            return (tier, mens_current_tier_name(tier))

    return None


def extract_tier_women_current(filename: str, season: str) -> tuple[int, str] | None:
    """Extract tier from 2019-2020 onwards filename format."""
    basename = normalize_league_filepath(filename).split("/")[-1]
    if _tier_startswith(basename, "Women_Premiership"):
        return (101, "Premiership Women's")

    zeroth_tier_map = {
        "Women_Championship": 101,
        "Women_NC": 103,
    }
    for prefix, offset in zeroth_tier_map.items():
        if _tier_startswith(basename, prefix):
            num = get_number_from_tier_name(basename, prefix)
            tier = offset + num
            return (tier, womens_current_tier_name(tier))
    return None


# London/SE county bands sat directly below London 3 in 1999-2000 (London 4 did not exist).
# Filename offsets assume a tier-8 London 4 rung; demote one level for that season only.
_LONDON_SE_COUNTY_NO_LONDON4_SEASON = "1999-2000"
_LONDON_SE_COUNTY_PREFIXES = frozenset(
    {
        "Eastern_Counties",
        "East_Counties",
        "Hampshire",
        "Sussex",
        "Herts_Middlesex",
        "Kent",
        "Surrey",
    }
)


def extract_tier_men_pre_2021(filename: str, season: str) -> tuple[int, str] | None:
    """Extract tier from 2021-2022 and earlier filename format."""
    filename = _strip_sponsor_prefix(filename)
    if filename.startswith("x") and len(filename) > 1 and filename[1].isupper():
        filename = filename[1:]

    pre_champ = season < "2009-2010"
    london_se_no_london4 = season == _LONDON_SE_COUNTY_NO_LONDON4_SEASON

    zeroth_tier_map = {
        "National_League": (1 if pre_champ else 2),
        "North_Midlands": 8,
        "North_Mids": 8,
        "North_Lancs_Cumbria": 7,
        "North_Lancashire": 7,
        "North_Lancs": 7,
        "North": 5,
        "Midlands_East_(South)_A": 11,
        "Midlands_East_(South)_B": 11,
        "Midlands_East_(North)_A": 11,
        "Midlands_East_(North)_B": 11,
        "Midlands": 5,
        "London": 5,
        "South_West_Pilot": 6,
        "South_West": 5,
        # 2021-2022: Cumbria One tied with North Two West at abs 7 under the plain
        # >=2018-2019 offset; demoted one level to sit below North Two West instead.
        "Cumbria": (7 if season == "2021-2022" else (6 if season >= "2018-2019" else 8)),
        # ``Durham_Nthmland_1`` slugifies from ``Durham/N'thm'land 1``; the apostrophe
        # variant prefix matches but ``len(prefix)`` leaves no ordinal tail, so every
        # numbered division collapsed to tier 6.  ``Durham_Nthmland`` must precede it.
        "Durham_Nthmland": 6,
        "Durham_Northumberland": 6,
        "Durham_N'thm'land": 6,
        "Essex": 8,
        "Eastern_Counties": 8,
        "Hampshire": (9 if season >= "2018-2019" else 8),
        "Sussex": 8,
        "Herts_Middlesex": 8,
        "Kent": 8,
        "Surrey": 8,
        "Berks_Bucks_&_Oxon": 8,
        "Berks_Bucks_and_Oxon": 8,
        # 1999-2000 only: RFU ran combined Berks/Dorset/Wilts county bands before splitting.
        "Berks_Dorset_Wilts": 7,
        "Bucks_Oxon": 8,
        "Cornwall_Devon": 8,
        "Cornwall": 8,
        "Devon": 8,
        "Dorset_&_Wilts": 7,
        "Dorset_and_Wilts": 7,
        "Dorset": 7,
        "Gloucester": 8,
        "Somerset": 8,
        "Southern_Counties": 7,
        "Western_Counties": 7,
        "Yorkshire": 6,
        # Same regional band as South_Lancs_Cheshire; the >=2018 bump was off by one for 2018-2019.
        "Lancs_Cheshire": (6 if season <= "2018-2019" else 7),
        "South_Lancs_Cheshire": 6,
        "Lancashire_(North)": 8,
        "Cheshire": 8,
        "Merseyside": 8,
        "NC_Lancashire": 8,
        "NC_Midlands": 8,
        "Staffordshire": 8,
        "Warwickshire": 8,
        "NLD_Leics": 8,
        # One level below other offset-8 county leagues (tier 9 base, not 8).
        "NLD_N_Leics": 9,
        "Derbys_N_Leics": 9,
        "East_Mids_S_Leics": 8,
        "East_Midlands": 8,
        "Notts_Lincs": 9,
        "East_Counties": 8,
        # Merit entries: values are local offsets (absolute - COMPETITION_OFFSETS)
        "merit/East_Midlands/East_Midlands": 0,
        "merit/Hampshire/Counties": 0,
        "merit/Herts_Middlesex/Merit_Championship": 1,
        "merit/Herts_Middlesex/Merit_North": 2,
        "merit/Herts_Middlesex/Merit_South": 2,
        "merit/Sussex/Counties": 0,
        "merit/CANDY": 0,
        "merit/Devon": 0,
        "merit/East_Midlands": 1,
        "merit/Eastern_Counties": 0,
        "merit/Essex": 0,
        "merit/GRFU_District": 0,
        "merit/Hampshire/Solent": 5,
        "merit/Hampshire": (5 if season < "2014-2015" else 6),
        "merit/Herts_Middlesex": 0,
        "merit/Leicestershire": (1 if season < "2015-2016" else 0),
        "merit/Middlesex": 0,
        "merit/Midlands_Reserve": 0,
        "merit/Lancashire/Premier": 1,
        # Lancashire merit always uses offset 1: it never has a Championship-style
        # second-named tier above the divisions (unlike NOWIRUL 2017-2020), so the
        # Premier league is local 1 directly.
        "merit/Lancashire": 1,
        "merit/NOWIRUL/Premier": 1,
        "merit/NOWIRUL": (
            2 if "2016-2017" <= season <= "2019-2020" else 0 if season == "2020-2021" else 1
        ),
        "merit/Nottinghamshire": 0,
        # Rural Kent 2013-2018 has a single "Premier 2 East" file at the top of the merit
        # pyramid; the `_2_` is the tier number, so a specific prefix forces num extraction
        # past "Premier" (which would otherwise return 0).
        "merit/Rural_Kent/Premier": 0,
        "merit/Rural_Kent": 0,
        "merit/Surrey": 1,
        "merit/Sussex": 3,
    }
    if filename.startswith("Premiership"):
        return (1, "Premiership")
    if filename.startswith("Championship"):
        return (2, "Championship")
    for prefix, offset in zeroth_tier_map.items():
        if _tier_startswith(filename, prefix):
            num = get_number_from_tier_name(filename, prefix)
            if (
                prefix in ("Berks_Bucks_&_Oxon", "Berks_Bucks_and_Oxon")
                and season < "2004-2005"
                and "Premier" not in filename
            ):
                num -= 1
            tier = offset + num
            main_pyramid_prefixes = {
                "North",
                "Midlands",
                "London",
                "South_West",
                "South_West_Pilot",
            }
            if pre_champ and prefix in main_pyramid_prefixes:
                tier -= 1
            if london_se_no_london4 and prefix in _LONDON_SE_COUNTY_PREFIXES:
                tier -= 1
            if prefix == "National_League":
                # Filename league number is authoritative (NL3 stays NL3; never "Regional 1").
                return (tier, f"National League {num}")
            # Neutral map titles for pre-2022 eras (avoid anachronistic Regional/Counties wording).
            return (tier, f"Level {tier}")
    return None


def extract_tier_women_pre_2018(filename: str, season: str) -> tuple[int, str] | None:
    if season < "2012-2013":
        return extract_tier_women_pre_2012(filename, season)
    basename = normalize_league_filepath(filename).split("/")[-1]
    if _tier_startswith(basename, "Women_Premiership"):
        return (101, "Premiership Women's")
    if _tier_startswith(basename, "Women_Championship"):
        if "2" in basename:
            return (103, "Championship 2")
        else:
            return (102, "Championship 1")
    num = get_number_from_tier_name(basename, "")
    if basename.startswith("Women") and num != 0:
        return (103 + num, f"National Challenge {num}")
    return None


def extract_tier_women_pre_2012(filename: str, season: str) -> tuple[int, str] | None:
    """Normalize RFU legacy ``w*`` / RFUW filenames, then classify tiers.

    Before the RFUW **2007–2008** restructure there was no separate Championship tier: the top
    flight was split into Premiership 1 / Premiership 2, and National Challenge sat one level
    higher on the numbering scale used post-restructure — i.e. **NC *n*** maps to ``102 + n``
    (tier 103+), not ``103 + n`` (tier 104+).

    Seasons **2007–2008 onward** normalize ``wPremiership_*`` to a single Women's Premiership
    tier (101).
    """

    if filename.startswith("x") and len(filename) > 1:
        filename = filename[1:]
    if filename.startswith("RFUW_"):
        filename = filename.replace("RFUW_", "Women's_")

    pre_rfuw_restructure = season < "2007-2008"

    # Dual-tier Premiership (no Championship) plus bumped NC numbering — eras before 2007–2008.
    if pre_rfuw_restructure and filename.startswith("wPremiership"):
        num = get_number_from_tier_name(filename, "wPremiership")
        if num == 1:
            return (101, "Premiership 1 Women's")
        if num == 2:
            return (102, "Premiership 2 Women's")
        # Basename ``wPremiership`` with no ordinal — treat as the top tier.
        return (101, "Premiership Women's")

    if filename.startswith("wPrem"):
        filename = "Women's_Premiership.json"
    elif filename.startswith("w") and not filename.startswith("Women"):
        filename = "Women's_NC_" + filename[1:]
    if filename.startswith("NC_"):
        filename = "Women's_" + filename
    if filename.endswith("A.json"):
        filename = filename.removesuffix("A.json") + "1.json"
    elif filename.endswith("B.json"):
        filename = filename.removesuffix("B.json") + "2.json"

    if pre_rfuw_restructure:
        if filename.startswith("Women's_Premiership"):
            return (101, "Premiership Women's")
        num_nc = get_number_from_tier_name(filename, "")
        if filename.startswith("Women") and num_nc != 0:
            return (102 + num_nc, f"National Challenge {num_nc}")
        return None

    return extract_tier_women_pre_2018(filename, "2012-2013")


def get_number_from_tier_name(filename: str, prefix: str) -> int:
    other_words = filename.removesuffix(".json")[len(prefix) :].lstrip("/_").split("_")
    num_map = {
        "Prem": 0,
        "Premier": 0,
        "1": 1,
        "One": 1,
        "First": 1,
        "A": 1,
        "Championship": 1,
        "2": 2,
        "Two": 2,
        "Second": 2,
        "B": 2,
        "3": 3,
        "Three": 3,
        "Third": 3,
        "C": 3,
        "4": 4,
        "Four": 4,
        "Fourth": 4,
        "D": 4,
        "5": 5,
        "Five": 5,
        "Fifth": 5,
        "6": 6,
        "Six": 6,
        "Sixth": 6,
        "7": 7,
        "Seven": 7,
        "Seventh": 7,
        "8": 8,
        "Eight": 8,
        "9": 9,
        "Nine": 9,
        "D1": 1,
        "D2": 2,
        "D3": 3,
        "D4": 4,
        "D5": 5,
        "1N": 1,
        "1S": 1,
        "2N": 2,
        "2S": 2,
        "2NE": 2,
        "2SW": 2,
        "3N": 3,
        "3S": 3,
        "3NE": 3,
        "3SW": 3,
        "4N": 4,
        "4S": 4,
        "4NE": 4,
        "4SW": 4,
        "5A": 5,
        "5B": 5,
        "5C": 5,
        "5N": 5,
        "5S": 5,
        "5NE": 5,
        "5SW": 5,
        "6N": 6,
        "6S": 6,
        "6NE": 6,
        "6SW": 6,
        "7N": 7,
        "7S": 7,
        "7NE": 7,
        "7SW": 7,
    }
    num = 0
    for part in other_words:
        if part in num_map:
            num = num_map[part]
            break
        if len(part) == 1 and part.isalpha():
            num = ord(part.upper()) - ord("A") + 1
            break
    return num

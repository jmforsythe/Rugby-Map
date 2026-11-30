from __future__ import annotations

import argparse
import json
import re
import urllib.parse
from pathlib import Path

from bs4 import BeautifulSoup, Tag

from core import AntiBotDetectedError, League, LeagueInfo, Team, make_request
from core.config import CURRENT_SEASON
from rugby import DATA_DIR

_PYRAMID_COMPETITIONS = [
    1699,  # South West
    1597,  # Midlands
    261,  # London and SE
    1623,  # Northern
    1605,  # National Leagues
]

_MERIT_COMPETITIONS = [
    183,  # 'IMPACT' Rugby North West Leagues
    230,  # Lancashire County Rugby Union Leagues (historical)
    202,  # Hampshire Merit Tables (primary; Counties 5/6 live here for most seasons)
    # Hampshire also lists Counties 5/6 on competition 2330 from 2018-2019 onward — duplicate
    # meta-page IDs for the same leagues we store under comp 202 (e.g. Counties_5_Hampshire.json).
    2330,  # Hampshire Counties 5/6 (alternate RFU competition ID; do not scrape separately)
    1600,  # Midlands Reserve Team Leagues
    252,  # Leicestershire Competitions
    1694,  # Group 1 Automotive Essex Merit League
    180,  # Yorkshire League & Merit Tables
    100,  # East Midlands Leagues
    1729,  # Surrey County Leagues
    1770,  # GRFU District Leagues
    77,  # Devon Merit Tables
    206,  # Harvey's Brewery Sussex Leagues
    104,  # Eastern Counties Greene King
    1596,  # Middlesex Merit Tables
    1681,  # Rural Kent Leagues
    1636,  # Nottinghamshire RFU Security Plus Pennant
    49,  # CANDY League
    209,  # Hertfordshire & Middlesex Merit Tables
]


def _competition_urls(competition_ids: list[int], season: str) -> list[str]:
    return [
        f"https://www.englandrugby.com/fixtures-and-results/search-results?competition={c}&season={season}"
        for c in competition_ids
    ]


def get_meta_league_urls(season: str) -> list[str]:
    """Get pyramid meta league URLs for the given season."""
    return _competition_urls(_PYRAMID_COMPETITIONS, season)


def get_merit_meta_league_urls(season: str) -> list[str]:
    """Get merit/district meta league URLs for the given season."""
    return _competition_urls(_MERIT_COMPETITIONS, season)


PREM_MAP = {
    "2026-2027": "77026",
    "2025-2026": "68225",
    "2024-2025": "67686",
    "2023-2024": "51168",
    "2022-2023": "42405",
    "2021-2022": "35441",
    "2020-2021": "69325",
    "2019-2020": "69319",
    "2018-2019": "69315",
    "2017-2018": "69311",
    "2016-2017": "24",
    "2015-2016": "69308",
    "2014-2015": "",
    "2013-2014": "",
    "2012-2013": "",
    "2011-2012": "",
    "2010-2011": "",
    "2009-2010": "",
    "2008-2009": "",
    "2007-2008": "",
    "2006-2007": "",
    "2005-2006": "",
    "2004-2005": "",
    "2003-2004": "",
    "2002-2003": "",
    "2001-2002": "",
    "2000-2001": "",
}

CHAMP_MAP = {
    "2026-2027": "76143",
    "2025-2026": "67198",
    "2024-2025": "57597",
    "2023-2024": "47253",
    "2022-2023": "39369",
    "2021-2022": "33636",
    "2020-2021": "31117",
    "2019-2020": "21751",
    "2018-2019": "14205",
    "2017-2018": "11215",
    "2016-2017": "10222",
    "2015-2016": "9209",
    "2014-2015": "8279",
    "2013-2014": "7391",
    "2012-2013": "6585",
    "2011-2012": "5782",
    "2010-2011": "4971",
    "2009-2010": "4252",
    "2008-2009": "",
    "2007-2008": "",
    "2006-2007": "",
    "2005-2006": "",
    "2004-2005": "",
    "2003-2004": "",
    "2002-2003": "",
    "2001-2002": "",
    "2000-2001": "",
}


def get_leagues(season: str) -> list[LeagueInfo]:
    """Get initial league list for the given season."""
    leagues: list[LeagueInfo] = []
    parent_url = "https://www.englandrugby.com/fixtures-and-results"
    prem_div = PREM_MAP.get(season, "")
    if prem_div:
        leagues.append(
            {
                "name": "Premiership",
                "url": f"https://www.englandrugby.com/fixtures-and-results/search-results?competition=5&division={prem_div}&season={season}",
                "parent_url": parent_url,
            }
        )
    champ_div = CHAMP_MAP.get(season, "")
    if champ_div:
        leagues.append(
            {
                "name": "Championship",
                "url": f"https://www.englandrugby.com/fixtures-and-results/search-results?competition=173&division={champ_div}&season={season}",
                "parent_url": parent_url,
            }
        )
    return leagues


def get_womens_meta_league_urls(season: str) -> list[str]:
    """Get women's meta league URLs for the given season."""
    return [
        f"https://www.englandrugby.com/fixtures-and-results/search-results?competition=1782&season={season}"
    ]


WOMENS_PREM_MAP = {
    "2026-2027": "77343",
    "2025-2026": "68284",
    "2024-2025": "58646",
    "2023-2024": "49157",
    "2022-2023": "41643",
    "2021-2022": "33312",
    "2020-2021": "31109",
    "2019-2020": "24448",
    "2018-2019": "14816",
    "2017-2018": "11607",
}


def get_womens_leagues(season: str) -> list[LeagueInfo]:
    """Get initial women's league list for the given season."""
    if season < "2017-2018":
        return []
    return [
        {
            "name": "Women's Premiership",
            "url": f"https://www.englandrugby.com/fixtures-and-results/search-results?competition=1764&division={WOMENS_PREM_MAP[season]}&season={season}",
            "parent_url": "https://www.englandrugby.com/fixtures-and-results",
        }
    ]


def _meta_cache_path(season: str) -> Path:
    return DATA_DIR / "league_data" / season / "_meta_leagues_cache.json"


def load_meta_cache(season: str) -> dict[str, list[LeagueInfo]] | None:
    """Load cached meta league results for a season, if available."""
    path = _meta_cache_path(season)
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_meta_cache(season: str, cache: dict[str, list[LeagueInfo]]) -> None:
    """Save meta league results to disk for a season."""
    path = _meta_cache_path(season)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2, ensure_ascii=False)
    print(f"  Meta league cache saved to {path}")


def normalize_rfu_league_url(league_url: str, season: str) -> str:
    """Normalize an RFU league page URL for storage and comparison."""
    parsed_url = urllib.parse.urlparse(league_url)
    query_params = urllib.parse.parse_qs(parsed_url.query)
    if "season" not in query_params:
        query_params["season"] = [season]
    new_query = urllib.parse.urlencode(query_params, doseq=True)
    return urllib.parse.urlunparse(
        (
            parsed_url.scheme,
            parsed_url.netloc,
            parsed_url.path,
            parsed_url.params,
            new_query,
            "tables",
        )
    )


def rfu_league_url_key(url: str) -> tuple[str, str, str]:
    """Return ``(competition, division, season)`` for comparing RFU league URLs."""
    params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    return (
        params.get("competition", [""])[0],
        params.get("division", [""])[0],
        params.get("season", [""])[0],
    )


def rfu_league_lookup_key(url: str, league_name: str) -> tuple[str, str]:
    """Return ``(competition, league_name)`` for disambiguating generic merit names."""
    return (rfu_league_url_key(url)[0], league_name)


def load_meta_league_urls_by_key(season: str) -> dict[tuple[str, str], str]:
    """Map ``(competition, league_name)`` to normalized URL from ``_meta_leagues_cache.json``.

    Keyed by competition too: merit names like "Division 2" exist in several
    competitions (Essex, Middlesex, ...).
    """
    cache = load_meta_cache(season)
    if not cache:
        return {}
    by_key: dict[tuple[str, str], str] = {}
    for leagues in cache.values():
        for league in leagues:
            url = normalize_rfu_league_url(league["url"], season)
            by_key[rfu_league_lookup_key(url, league["name"])] = url
    return by_key


def fetch_live_leagues(season: str) -> list[LeagueInfo]:
    """Fetch all RFU league links for *season* by scraping meta pages (no disk cache)."""
    leagues: list[LeagueInfo] = []
    leagues.extend(get_leagues(season))
    leagues.extend(get_womens_leagues(season))
    meta_urls = (
        get_meta_league_urls(season)
        + get_merit_meta_league_urls(season)
        + get_womens_meta_league_urls(season)
    )
    for meta_url in meta_urls:
        leagues.extend(scrape_leagues_from_page(meta_url))
    return leagues


def fetch_live_league_urls_by_name(season: str) -> dict[tuple[str, str], str]:
    """Map ``(competition, league_name)`` to normalized URL from a live RFU scrape."""
    by_key: dict[tuple[str, str], str] = {}
    for league in fetch_live_leagues(season):
        url = normalize_rfu_league_url(league["url"], season)
        by_key[rfu_league_lookup_key(url, league["name"])] = url
    return by_key


def scrape_meta_leagues(
    meta_urls: list[str], season: str
) -> tuple[list[LeagueInfo], dict[str, list[LeagueInfo]]]:
    """Scrape leagues from meta URLs, using and updating a disk cache.

    Returns (leagues, updated_cache).
    """
    cache = load_meta_cache(season) or {}
    leagues: list[LeagueInfo] = []

    for meta_url in meta_urls:
        if meta_url in cache:
            cached = cache[meta_url]
            print(f"\n  Using cached results for {meta_url} ({len(cached)} leagues)")
            leagues.extend(cached)
        else:
            scraped = scrape_leagues_from_page(meta_url)
            cache[meta_url] = scraped
            leagues.extend(scraped)

    save_meta_cache(season, cache)
    return leagues, cache


def clean_filename(text: str) -> str:
    """Convert text to a safe filename"""
    from core.slugs import slugify_content

    text = re.sub(r'[<>:"/\\|?*]', " ", text)
    return slugify_content(text)


def _is_all_zero_row(row: Tag, team_cell: Tag) -> bool:
    """Check whether every stat column in a table row is zero.

    Teams with all zeros were never actually in this league (e.g. listed
    due to an admin error on the source website).
    """
    stat_cells = [td for td in row.find_all("td") if td is not team_cell]
    numeric_values: list[int] = []
    for td in stat_cells:
        text = td.get_text(strip=True).lstrip("-")
        if text.isdigit():
            numeric_values.append(int(text))
    return len(numeric_values) > 0 and all(v == 0 for v in numeric_values)


def scrape_teams_from_league(
    league_url: str, league_name: str, season: str, referer: str | None = None
) -> list[Team]:
    print(f"Scraping teams from: {league_url}")

    response = make_request(league_url, referer=referer, delay_seconds=1)
    soup = BeautifulSoup(response.content, "html.parser")

    teams = []

    # Find all table cells with class containing "coh-style-team-name"
    team_cells = soup.find_all(
        "td", class_=lambda x: isinstance(x, str) and "coh-style-team-name" in x
    )

    skipped_zero_teams: list[str] = []

    for cell in team_cells:
        # Find the href within the cell
        link = cell.find("a", href=True)
        if link:
            team_name = link.get_text(strip=True)
            if re.match(r"^w[A-Z]", team_name):
                team_name = team_name[1:]
            team_url = link["href"]

            # Make absolute URL if needed
            if team_url.startswith("/"):
                team_url = f"https://www.englandrugby.com{team_url}"

            row = cell.find_parent("tr")
            if row and _is_all_zero_row(row, cell):
                skipped_zero_teams.append(team_name)
                continue

            # Find image sibling
            img = cell.find("img")
            team_image_url: str | None = None
            if img and img.get("src"):
                team_image_url = img["src"]
                # Make absolute URL if needed
                if team_image_url and team_image_url.startswith("/"):
                    team_image_url = f"https://www.englandrugby.com{team_image_url}"

            teams.append({"name": team_name, "url": team_url, "image_url": team_image_url})

    if skipped_zero_teams:
        print(
            f"  Skipped {len(skipped_zero_teams)} all-zero teams: {', '.join(skipped_zero_teams)}"
        )
    print(f"  Found {len(teams)} teams in {league_name}")
    return teams


_TEAM_ID_RE = re.compile(r"[?&]team=(\d+)")


def _team_key_id(team: Team) -> str | None:
    match = _TEAM_ID_RE.search(team.get("url") or "")
    return match.group(1) if match else None


def _is_alphabetical(teams: list[Team]) -> bool:
    names = [t["name"].casefold() for t in teams]
    return names == sorted(names)


def _same_query(url_a: str | None, url_b: str | None) -> bool:
    """Same RFU URL up to query-parameter order and fragment."""

    def query(url: str | None) -> dict[str, list[str]]:
        return urllib.parse.parse_qs(urllib.parse.urlparse(url or "").query)

    return query(url_a) == query(url_b)


def merge_team_order(existing: list[Team], scraped: list[Team]) -> list[Team]:
    """Scraped teams in ``existing``'s order, so a mid-season rescrape doesn't reorder a file.

    RFU tables list teams in standings order, which changes week to week, while files
    scraped pre-season are alphabetical. Teams are matched by RFU team id, then by name
    (the RFU sometimes re-issues a team's id). A matched team keeps its existing name —
    a mid-season RFU rename (e.g. "Harrogate II" -> "Harrogate Georgians") can lose the
    team its ``club_names.json`` mapping and so its map location — and only takes the
    scraped url/crest when they really changed. Teams no longer listed are dropped; new
    ones are appended, or slotted in alphabetically when ``existing`` was alphabetical.
    """
    by_id = {tid: t for t in scraped if (tid := _team_key_id(t))}
    by_name = {t["name"].casefold(): t for t in scraped}
    merged: list[Team] = []
    used: set[int] = set()
    for old in existing:
        tid = _team_key_id(old)
        new = by_id.get(tid) if tid else None
        reissued_id = new is None
        if new is None:
            new = by_name.get(old["name"].casefold())
        if new is None or id(new) in used:
            continue
        used.add(id(new))
        if new["name"] != old["name"]:
            print(f"  RFU now lists {old['name']!r} as {new['name']!r}; keeping the existing name")
        kept: Team = dict(old)  # type: ignore[assignment]
        if not _same_query(old.get("url"), new.get("url")):
            kept["url"] = new["url"]
        # Crests are served per team id, and a re-issued id usually has none yet (403).
        if not reissued_id and new.get("image_url") != old.get("image_url"):
            kept["image_url"] = new.get("image_url")
        merged.append(kept)
    added = [t for t in scraped if id(t) not in used]
    if not added:
        return merged
    if _is_alphabetical(existing):
        return sorted(merged + added, key=lambda t: t["name"].casefold())
    return merged + added


def scrape_leagues_from_page(page_url: str) -> list[LeagueInfo]:
    """Scrape league links from the related-leagues-overview div"""
    print(f"\nScraping leagues from: {page_url}")

    response = make_request(page_url, delay_seconds=0.5)
    soup = BeautifulSoup(response.content, "html.parser")

    # Find the div with id "related-leagues-overview"
    leagues_div = soup.find("div", id="related-leagues-overview")

    if not isinstance(leagues_div, Tag):
        print('  Warning: Could not find div with id "related-leagues-overview"')
        return []

    leagues: list[LeagueInfo] = []

    # Find all hrefs within this div
    links = leagues_div.find_all("a", href=True)

    for link in links:
        league_name = link.get_text(strip=True)
        league_url = link["href"]

        # Make absolute URL if needed
        if league_url.startswith("/"):
            league_url = f"https://www.englandrugby.com{league_url}"

        if league_name and league_url:
            leagues.append({"name": league_name, "url": league_url, "parent_url": page_url})

    print(f"  Found {len(leagues)} leagues")
    return leagues


_BANNED_WORDS = [
    "playoff",
    "play",
    "play-off",
    "phase",
    "shield",
    "trophy",
    "plate",
    "salver",
    "bowl",
    "1a",
    "1b",
    "1c",
    "2a",
    "2b",
    "2c",
    "3a",
    "3b",
    "3c",
    "cup",
    "pool",
    "vets",
    "veterans",
    "vase",
    "colts",
    "play-offs",
    "scrapped",
    "waterfall",
    "archived",
    "friendlies",
    "crossover",
    "jug",
    "reserve",
    "combined",
    "gold",
    "silver",
]

_JUNIOR_LEAGUE_RE = re.compile(r"(?ix)(?<![a-z0-9])(?:u\d{1,2}|under[\s-]*\d{1,2})(?![a-z0-9])")


def _is_junior_league(name: str) -> bool:
    """Return whether a league name identifies an age-grade competition."""
    words = {word.strip("()[],-") for word in name.lower().split()}
    return bool(_JUNIOR_LEAGUE_RE.search(name)) or bool(words & {"junior", "youth"})


_BANNED_DIVISION_IDS = {
    # NOWIRUL Conference A/B/C — umbrella sub-splits of Premier/Championship League
    5486,
    5487,  # 2010-2011 Bateman BMW Conference A, B
    6330,
    6331,  # 2011-2012 Bateman BMW Conference A, B
    7444,
    7445,  # 2013-2014 Bateman BMW Conference A, B
    8275,
    8276,  # 2014-2015 Bateman BMW Conference A, B
    9099,
    9100,  # 2015-2016 Cotton Traders Conference A, B
    14291,
    14292,
    14293,  # 2018-2019 Cotton Traders Conference A, B, C
    28796,
    28797,
    28561,  # 2019-2020 NOWIRUL Cotton Traders Conference A, B, C
    # Cornwall 1/2 — sub-splits of Cornwall League (upper/lower half)
    9911,
    9912,  # 2016-2017 Tribute Cornwall 1, 2
    10978,
    10979,  # 2017-2018 Tribute Cornwall 1, 2
    # EC Div Three North Merit Table / Youngs Bitter — duplicate merit tables
    18964,  # 2018-2019 EC Div Three North Merit Table
    11170,  # 2017-2018 Youngs Bitter
    # Lancs/Cheshire — umbrella and performance splits
    10980,  # 2017-2018 Division Three (umbrella of North/South)
    # EC Salver — Eastern Counties performance splits
    28774,
    28775,  # 2019-2020 Eastern Counties Salver splits
    # CANDY Conference/Division — sub-splits of UBS Candy League
    7443,
    7449,  # 2013-2014 Conference 1, 2
    9102,  # 2015-2016 Division 1
    # LRU Conference — umbrella of LRU Division teams
    4945,  # 2010-2011 LRU Conference
    5695,  # 2011-2012 LRU Conference
    # Yorkshire Four Premier — performance split of Four NW/SE
    33338,  # 2021-2022 Yorkshire Four Premier
    # Women's NC South West A/B — performance splits of geographic North/South
    5526,
    5527,  # 2010-2011 RFUW NC South West A, B
    6370,
    6371,  # 2011-2012 NC South West A, B
    9139,  # 2015-2016 Women's Merit Table
    # Sussex 2/3 Premier/Championship — second-half performance splits
    31529,
    31528,  # 2021-2022 Sussex 2 Premier, Championship
    31533,
    31532,  # 2021-2022 Sussex 3 Premier, Championship
    36759,
    36765,  # 2021-2022 Sussex 2 Championship, Premier (new IDs)
    36927,
    37770,  # 2021-2022 Sussex 3 Championship, Premier (new IDs)
    36762,
    37775,
    37777,  # 2021-2022 Harvey's Olympia Sussex 3 Conference A, All, B
    48970,  # 2023-2024 Harvey's Wharf IPA Counties 4 Sussex Conference
    53453,  # 2023-2024 Sussex Combined
    57770,  # 2024-2025 Sussex Conference
    73164,  # 2025-2026 Sussex Conference
    # LRU Conference — additional season IDs
    5060,  # 2010-2011 LRU Conference (alt ID)
    5818,  # 2011-2012 LRU Conference (alt ID)
    # CANDY Conference/Division — additional season IDs
    8033,
    8034,  # 2013-2014 Conference 1, 2 (alt IDs)
    9721,  # 2015-2016 Division 1 (alt ID)
    # Eagle IPA / Youngs Bitter — East Midlands duplicate merit tables
    10808,  # 2016-2017 Eagle IPA 2
    # GRFU District — Bristol & Gloucester lower-level district leagues
    11499,
    11500,
    11501,
    11502,  # 2017-2018 Gloucester & District A, B, C, D
    11503,
    11504,
    11505,  # 2017-2018 Bristol & District A, B, C
    # Waterfall Solent — Hampshire sub-splits (word-banned but pre-existing files)
    11911,
    11912,
    11915,  # 2017-2018 Waterfall Solent 2, 3, 4
    # Lancs/Cheshire — additional season IDs
    13342,  # 2017-2018 Division Three (alt ID)
    28923,  # 2019-2020 Lancs/Cheshire One Premier
    28997,  # 2019-2020 Lancs/Cheshire Two Premier
    37515,  # 2021-2022 Yorkshire Four Premier (alt ID)
    # Cumbria Conference — umbrella splits
    44763,
    44764,  # 2022-2023 Cumbria Conference 1, 2
    # Counties phase / performance splits — additional season IDs
    44004,  # 2022-2023 Middlesex Division 4 Conference
    47823,
    49525,  # 2023-2024 Hampshire Counties 4A, 4B
    # Lancashire & Cheshire Conference — 2025-2026 splits
    73691,
    73692,  # 2025-2026 Major Conference, Minor Conference
    # Hampshire Premiership — sub-splits of Hampshire merit
    71148,
    71149,
    71150,  # 2025-2026 Premiership North, South West, South East
    # Herts Middlesex Table — generic-named merit tables
    68220,
    68221,  # 2025-2026 Table 1, 2
    69496,
    73475,  # 2025-2026 Table 3, 3C
    # Devon One Promotion / Ranking — performance splits of Tribute Devon One
    4754,  # 2009-2010 Tribute Devon One Promotion
    4755,  # 2009-2010 Tribute Devon One Ranking
    # South West Pilot League — one-off pilot pool, not part of the pyramid
    9944,  # 2016-2017 South West Pilot League
    # Women's merit tables that duplicate or aggregate other women's leagues
    14075,  # 2018-2019 NC Midlands Merit
    14076,  # 2018-2019 NC Lancashire Merit
    28136,  # 2018-2019 Eastern Counties Women's Merit Table
    # Somerset Three South — short-lived 2003-2004 league, not a real pyramid tier
    2033,  # 2003-2004 Somerset Three South
}

_BANNED_FILENAMES = [
    "Yorkshire_Division_Four_Premier.json",
    "Pilot_League.json",
    "Tribute_Duchy_League.json",
    "Social_Rugby_Group.json",
    "Area_2_Merit_League.json",
    "Bombardier_Eagle_2017.json",
    "Bristol_and_District_3-4.json",
    "Gloucester_and_District_3-4.json",
    "Midlands_East_(South)_A.json",
    "Midlands_East_(South)_B.json",
]


_COMPETITION_NAMES: dict[str, str] = {
    "183": "NOWIRUL",
    "230": "Lancashire",
    "202": "Hampshire",
    "2330": "Hampshire",
    "1600": "Midlands_Reserve",
    "252": "Leicestershire",
    "1694": "Essex",
    "180": "Yorkshire",
    "100": "East_Midlands",
    "1770": "GRFU_District",
    "77": "Devon",
    "206": "Sussex",
    "104": "Eastern_Counties",
    "1596": "Middlesex",
    "1681": "Rural_Kent",
    "1636": "Nottinghamshire",
    "49": "CANDY",
    "209": "Herts_Middlesex",
    "1729": "Surrey",
}


def _competition_prefix(parent_url: str) -> str | None:
    """Extract a human-readable competition prefix from a parent URL's competition ID."""
    parsed = urllib.parse.urlparse(parent_url)
    params = urllib.parse.parse_qs(parsed.query)
    comp_ids = params.get("competition", [])
    if comp_ids and comp_ids[0] in _COMPETITION_NAMES:
        return _COMPETITION_NAMES[comp_ids[0]]
    return None


def _saved_divisions(directory: Path) -> dict[str, Path]:
    """Map RFU division ID to the league_data file already saved for it in *directory*."""
    saved: dict[str, Path] = {}
    for path in sorted(directory.glob("*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                url = json.load(f).get("league_url")
        except (json.JSONDecodeError, OSError, AttributeError):
            continue
        division = rfu_league_url_key(url)[1] if isinstance(url, str) else ""
        if division:
            saved.setdefault(division, path)
    return saved


def _scrape_league_list(
    leagues: list[LeagueInfo],
    output_dir: Path,
    season: str,
    *,
    use_competition_subdirs: bool = False,
    force: bool = False,
) -> tuple[list[LeagueInfo], list[LeagueInfo]]:
    """Scrape teams for each league and save to output_dir.

    Returns ``(skipped, fixture_only)``. *skipped* is every league not written
    to league_data, for any reason. *fixture_only* is the subset skipped only
    because of a duplicate/split-league ban (``_BANNED_DIVISION_IDS`` or
    ``_BANNED_FILENAMES``) — these still represent real, distinct matches (e.g.
    a geographic North/South half later replaced by a performance A/B half),
    so ``rugby.fixtures`` still scrapes fixtures for them even though they're
    excluded from league_data (see ``_fixture_only_leagues.json``).

    When use_competition_subdirs is True, files are saved into subdirectories
    named after the competition (e.g. merit/Hampshire/Counties_6_South.json).

    The RFU search sometimes lists one division under two names (e.g. 2026-2027
    ``Women's NC 1 Midlands (East)`` and ``Women's NC 1 Midlands 1 (East)``); only the
    first file per division ID in a directory is kept.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    skipped: list[LeagueInfo] = []
    fixture_only: list[LeagueInfo] = []
    divisions_by_dir: dict[Path, dict[str, Path]] = {}

    for league in leagues:
        league_name = league["name"]
        league_url = league["url"]
        parent_url = league["parent_url"]

        if _is_junior_league(league_name):
            print(f"Skipping {league_name} (junior league)")
            skipped.append(league)
            continue

        name_words = [w.strip("()") for w in league_name.lower().split()]
        if any(word in name_words for word in _BANNED_WORDS):
            print(f"Skipping {league_name} (playoff/phase league)")
            skipped.append(league)
            continue

        normalized_url = normalize_rfu_league_url(league_url, season)
        parsed_url = urllib.parse.urlparse(normalized_url)
        query_params = urllib.parse.parse_qs(parsed_url.query)

        division_ids = query_params.get("division", [])
        filename = clean_filename(league_name) + ".json"

        if division_ids and int(division_ids[0]) in _BANNED_DIVISION_IDS:
            print(f"Skipping {league_name} (banned division ID {division_ids[0]})")
            skipped.append(league)
            fixture_only.append({**league, "url": normalized_url})
            continue

        if filename in _BANNED_FILENAMES:
            print(f"Skipping {league_name} (known bad filename)")
            skipped.append(league)
            fixture_only.append({**league, "url": normalized_url})
            continue

        if use_competition_subdirs:
            comp_name = _competition_prefix(parent_url)
            if comp_name:
                league_output_dir = output_dir / comp_name
                league_output_dir.mkdir(parents=True, exist_ok=True)
                output_path = league_output_dir / filename
            else:
                output_path = output_dir / filename
        else:
            output_path = output_dir / filename

        division = division_ids[0] if division_ids else ""
        if division:
            if output_path.parent not in divisions_by_dir:
                divisions_by_dir[output_path.parent] = _saved_divisions(output_path.parent)
            dir_divisions = divisions_by_dir[output_path.parent]
            claimed = dir_divisions.setdefault(division, output_path)
            if claimed != output_path:
                print(
                    f"Skipping {league_name} (division {division} already saved as {claimed.name})"
                )
                skipped.append(league)
                continue

        if output_path.exists() and not force:
            existing_url: str | None = None
            try:
                with open(output_path, encoding="utf-8") as f:
                    existing_url = json.load(f).get("league_url")
            except (json.JSONDecodeError, OSError):
                existing_url = None
            url_changed = existing_url is not None and rfu_league_url_key(
                existing_url
            ) != rfu_league_url_key(normalized_url)
            if not url_changed:
                print(f"Skipping {league_name} (already exists)")
                continue
            old_div, new_div = (
                rfu_league_url_key(existing_url)[1],
                rfu_league_url_key(normalized_url)[1],
            )
            print(f"Re-scraping {league_name} (division {old_div} -> {new_div})")

        league_url = normalized_url

        try:
            teams = scrape_teams_from_league(league_url, league_name, season, referer=parent_url)

            if len(teams) == 0:
                print(f"  Skipping saving {league_name} (no teams found)")
                skipped.append(league)
                continue

            if season == CURRENT_SEASON and output_path.exists():
                try:
                    with open(output_path, encoding="utf-8") as f:
                        existing_teams = json.load(f).get("teams") or []
                except (json.JSONDecodeError, OSError):
                    existing_teams = []
                if existing_teams:
                    teams = merge_team_order(existing_teams, teams)

            league_data: League = {
                "league_name": league_name,
                "league_url": league_url,
                "teams": teams,
                "team_count": len(teams),
            }

            with open(output_path, "w", encoding="utf-8") as f:
                json.dump(league_data, f, indent=2, ensure_ascii=False)

            print(f"    Saved to: {output_path}")

        except AntiBotDetectedError:
            print(f"\nAnti-bot detection triggered while scraping {league_name}")
            print("Please wait before running the script again.")
            raise

    return skipped, fixture_only


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape RFU website for league and team data.")
    parser.add_argument(
        "--season",
        type=str,
        default=CURRENT_SEASON,
        help=f"Season to scrape (e.g., 2024-2025, 2025-2026). Default: {CURRENT_SEASON}",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-scrape leagues even if JSON files already exist",
    )
    args = parser.parse_args()
    season = args.season

    print(f"Scraping data for season: {season}")

    base_dir = DATA_DIR / "league_data" / season
    merit_dir = base_dir / "merit"

    # --- Pyramid leagues ---
    leagues = get_leagues(season)
    try:
        meta_leagues, _ = scrape_meta_leagues(get_meta_league_urls(season), season)
        leagues.extend(meta_leagues)
    except AntiBotDetectedError as e:
        print(f"\n✗ Anti-bot detection triggered while scraping meta leagues: {e}")
        return

    # --- Merit / district leagues ---
    merit_leagues: list[LeagueInfo] = []
    try:
        merit_meta, _ = scrape_meta_leagues(get_merit_meta_league_urls(season), season)
        merit_leagues.extend(merit_meta)
    except AntiBotDetectedError as e:
        print(f"\n✗ Anti-bot detection triggered while scraping merit meta leagues: {e}")
        return

    # --- Women's leagues ---
    womens_leagues = get_womens_leagues(season)
    try:
        womens_meta, _ = scrape_meta_leagues(get_womens_meta_league_urls(season), season)
        womens_leagues.extend(womens_meta)
    except AntiBotDetectedError as e:
        print(f"\n✗ Anti-bot detection triggered while scraping women's meta leagues: {e}")
        return

    skipped_leagues: list[LeagueInfo] = []
    fixture_only_leagues: list[LeagueInfo] = []
    try:
        skipped, fixture_only = _scrape_league_list(
            leagues + womens_leagues, base_dir, season, force=args.force
        )
        skipped_leagues += skipped
        fixture_only_leagues += fixture_only
        skipped, fixture_only = _scrape_league_list(
            merit_leagues, merit_dir, season, use_competition_subdirs=True, force=args.force
        )
        skipped_leagues += skipped
        fixture_only_leagues += fixture_only
    except AntiBotDetectedError:
        return

    print(f'\nComplete! League data saved to "{base_dir}" directory')
    for skipped in skipped_leagues:
        print(f"Skipped league {skipped['name']}: {skipped['url']}")

    fixture_only_path = base_dir / "_fixture_only_leagues.json"
    if fixture_only_leagues:
        fixture_only_path.write_text(
            json.dumps(fixture_only_leagues, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(
            f"Wrote {len(fixture_only_leagues)} fixture-only leagues "
            f"(excluded from league_data as duplicate/split leagues) to {fixture_only_path}"
        )


if __name__ == "__main__":
    main()

"""
Scrape upcoming and past fixtures from RFU league pages.

Reads league URLs from league_data/<season>/ and scrapes the fixtures view
of each league page. Outputs one JSON file per league to fixture_data/<season>/,
mirroring the league_data/ directory structure.

Run locally: python scrape_fixtures.py --season 2025-2026
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TypedDict

from bs4 import BeautifulSoup, Tag

from core import (
    AntiBotBackoffBudget,
    AntiBotDetectedError,
    Fixture,
    FixtureLeague,
    League,
    make_request,
    setup_logging,
)
from core.config import CURRENT_SEASON, EARLIEST_SEASON
from rugby import DATA_DIR
from rugby.scrape import (
    _competition_prefix,
    clean_filename,
    load_meta_league_urls_by_key,
    rfu_league_lookup_key,
    rfu_league_url_key,
)

logger = logging.getLogger(__name__)

_REQUEST_DELAY_SECONDS = 1.0
# Cloudflare lockouts have lasted 20+ minutes, so one league is allowed to wait
# that long: 9 attempts backing off 5s, 10s, 20s ... 600s is ~20 minutes.
_ANTIBOT_MAX_ATTEMPTS = 9
# Cumulative anti-bot wait across the whole run, after which leagues fail fast.
# Keep below the workflow's timeout-minutes so the commit step is still reached.
_ANTIBOT_BACKOFF_BUDGET_SECONDS = 3600.0

_RFU_BASE = "https://www.englandrugby.com"

# RFU fixture views that are not represented under league_data/ (e.g. playoff
# aggregations). Division IDs and ``season=`` query values change each RFU season — list full
# URLs per season, or use ``{season}`` in the query string and it will be substituted.
#
# Output basenames match league scrape (``rugby.scrape``): ``clean_filename(league_name) + ".json"``
# where *league_name* is the page heading (``.c061--title``). Tier labels for those filenames
# live in ``rugby.tiers._PLAYOFF_FIXTURE_FILENAME_OVERRIDES`` (extend there if RFU retitles).
_EXTRA_FIXTURE_URLS_BY_SEASON: dict[str, list[str]] = {
    "2025-2026": [
        "https://www.englandrugby.com/fixtures-and-results/search-results?"
        "competition=2319&division=75192&season=2025-2026",
        "https://www.englandrugby.com/fixtures-and-results/search-results?"
        "competition=2319&division=75205&season=2025-2026",
        "https://www.englandrugby.com/fixtures-and-results/search-results?"
        "competition=2319&division=75126&season=2025-2026",
        "https://www.englandrugby.com/fixtures-and-results/search-results?"
        "competition=2319&division=75083&season=2025-2026",
        "https://www.englandrugby.com/fixtures-and-results/search-results?"
        "competition=2319&division=74753&season=2025-2026",
    ],
}


def _parse_team_id(url: str) -> int | None:
    """Extract the numeric team ID from an RFU team URL query parameter."""
    parsed = urllib.parse.urlparse(url)
    params = urllib.parse.parse_qs(parsed.query)
    team_ids = params.get("team", [])
    if team_ids and team_ids[0].isdigit():
        return int(team_ids[0])
    return None


def _abs_url(url: str) -> str:
    """Turn a possibly-relative URL into an absolute one."""
    if url.startswith("/"):
        return f"{_RFU_BASE}{url}"
    return url


_LEGACY_MATCH_PATH = "/fixtures-and-results/match-centre-community"


def _legacy_match_centre_url(url: str) -> str:
    """Rebuild RFU match-centre URLs to a minimal stable form: ``matchId`` only.

    Scraped ``href``s include varying extra query keys and ordering. We always emit
    ``https://www.englandrugby.com/fixtures-and-results/match-centre-community?matchId=…``.
    Non-match-centre URLs are returned unchanged.
    """
    if not url:
        return url
    parsed = urllib.parse.urlparse(url)
    if "match-centre" not in (parsed.path or "").lower():
        return url
    q = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    match_ids = q.get("matchId")
    if not match_ids or not match_ids[0]:
        return url

    query = urllib.parse.urlencode({"matchId": match_ids[0]})
    return urllib.parse.urlunparse(
        ("https", "www.englandrugby.com", _LEGACY_MATCH_PATH, "", query, "")
    )


def _tag_attr_str(tag: Tag, name: str) -> str:
    """Return attribute *name* as a single string (BS may use a list for multi-value attrs)."""
    val = tag.get(name)
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        for item in val:
            if isinstance(item, str):
                return item
    return ""


def _parse_date(date_text: str) -> str:
    """Parse 'Saturday, 11 Apr 2026' into ISO 'YYYY-MM-DD'."""
    cleaned = re.sub(r"^[A-Za-z]+,\s*", "", date_text.strip())
    try:
        dt = datetime.strptime(cleaned, "%d %b %Y")
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        logger.warning("Could not parse date: %r", date_text)
        return ""


def _league_url_to_fixtures_url(league_url: str) -> str:
    """Rewrite a league #tables URL to its #fixtures view."""
    parsed = urllib.parse.urlparse(league_url)
    return urllib.parse.urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            parsed.query,
            "fixtures",
        )
    )


def _league_url_with_tables(url: str) -> str:
    """Normalize a search-results URL to match geocoded ``league_url`` style (``#tables``)."""
    parsed = urllib.parse.urlparse(url)
    return urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, "tables")
    )


def _resolve_extra_fixture_url(url_template: str, season: str) -> str:
    """Substitute ``{season}`` when present; otherwise return *url_template* unchanged."""
    if "{season}" in url_template:
        return url_template.format(season=season)
    return url_template


def _fallback_extra_league_display_name(url: str) -> str:
    """Human-readable league label when ``.c061--title`` is missing (not in tier overrides)."""
    parsed = urllib.parse.urlparse(url)
    params = urllib.parse.parse_qs(parsed.query)
    divs = params.get("division", [])
    if divs and str(divs[0]).isdigit():
        return f"RFU play-off division {divs[0]}"
    return "RFU extra fixtures"


def _fixtures_page_heading(soup: BeautifulSoup) -> str | None:
    """RFU fixtures/results page competition heading (Cohesion ``c061--title``)."""
    el = soup.select_one(".c061--title")
    if not isinstance(el, Tag):
        return None
    text = el.get_text(strip=True)
    return text if text else None


def scrape_fixtures_from_league(
    league_url: str,
    league_name: str,
    *,
    antibot_budget: AntiBotBackoffBudget | None = None,
) -> tuple[list[Fixture], str | None]:
    """Scrape all fixtures from one league's fixtures page.

    Returns fixtures and the page heading from ``.c061--title`` when present (else ``None``).
    """
    fixtures_url = _league_url_to_fixtures_url(league_url)
    logger.info("Scraping fixtures from: %s", fixtures_url)

    referer = f"{_RFU_BASE}/fixtures-and-results"
    response = make_request(
        fixtures_url,
        referer=referer,
        delay_seconds=_REQUEST_DELAY_SECONDS,
        max_retries=_ANTIBOT_MAX_ATTEMPTS,
        antibot_budget=antibot_budget,
    )
    soup = BeautifulSoup(response.content, "html.parser")

    page_heading = _fixtures_page_heading(soup)

    fixtures: list[Fixture] = []
    current_date = ""

    card_headers = soup.find_all(
        "div",
        class_=lambda x: isinstance(x, str) and "coh-style-card-left-date" in x,
    )

    for date_div in card_headers:
        date_text = date_div.get_text(strip=True)
        parsed_date = _parse_date(date_text)
        if not parsed_date:
            continue
        current_date = parsed_date

        card_header = date_div.find_parent(
            "div", class_=lambda x: isinstance(x, str) and "cardLayout" in x
        )
        if not card_header:
            continue

        body_class = f"cardContainer_{date_text.replace(' ', '')}"
        card_bodies = card_header.find_next_siblings(
            "div",
            class_=lambda x, bc=body_class: isinstance(x, str) and bc in x.replace(" ", ""),
        )
        if not card_bodies:
            card_bodies = card_header.find_next_siblings("div", class_="coh-style-card-body")

        for card_body in card_bodies:
            score_cards = card_body.find_all("div", class_="coh-style-card-scores")
            for card in score_cards:
                fixture = _parse_fixture_card(card, current_date)
                if fixture:
                    fixtures.append(fixture)

    logger.info("  Found %d fixtures in %s", len(fixtures), league_name)
    return fixtures, page_heading


_WALKOVER_PATTERNS: dict[str, str] = {
    "HWO": "HWO",
    "AWO": "AWO",
    "H/W": "HWO",
    "A/W": "AWO",
}


_PLACEHOLDER_TEAM_PREFIXES = ("TBC", "To be arranged")


def _is_placeholder_team_name(name: str) -> bool:
    """Return whether an RFU team label is a placeholder, not a real club."""
    text = (name or "").strip()
    return text.startswith(_PLACEHOLDER_TEAM_PREFIXES)


def _fixture_pair_key(fixture: Fixture) -> tuple[str, int, int]:
    """Date plus unordered team pair, used for both dedupe and on-disk sort order.

    Orientation-insensitive so RFU cards that repeat a match with home and away
    swapped collapse to one row. The two legs of a double round-robin stay
    distinct because they fall on different dates.
    """
    home_id = fixture["home_team_id"]
    away_id = fixture["away_team_id"]
    return fixture["date"], min(home_id, away_id), max(home_id, away_id)


def _fixture_row_quality(fixture: Fixture) -> int:
    """Prefer keeping rows with results/status when deduping rearranged RFU cards."""
    score = 0
    if fixture.get("status"):
        score += 4
    if fixture.get("home_score") is not None and fixture.get("away_score") is not None:
        score += 2
    if fixture.get("match_url"):
        score += 1
    return score


def normalize_fixtures(fixtures: list[Fixture]) -> list[Fixture]:
    """Drop self-fixtures and dedupe on ``(date, min(home, away), max(home, away))``."""
    best: dict[tuple[str, int, int], Fixture] = {}
    for fixture in fixtures:
        date = fixture.get("date")
        home_id = fixture.get("home_team_id")
        away_id = fixture.get("away_team_id")
        if not isinstance(date, str) or not date:
            continue
        if not isinstance(home_id, int) or not isinstance(away_id, int):
            continue
        if home_id == away_id:
            continue
        key = _fixture_pair_key(fixture)
        existing = best.get(key)
        if existing is None or _fixture_row_quality(fixture) > _fixture_row_quality(existing):
            best[key] = fixture
    return sorted(best.values(), key=_fixture_pair_key)


def _league_team_ids(league: League) -> set[int]:
    ids: set[int] = set()
    for team in league.get("teams", []):
        url = team.get("url") or ""
        tid = _parse_team_id(url if url.startswith("http") else f"{_RFU_BASE}{url}")
        if tid is not None:
            ids.add(tid)
    return ids


def _warn_fixture_team_mismatch(
    league_name: str,
    season: str,
    league_ids: set[int],
    fixtures: list[Fixture],
    used_meta_url: bool,
) -> None:
    fixture_ids = {f["home_team_id"] for f in fixtures} | {f["away_team_id"] for f in fixtures}
    extra = sorted(fixture_ids - league_ids)
    if not extra:
        return
    hint = (
        "Meta cache URL was used; league_data team list may be stale."
        if used_meta_url
        else "Try rescraping league_data/meta leagues (python -m rugby.scrape --season "
        f"{season}) to refresh the division id."
    )
    logger.warning(
        "%s: fixtures reference %d team id(s) absent from league_data, e.g. %s; %s",
        league_name,
        len(extra),
        extra[:5],
        hint,
    )


class IncompleteFixtureLeague(TypedDict):
    """League whose committed fixture file count differs from n*(n-1)."""

    season: str
    relative_path: str
    league_name: str
    team_count: int
    expected_count: int
    actual_count: int
    league_url: str


def expected_fixture_count(team_count: int) -> int:
    """Fixture count for a full double round-robin league."""
    if team_count < 2:
        return 0
    return team_count * (team_count - 1)


def _skip_incomplete_rescrape(relative: Path) -> bool:
    """Leagues excluded from ``--only-incomplete`` rescrapes.

    Gallagher Premiership (``Premiership.json`` at season root) often returns no
    fixture cards from RFU ``#fixtures`` pages for past seasons, while older
    committed data remains valid.
    """
    return relative.as_posix() == "Premiership.json"


# Seasons before this must not lose fixture rows on rescrape (RFU division IDs drift).
_FIXTURE_SHRINK_PROTECT_BEFORE = "2024-2025"


def _should_preserve_existing_fixtures(existing_count: int, new_count: int, season: str) -> bool:
    """Return whether to keep on-disk fixtures after a failed or regressive rescrape."""
    if existing_count > 0 and new_count == 0:
        return True
    if season < _FIXTURE_SHRINK_PROTECT_BEFORE and existing_count > new_count > 0:
        return True
    return False


def _existing_fixture_count(output_path: Path) -> int:
    if not output_path.is_file():
        return 0
    try:
        data = json.loads(output_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return 0
    return len(normalize_fixtures(data.get("fixtures", [])))


def _league_data_seasons(season: str | None = None) -> list[str]:
    league_root = DATA_DIR / "league_data"
    if season is not None:
        return [season]
    return sorted(
        d.name
        for d in league_root.iterdir()
        if d.is_dir() and re.match(r"\d{4}-\d{4}", d.name) and d.name >= EARLIEST_SEASON
    )


def find_incomplete_fixture_leagues(season: str | None = None) -> list[IncompleteFixtureLeague]:
    """Return leagues whose fixture JSON has fewer or more than n*(n-1) rows.

    Compares ``league_data/<season>/`` team counts to ``fixture_data/<season>/``
    files at the same relative path. Extra playoff URLs scraped outside
    ``league_data`` are not checked here.
    """
    incomplete: list[IncompleteFixtureLeague] = []
    for season_name in _league_data_seasons(season):
        league_dir = DATA_DIR / "league_data" / season_name
        fixture_dir = DATA_DIR / "fixture_data" / season_name
        if not league_dir.is_dir():
            continue
        for json_file in sorted(league_dir.rglob("*.json")):
            if json_file.name.startswith("_"):
                continue
            with open(json_file, encoding="utf-8") as f:
                data: League = json.load(f)
            league_name = data["league_name"]
            if _is_junior_league(league_name):
                continue
            team_count = data.get("team_count") or len(data.get("teams", []))
            expected = expected_fixture_count(team_count)
            relative = json_file.relative_to(league_dir)
            if _skip_incomplete_rescrape(relative):
                continue
            fixture_path = fixture_dir / relative
            actual = 0
            if fixture_path.is_file():
                try:
                    fixture_data = json.loads(fixture_path.read_text(encoding="utf-8"))
                    actual = len(normalize_fixtures(fixture_data.get("fixtures", [])))
                except (json.JSONDecodeError, OSError):
                    actual = 0
            if actual != expected:
                incomplete.append(
                    IncompleteFixtureLeague(
                        season=season_name,
                        relative_path=relative.as_posix(),
                        league_name=league_name,
                        team_count=team_count,
                        expected_count=expected,
                        actual_count=actual,
                        league_url=data.get("league_url", ""),
                    )
                )
    return incomplete


def _print_incomplete_fixture_leagues(rows: list[IncompleteFixtureLeague]) -> None:
    if not rows:
        print("All checked leagues have the expected n*(n-1) fixture count.")
        return
    for row in rows:
        print(
            f"{row['season']}\t{row['actual_count']}/{row['expected_count']}\t"
            f"{row['relative_path']}\t{row['league_name']}"
        )


_JUNIOR_LEAGUE_RE = re.compile(r"(?ix)(?<![a-z0-9])(?:u\d{1,2}|under[\s-]*\d{1,2})(?![a-z0-9])")


def _is_junior_league(name: str) -> bool:
    """Return whether a league name identifies an age-grade competition."""
    words = {word.strip("()[],-") for word in name.lower().split()}
    return bool(_JUNIOR_LEAGUE_RE.search(name)) or bool(words & {"junior", "youth"})


def _parse_score_links(
    score_div: Tag,
) -> tuple[int | None, int | None, str, str]:
    """Extract home/away scores, match URL, and status from a result card.

    Returns ``(home_score, away_score, match_url, status)`` where *status*
    is non-empty for walkover/special outcomes (e.g. ``"HWO"``, ``"AWO"``).
    """
    score_links = score_div.find_all(
        "a",
        class_=lambda c: (
            isinstance(c, str)
            and ("coh-style-numeric-right" in c or "coh-style-numeric-score" in c)
        ),
    )
    if len(score_links) < 2:
        return None, None, "", ""

    home_text = score_links[0].get_text(strip=True)
    away_text = score_links[1].get_text(strip=True)
    match_href = score_links[0].get("href", "")
    match_url = _abs_url(match_href) if match_href else ""

    combined = f"{home_text}/{away_text}".upper()
    for pattern, status in _WALKOVER_PATTERNS.items():
        if pattern in home_text.upper() or pattern in away_text.upper() or pattern in combined:
            return None, None, match_url, status

    try:
        home_score = int(home_text)
        away_score = int(away_text)
    except ValueError:
        raw = f"{home_text} - {away_text}"
        logger.debug("Non-numeric score text: %r", raw)
        return None, None, match_url, raw

    return home_score, away_score, match_url, ""


def _parse_versace_status(score_div: Tag) -> str:
    """Return normalised walkover status from the centre versace span, or ``\"\"``.

    RFU result cards show ``HWO``/``AWO`` in ``coh-style-comp-versace`` instead of
    numeric score links. Upcoming fixtures may use the same span for ``VS``.
    """
    el = score_div.find(["div", "span"], attrs={"class": "coh-style-comp-versace"})
    if not isinstance(el, Tag):
        return ""
    text = el.get_text(strip=True).upper()
    for pattern, status in _WALKOVER_PATTERNS.items():
        if text == pattern.upper():
            return status
    return ""


def _parse_fixture_card(card: Tag, date: str) -> Fixture | None:
    """Parse a single fixture or result card div into a Fixture dict."""
    home_div = card.find("div", class_="coh-style-hometeam")
    away_div = card.find("div", class_="coh-style-away-team")
    score_div = card.find("div", class_="fnr-scores")

    if (
        not isinstance(home_div, Tag)
        or not isinstance(away_div, Tag)
        or not isinstance(score_div, Tag)
    ):
        return None

    time_el = score_div.find("a", attrs={"class": "coh-style-comp-time"})
    time_link = time_el if isinstance(time_el, Tag) else None
    home_score, away_score, score_match_url, status = _parse_score_links(score_div)
    versace_status = _parse_versace_status(score_div)
    if versace_status:
        status = versace_status
    vs_el = (
        score_div.find(["div", "span"], attrs={"class": "coh-style-comp-versace"})
        if not time_link and not versace_status
        else None
    )
    vs_div = vs_el if isinstance(vs_el, Tag) else None

    is_fixture = time_link is not None or vs_div is not None
    is_result = home_score is not None and away_score is not None
    has_status = bool(status)
    if not is_fixture and not is_result and not has_status:
        return None

    kick_off = time_link.get_text(strip=True) if time_link else ""
    match_href = _tag_attr_str(time_link, "href") if time_link else ""
    if not match_href:
        match_href = ""
        card_body = card.parent
        if isinstance(card_body, Tag):
            info_el = card_body.find("a", attrs={"class": "c065-match-link"})
            if isinstance(info_el, Tag):
                match_href = _tag_attr_str(info_el, "href")
    raw_match_url = _abs_url(match_href) if match_href else score_match_url
    match_url = _legacy_match_centre_url(raw_match_url)

    home_el = home_div.find("a", attrs={"href": True})
    away_el = away_div.find("a", attrs={"href": True})
    if not isinstance(home_el, Tag) or not isinstance(away_el, Tag):
        return None

    home_name = home_el.get_text(strip=True)
    away_name = away_el.get_text(strip=True)
    if _is_placeholder_team_name(home_name) or _is_placeholder_team_name(away_name):
        return None

    home_href = _tag_attr_str(home_el, "href")
    if home_href.startswith("/"):
        home_href = f"{_RFU_BASE}{home_href}"
    home_id = _parse_team_id(home_href)

    away_href = _tag_attr_str(away_el, "href")
    if away_href.startswith("/"):
        away_href = f"{_RFU_BASE}{away_href}"
    away_id = _parse_team_id(away_href)

    if home_id is None or away_id is None:
        logger.warning("Could not parse team IDs for %s vs %s", home_name, away_name)
        return None
    if home_id == away_id:
        return None

    fixture: Fixture = {
        "date": date,
        "time": kick_off,
        "home_team_id": home_id,
        "away_team_id": away_id,
        "match_url": match_url,
    }
    if is_result:
        fixture["home_score"] = home_score
        fixture["away_score"] = away_score
    if has_status:
        fixture["status"] = status
    return fixture


def _discover_fixture_only_leagues(league_dir: Path) -> list[tuple[str, str, Path]]:
    """Read ``_fixture_only_leagues.json`` for leagues excluded from league_data.

    These are duplicate/split-league candidates (e.g. a geographic North/South
    half later replaced by a performance A/B half) that ``rugby.scrape``
    deliberately excludes from league_data to avoid double-counting teams —
    but each still represents real, distinct matches, so fixtures are pulled
    for them separately here. See ``_BANNED_DIVISION_IDS`` / ``_BANNED_FILENAMES``
    in ``rugby.scrape``.
    """
    sidecar_path = league_dir / "_fixture_only_leagues.json"
    if not sidecar_path.exists():
        return []

    with open(sidecar_path, encoding="utf-8") as f:
        entries = json.load(f)

    leagues: list[tuple[str, str, Path]] = []
    for entry in entries:
        league_name = entry["name"]
        if _is_junior_league(league_name):
            continue
        league_url = entry.get("url", "")
        if not league_url or "englandrugby.com" not in league_url.lower():
            continue
        filename = clean_filename(league_name) + ".json"
        parent_url = entry.get("parent_url", "")
        comp_name = _competition_prefix(parent_url) if parent_url else None
        if comp_name:
            relative = Path("merit") / comp_name / filename
        else:
            relative = Path(filename)
        leagues.append((league_name, league_url, relative))

    return leagues


def _discover_leagues(season: str) -> list[tuple[str, str, Path, bool]]:
    """Read league_data/<season>/ to get (league_name, league_url, relative_output_path) tuples.

    Only league_name/league_url are needed here, so this reads the thin
    league_data records directly rather than going through
    rugby.clubs.load_geocoded_league (no address/geocode join required).

    Also includes leagues from ``_fixture_only_leagues.json`` — duplicate/split
    leagues intentionally excluded from league_data itself (see
    ``_discover_fixture_only_leagues``).
    """
    league_dir = DATA_DIR / "league_data" / season
    if not league_dir.exists():
        logger.error("League data directory not found: %s", league_dir)
        return []

    leagues: list[tuple[str, str, Path]] = []
    meta_urls = load_meta_league_urls_by_key(season)
    for json_file in sorted(league_dir.rglob("*.json")):
        if json_file.name.startswith("_"):
            continue
        with open(json_file, encoding="utf-8") as f:
            data: League = json.load(f)

        league_name = data["league_name"]
        if _is_junior_league(league_name):
            continue
        league_url = data.get("league_url", "")
        if not league_url:
            continue
        if "englandrugby.com" not in league_url.lower():
            logger.warning(
                "Skipping %s — league_url must be RFU (englandrugby.com): %s",
                league_name,
                league_url,
            )
            continue

        meta_url = meta_urls.get(rfu_league_lookup_key(league_url, league_name))
        used_meta_override = False
        if meta_url and rfu_league_url_key(meta_url) != rfu_league_url_key(league_url):
            logger.info(
                "Meta cache URL for %s differs from league_data (division %s -> %s); "
                "using meta cache",
                league_name,
                rfu_league_url_key(league_url)[1],
                rfu_league_url_key(meta_url)[1],
            )
            league_url = meta_url
            used_meta_override = True
        elif meta_url is None:
            logger.debug("No meta cache URL for %s; using league_data division", league_name)

        relative = json_file.relative_to(league_dir)
        leagues.append((league_name, league_url, relative, used_meta_override))

    existing_urls = {league_url for _, league_url, _, _ in leagues}
    leagues.extend(
        (name, url, path, False)
        for name, url, path in _discover_fixture_only_leagues(league_dir)
        if url not in existing_urls
    )

    return leagues


def _discover_leagues_from_fixture_data(season: str) -> list[tuple[str, str, Path, bool]]:
    """Read fixture_data/<season>/ to get (league_name, league_url, relative_output_path) tuples.

    Each fixture file records the ``league_url`` it was scraped from, including any
    meta-cache division override that applied at the time, so a refresh can reuse
    the division that last produced data without reading RFU listing pages or
    ``_meta_leagues_cache.json`` (gitignored, so absent in CI).

    Leagues with no league_data counterpart come along for free: both
    ``_fixture_only_leagues.json`` entries and ``_EXTRA_FIXTURE_URLS_BY_SEASON``
    playoff pages already have committed fixture files.

    Only refreshes leagues that already have a file — a league added since the last
    scrape needs a league_data-driven run to create one.
    """
    fixture_dir = DATA_DIR / "fixture_data" / season
    if not fixture_dir.exists():
        logger.error("Fixture data directory not found: %s", fixture_dir)
        return []

    leagues: list[tuple[str, str, Path, bool]] = []
    for json_file in sorted(fixture_dir.rglob("*.json")):
        if json_file.name.startswith("_"):
            continue
        with open(json_file, encoding="utf-8") as f:
            data: FixtureLeague = json.load(f)

        league_name = data.get("league_name", "")
        if not league_name:
            logger.warning("Skipping %s — no league_name recorded", json_file)
            continue
        if _is_junior_league(league_name):
            continue

        league_url = data.get("league_url", "")
        if not league_url:
            logger.warning("Skipping %s — no league_url recorded to refresh from", league_name)
            continue
        if "englandrugby.com" not in league_url.lower():
            logger.warning(
                "Skipping %s — league_url must be RFU (englandrugby.com): %s",
                league_name,
                league_url,
            )
            continue

        leagues.append((league_name, league_url, json_file.relative_to(fixture_dir), False))

    return leagues


@dataclass
class _ScrapeProgress:
    """Running counters for one scrape run, logged once per league."""

    total: int
    saved: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    def report(self, index: int, league_name: str, result: str) -> None:
        logger.info(
            "Progress %d/%d | saved=%d skipped=%d errors=%d | %s: %s",
            index,
            self.total,
            self.saved,
            self.skipped,
            len(self.errors),
            league_name,
            result,
        )


def _write_timestamp(output_dir: Path) -> None:
    """Write an ISO timestamp to ``last_updated.txt`` inside *output_dir*."""
    ts_path = output_dir / "last_updated.txt"
    ts_path.parent.mkdir(parents=True, exist_ok=True)
    ts_path.write_text(datetime.now().isoformat(), encoding="utf-8")
    logger.info("Wrote timestamp to %s", ts_path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape RFU fixtures for a season.")
    parser.add_argument(
        "--season",
        type=str,
        default=None,
        help=(
            f"Season to scrape or filter (e.g. 2025-2026). Defaults to {CURRENT_SEASON} "
            "when scraping; omit to scan every season with --list-incomplete."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Re-scrape leagues even if fixture files already exist. "
            "URLs come from league_data (with meta-cache overrides when the division "
            "changed); use ``rugby.scrape --force`` to refresh league_data itself."
        ),
    )
    parser.add_argument(
        "--from-fixture-data",
        action="store_true",
        help=(
            "Discover leagues from existing fixture_data/<season>/ files rather than "
            "league_data, reusing each file's recorded league_url. Refreshes results "
            "without needing the gitignored meta-league cache, so it suits unattended "
            "runs; implies --force. Will not pick up newly added leagues."
        ),
    )
    parser.add_argument(
        "--only-incomplete",
        action="store_true",
        help=(
            "Only scrape leagues whose fixture count is not n*(n-1) for the team list "
            "in league_data. Implies re-scraping incomplete leagues even when a file "
            "already exists."
        ),
    )
    parser.add_argument(
        "--list-incomplete",
        action="store_true",
        help=(
            "Print leagues with fixture counts that differ from n*(n-1) and exit. "
            "Omit --season to scan every season from EARLIEST_SEASON onward."
        ),
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="Seconds to wait before each HTTP request (default: 1.0).",
    )
    args = parser.parse_args()

    setup_logging()

    global _REQUEST_DELAY_SECONDS
    _REQUEST_DELAY_SECONDS = max(0.0, args.delay)

    if args.list_incomplete:
        rows = find_incomplete_fixture_leagues(args.season)
        _print_incomplete_fixture_leagues(rows)
        return

    season = args.season or CURRENT_SEASON
    logger.info("Scraping fixtures for season: %s", season)

    if args.from_fixture_data:
        leagues = _discover_leagues_from_fixture_data(season)
        logger.info("Found %d leagues in fixture_data/%s/", len(leagues), season)
    else:
        leagues = _discover_leagues(season)
        logger.info("Found %d leagues in league_data/%s/", len(leagues), season)

    # Every league found in fixture_data already has a file whose URL matches by
    # construction, so the skip-existing check below would skip all of them.
    rescrape_existing = args.force or args.only_incomplete or args.from_fixture_data

    incomplete_paths: set[str] = set()
    if args.only_incomplete:
        incomplete_paths = {row["relative_path"] for row in find_incomplete_fixture_leagues(season)}
        logger.info("Found %d incomplete leagues to scrape", len(incomplete_paths))
        if not incomplete_paths:
            logger.info("Nothing to do.")
            return

    output_dir = DATA_DIR / "fixture_data" / season
    error_log_path = output_dir / "scrape_errors.log"
    output_dir.mkdir(parents=True, exist_ok=True)

    progress = _ScrapeProgress(total=len(leagues))
    errors = progress.errors
    antibot_budget = AntiBotBackoffBudget(max_seconds=_ANTIBOT_BACKOFF_BUDGET_SECONDS)
    logger.info("Scraping %d leagues for season %s", progress.total, season)

    for index, (league_name, league_url, relative_path, used_meta_override) in enumerate(
        leagues, start=1
    ):
        output_path = output_dir / relative_path
        rel_posix = relative_path.as_posix()
        if args.only_incomplete and rel_posix not in incomplete_paths:
            progress.skipped += 1
            progress.report(index, league_name, "skipped (complete)")
            continue

        skip_existing = False
        if output_path.exists() and not rescrape_existing:
            try:
                existing = json.loads(output_path.read_text(encoding="utf-8"))
                existing_url = existing.get("league_url", "")
                skip_existing = rfu_league_url_key(existing_url) == rfu_league_url_key(league_url)
            except (json.JSONDecodeError, OSError):
                skip_existing = False
        if skip_existing:
            logger.info("Skipping %s (already exists)", league_name)
            progress.skipped += 1
            progress.report(index, league_name, "skipped (exists)")
            continue

        try:
            fixtures, _page_heading = scrape_fixtures_from_league(
                league_url, league_name, antibot_budget=antibot_budget
            )
        except AntiBotDetectedError as exc:
            logger.error(
                "Anti-bot detection persisted while scraping %s after retries: %s",
                league_name,
                exc,
            )
            errors.append(f"ANTIBOT | {league_name} | {league_url}")
            progress.report(index, league_name, "error (anti-bot)")
            continue
        except Exception:
            logger.exception("Failed to scrape fixtures for %s", league_name)
            errors.append(f"SCRAPE_ERROR | {league_name} | {league_url}")
            progress.report(index, league_name, "error")
            continue

        status_fixtures = [f for f in fixtures if f.get("status")]
        for sf in status_fixtures:
            logger.info(
                "  Status match: %s (%s vs %s on %s)",
                sf.get("status"),
                sf["home_team_id"],
                sf["away_team_id"],
                sf["date"],
            )

        fixtures = normalize_fixtures(fixtures)
        existing_count = _existing_fixture_count(output_path)
        if _should_preserve_existing_fixtures(existing_count, len(fixtures), season):
            logger.warning(
                "Skipping write for %s: scrape returned %d fixtures but %d exist on disk",
                league_name,
                len(fixtures),
                existing_count,
            )
            errors.append(
                f"REGRESSIVE_RESCRAPE | {league_name} | preserved {existing_count} fixtures | "
                f"scraped {len(fixtures)} | {league_url}"
            )
            progress.skipped += 1
            progress.report(index, league_name, "skipped (regressive scrape)")
            continue

        league_data_path = DATA_DIR / "league_data" / season / relative_path
        if league_data_path.is_file():
            with open(league_data_path, encoding="utf-8") as f:
                league_data: League = json.load(f)
            _warn_fixture_team_mismatch(
                league_name,
                season,
                _league_team_ids(league_data),
                fixtures,
                used_meta_override,
            )

        fixture_league: FixtureLeague = {
            "league_name": league_name,
            "league_url": league_url,
            "fixtures": fixtures,
        }

        new_content = json.dumps(fixture_league, indent=2, ensure_ascii=False) + "\n"
        if output_path.exists() and output_path.read_text(encoding="utf-8") == new_content:
            logger.info("  Unchanged: %s", league_name)
            progress.skipped += 1
            progress.report(index, league_name, "unchanged")
            continue

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(new_content, encoding="utf-8")

        progress.saved += 1
        logger.info("  Saved %d fixtures to %s", len(fixtures), output_path)
        progress.report(index, league_name, f"saved {len(fixtures)} fixtures")

    extra_urls = _EXTRA_FIXTURE_URLS_BY_SEASON.get(season, [])
    if not extra_urls:
        logger.info("No extra fixture URLs configured for season %s", season)

    # Extra playoff pages have committed fixture files, so --from-fixture-data
    # discovers them as normal leagues; without this they'd be scraped twice.
    discovered_keys = {rfu_league_url_key(url) for _, url, _, _ in leagues}

    for url_template in extra_urls:
        url = _resolve_extra_fixture_url(url_template, season)
        if rfu_league_url_key(url) in discovered_keys:
            logger.info("Skipping extra URL already covered by league discovery: %s", url)
            progress.skipped += 1
            continue

        try:
            fixtures, page_heading = scrape_fixtures_from_league(
                url, url, antibot_budget=antibot_budget
            )
        except AntiBotDetectedError as exc:
            logger.error(
                "Anti-bot detection persisted on extra URL %s after retries: %s",
                url,
                exc,
            )
            errors.append(f"ANTIBOT | {url}")
            continue
        except Exception:
            logger.exception("Failed to scrape extra fixture URL %s", url)
            errors.append(f"SCRAPE_ERROR | {url}")
            continue

        fixtures = normalize_fixtures(fixtures)

        heading_clean = (page_heading or "").strip()
        display_name = heading_clean if heading_clean else _fallback_extra_league_display_name(url)
        relative_json = clean_filename(display_name) + ".json"
        output_path = output_dir / relative_json

        resolved_league_name = heading_clean if heading_clean else display_name
        if heading_clean:
            logger.info("  Page heading for extra scrape: %s", heading_clean)
        else:
            logger.warning(
                "No .c061--title on %s; using fallback league label %r",
                url,
                display_name,
            )

        extra_league: FixtureLeague = {
            "league_name": resolved_league_name,
            "league_url": _league_url_with_tables(url),
            "fixtures": fixtures,
        }

        new_content = json.dumps(extra_league, indent=2, ensure_ascii=False) + "\n"
        if output_path.exists() and output_path.read_text(encoding="utf-8") == new_content:
            logger.info("  Unchanged: %s", resolved_league_name)
            progress.skipped += 1
            continue

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(new_content, encoding="utf-8")
        progress.saved += 1
        logger.info("  Saved %d fixtures to %s", len(fixtures), output_path)

    if errors:
        error_log_path.write_text(
            "\n".join([f"# Scrape run {datetime.now().isoformat()}", *errors, ""]),
            encoding="utf-8",
        )
        logger.warning("Wrote %d errors to %s", len(errors), error_log_path)

    if progress.saved > 0:
        _write_timestamp(output_dir)

    logger.info(
        "Complete! Scraped %d leagues, skipped %d, %d error(s). Output in %s",
        progress.saved,
        progress.skipped,
        len(errors),
        output_dir,
    )


if __name__ == "__main__":
    main()

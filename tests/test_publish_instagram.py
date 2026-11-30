"""Tests for rugby.social.publish_instagram (HTTP fully mocked)."""

import json
from pathlib import Path

import pytest

from rugby.seo import BASE_URL
from rugby.social import publish_instagram as pi

WEEK = "2026-09-26"
GROUPS = ("mens", "womens", "merit")


def _assets(group: str) -> list[str]:
    return [f"{BASE_URL}/social/weekly/{WEEK}/instagram/{group}/0{i}.jpg" for i in range(3)]


def _caption(group: str) -> str:
    return f"{group} round-up — weekend of {WEEK}\n… rugbyunionmap.uk/stats/?week={WEEK}"


ALBUMS = [{"key": g, "caption": _caption(g), "assets": _assets(g)} for g in GROUPS]
ASSETS = [url for album in ALBUMS for url in album["assets"]]


class FakeResponse:
    def __init__(self, status: int = 200, body: dict | None = None, headers: dict | None = None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class FakeSiteSession:
    """The public site: post.json plus HEAD for each JPEG."""

    def __init__(self, post: dict | None = None, head_status: int = 200):
        self.post = post or {"week": WEEK, "albums": ALBUMS}
        self.head_status = head_status
        self.heads: list[str] = []

    def get(self, url, **_kwargs):
        assert url == f"{BASE_URL}/social/weekly/{WEEK}/post.json"
        return FakeResponse(body=self.post)

    def head(self, url, **_kwargs):
        self.heads.append(url)
        return FakeResponse(self.head_status, headers={"Content-Type": "image/jpeg"})


class FakeGraphSession:
    def __init__(self, captions: list[str] | None = None, me_user_id: str = "17841"):
        self.headers: dict[str, str] = {}
        self.captions = captions or []
        self.me_user_id = me_user_id
        self.calls: list[tuple[str, str, dict]] = []
        self._next_id = 0

    def request(self, method, url, **kwargs):
        path = url.split(f"/{pi.GRAPH_VERSION}/", 1)[1]
        self.calls.append((method, path, kwargs))
        if path == "me":
            return FakeResponse(
                body={"id": "app-scoped", "user_id": self.me_user_id, "username": "site"}
            )
        if method == "GET" and path.endswith("/media"):
            return FakeResponse(body={"data": [{"caption": c} for c in self.captions]})
        if method == "POST":
            self._next_id += 1
            return FakeResponse(body={"id": f"c{self._next_id}"})
        if kwargs.get("params", {}).get("fields") == "status_code":
            return FakeResponse(body={"status_code": "FINISHED"})
        return FakeResponse(body={"permalink": "https://www.instagram.com/p/abc/"})


@pytest.fixture
def complete_week(monkeypatch):
    monkeypatch.setattr(pi, "week_reported_counts", lambda *_a, **_k: (98, 100))


def _client(graph: FakeGraphSession, user_id: str = "17841") -> pi.InstagramClient:
    return pi.InstagramClient(user_id, "secret-token", graph, sleep=lambda _s: None)


def test_publishes_albums_right_to_left(complete_week):
    graph = FakeGraphSession()
    links = pi.publish_week(WEEK, _client(graph), FakeSiteSession(), dry_run=False)

    assert links == ["https://www.instagram.com/p/abc/"] * 3
    posts = [(path, kw.get("data")) for method, path, kw in graph.calls if method == "POST"]
    # Per album: 3 slide containers, the carousel, then publish. Merit first so the
    # men's album (posted last) sits top-left of the grid.
    assert len(posts) == 15
    for i, group in enumerate(reversed(GROUPS)):
        album_posts = posts[i * 5 : (i + 1) * 5]
        assert [d["image_url"] for _p, d in album_posts[:3]] == _assets(group)
        assert all(d["is_carousel_item"] == "true" for _p, d in album_posts[:3])
        ids = [f"c{i * 5 + n}" for n in range(1, 5)]
        assert album_posts[3][1] == {
            "media_type": "CAROUSEL",
            "children": ",".join(ids[:3]),
            "caption": _caption(group),
        }
        assert album_posts[4] == ("17841/media_publish", {"creation_id": ids[3]})
    assert graph.headers["Authorization"] == "Bearer secret-token"
    assert not any("secret-token" in path for _m, path, _kw in graph.calls)


class NotReadyGraphSession(FakeGraphSession):
    """media_publish fails with ``subcode`` for the first ``failures`` calls."""

    def __init__(self, failures: int, subcode: int = pi.MEDIA_NOT_READY_SUBCODE):
        super().__init__()
        self.failures = failures
        self.subcode = subcode

    def request(self, method, url, **kwargs):
        if url.endswith("/media_publish") and self.failures > 0:
            self.failures -= 1
            self.calls.append((method, url, kwargs))
            return FakeResponse(
                400,
                body={
                    "error": {
                        "message": "Media ID is not available",
                        "code": 9007,
                        "error_subcode": self.subcode,
                    }
                },
            )
        return super().request(method, url, **kwargs)


def test_publish_retries_media_not_ready(complete_week):
    graph = NotReadyGraphSession(failures=2)
    links = pi.publish_week(WEEK, _client(graph), FakeSiteSession(), dry_run=False)
    assert len(links) == 3
    assert sum(1 for _m, path, _kw in graph.calls if path.endswith("media_publish")) == 5


def test_publish_gives_up_after_max_attempts(complete_week):
    graph = NotReadyGraphSession(failures=pi.PUBLISH_ATTEMPTS)
    with pytest.raises(pi.PublishError, match="Media ID is not available"):
        pi.publish_week(WEEK, _client(graph), FakeSiteSession(), dry_run=False)


def test_publish_does_not_retry_other_errors(complete_week):
    graph = NotReadyGraphSession(failures=1, subcode=123)
    with pytest.raises(pi.PublishError, match="subcode 123"):
        pi.publish_week(WEEK, _client(graph), FakeSiteSession(), dry_run=False)
    assert sum(1 for _m, path, _kw in graph.calls if path.endswith("media_publish")) == 1


def test_dry_run_publishes_nothing(complete_week):
    graph = FakeGraphSession()
    assert pi.publish_week(WEEK, _client(graph), FakeSiteSession(), dry_run=True) == []
    assert not [c for c in graph.calls if c[0] == "POST"]


def test_skips_when_already_posted(complete_week):
    graph = FakeGraphSession(captions=["older post", *(_caption(g) for g in GROUPS)])
    assert pi.publish_week(WEEK, _client(graph), FakeSiteSession(), dry_run=False) == []
    assert not [c for c in graph.calls if c[0] == "POST"]


def test_rerun_finishes_a_partly_posted_week(complete_week):
    graph = FakeGraphSession(captions=[_caption("merit")])
    links = pi.publish_week(WEEK, _client(graph), FakeSiteSession(), dry_run=False)
    assert len(links) == 2
    carousels = [kw["data"] for m, _p, kw in graph.calls if m == "POST" and "caption" in kw["data"]]
    assert [c["caption"] for c in carousels] == [_caption("womens"), _caption("mens")]


def test_same_heading_from_another_week_is_not_a_duplicate(complete_week):
    graph = FakeGraphSession(captions=[_caption("mens").replace(WEEK, "2026-09-19")])
    assert len(pi.publish_week(WEEK, _client(graph), FakeSiteSession(), dry_run=False)) == 3


def test_skips_incomplete_week_unless_forced(monkeypatch):
    monkeypatch.setattr(pi, "week_reported_counts", lambda *_a, **_k: (90, 100))
    graph = FakeGraphSession()
    site = FakeSiteSession()
    assert pi.publish_week(WEEK, _client(graph), site, dry_run=False) == []
    assert graph.calls == [] and site.heads == []

    assert pi.publish_week(WEEK, _client(graph), site, dry_run=False, force=True)


def test_incomplete_week_emits_warning_annotation(monkeypatch, capsys):
    monkeypatch.setattr(pi, "week_reported_counts", lambda *_a, **_k: (90, 100))
    assert pi.check_completeness(WEEK) is False
    assert "::warning title=Instagram post skipped::" in capsys.readouterr().out

    assert pi.check_completeness(WEEK, force=True) is True
    assert "::warning" not in capsys.readouterr().out


@pytest.mark.parametrize(("counts", "ready"), [((90, 100), "false"), ((98, 100), "true")])
def test_check_only_sets_step_outputs(tmp_path: Path, monkeypatch, counts, ready):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("IG_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(pi, "week_reported_counts", lambda *_a, **_k: counts)
    monkeypatch.setattr("sys.argv", ["publish_instagram", "--week", WEEK, "--check-only"])
    pi.main()
    assert output.read_text(encoding="utf-8").splitlines() == [f"week={WEEK}", f"ready={ready}"]


def test_accepts_app_scoped_id(complete_week):
    graph = FakeGraphSession()
    assert (
        pi.publish_week(WEEK, _client(graph, "app-scoped"), FakeSiteSession(), dry_run=True) == []
    )


def test_rejects_token_for_another_account(complete_week):
    graph = FakeGraphSession(me_user_id="999")
    with pytest.raises(pi.PublishError, match="not IG_USER_ID"):
        pi.publish_week(WEEK, _client(graph), FakeSiteSession(), dry_run=True)


def test_missing_assets_fail_after_retries(complete_week):
    site = FakeSiteSession(head_status=404)
    with pytest.raises(pi.PublishError, match="not publicly fetchable"):
        pi.check_assets(ASSETS, site, retries=2, delay=0, sleep=lambda _s: None)
    assert len(site.heads) == 2 * len(ASSETS)


def test_rejects_assets_off_site(complete_week):
    album = {
        "key": "mens",
        "caption": _caption("mens"),
        "assets": ["https://evil.example/x.jpg"] * 2,
    }
    site = FakeSiteSession(post={"week": WEEK, "albums": [album]})
    with pytest.raises(pi.PublishError, match="/social/"):
        pi.fetch_post(WEEK, site)


def test_rejects_single_slide_album(complete_week):
    album = {"key": "mens", "caption": _caption("mens"), "assets": _assets("mens")[:1]}
    with pytest.raises(pi.PublishError, match="expected 2-10"):
        pi.fetch_post(WEEK, FakeSiteSession(post={"week": WEEK, "albums": [album]}))


def test_missing_album_warns(complete_week, capsys):
    site = FakeSiteSession(post={"week": WEEK, "albums": ALBUMS[:2]})
    pi.publish_week(WEEK, _client(FakeGraphSession()), site, dry_run=True)
    assert "::warning title=Profile grid row incomplete::" in capsys.readouterr().out


def test_summary_written(tmp_path: Path, monkeypatch, complete_week):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    pi.publish_week(WEEK, _client(FakeGraphSession()), FakeSiteSession(), dry_run=True)
    text = summary.read_text(encoding="utf-8")
    assert "98/100" in text and "Dry run" in text and "secret-token" not in text

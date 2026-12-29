"""Route smoke tests for the insight word galaxy page."""

import pytest

from lute.db import db
from lute.term.model import Repository as TermRepository


@pytest.fixture(name="page")
def fixture_page(app, app_context, english):
    "A language with one word, so the page has something to select."
    repo = TermRepository(db.session)
    term = repo.find_or_new(english.id, "apple")
    term.status = 2
    repo.add(term)
    repo.commit()
    return app.test_client()


def test_page_renders_the_galaxy_not_the_old_charts(page):
    resp = page.get("/insight/")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    for marker in (
        'id="insightGalaxy"',
        'id="igCanvas"',
        'id="insightGalaxy_language"',
        'id="igHud"',
        "insight-galaxy.js",
    ):
        assert marker in html, f"missing from page: {marker}"
    for gone in (
        "insight3d.js",
        "insight3d-scenes.js",
        "three.module.min.js",
        'type="importmap"',
        'data-insight-chart="retention"',
        'data-insight-chart="galaxy"',
        'data-insight-chart="terrain"',
        'data-insight-chart="levels"',
        "insight3d_canvas",
    ):
        assert gone not in html, f"old chart marker still present: {gone}"


def test_page_has_an_empty_state_container(page):
    html = page.get("/insight/").data.decode("utf-8")
    assert 'id="igEmpty"' in html
    assert 'id="igTip"' in html


def test_galaxy_endpoint_returns_json(page):
    resp = page.get("/insight/data/galaxy")
    assert resp.status_code == 200
    assert resp.is_json
    body = resp.get_json()
    assert isinstance(body, dict)
    assert "supported" in body
    assert "lit" in body and "total" in body


def test_galaxy_endpoint_with_real_picwords_dataset(page):
    body = page.get("/insight/data/galaxy").get_json()
    assert body["supported"] is True, body.get("reason")
    assert body["arm_mode"] in ("topic", "level")
    assert body["total"] > 0
    assert len(body["words"]["ids"]) == body["total"]
    assert body["lit"] >= 1  # the fixture's apple is status 2
    assert body["lit"] == body["learning"] + body["mastered"]


def test_unknown_language_id_does_not_crash(page):
    resp = page.get("/insight/data/galaxy?language_id=99999")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["empty"] is True
    assert body["supported"] is False


@pytest.mark.parametrize("endpoint", ["retention", "terrain", "levels"])
def test_old_chart_endpoints_are_gone(page, endpoint):
    resp = page.get(f"/insight/data/{endpoint}")
    assert resp.status_code == 404


def test_default_language_is_the_one_with_the_most_words(app, monkeypatch):
    """
    The page must not open on a stray list. get_term_languages() sorts by
    name, so picking the first would favour whichever language happens to
    be alphabetically early regardless of how much is in it.
    """
    from lute.insight import routes

    monkeypatch.setattr(
        routes,
        "_languages",
        lambda: [
            {"id": 1, "name": "Arabic", "count": 132},
            {"id": 13, "name": "Japanese", "count": 21480},
        ],
    )
    with app.test_request_context("/insight/"):
        assert routes._language_id() == 13


def test_requested_language_wins_over_the_default(app, monkeypatch):
    from lute.insight import routes

    monkeypatch.setattr(
        routes,
        "_languages",
        lambda: [
            {"id": 1, "name": "Arabic", "count": 132},
            {"id": 13, "name": "Japanese", "count": 21480},
        ],
    )
    with app.test_request_context("/insight/?language_id=1"):
        assert routes._language_id() == 1


def test_stats_page_is_untouched(page):
    "The galaxy page must not have added anything to /stats/ itself."
    resp = page.get("/stats/")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert 'id="insightGalaxy"' not in html
    assert "insight-galaxy.js" not in html
    assert "three.module.min.js" not in html
    assert "insight3d.js" not in html

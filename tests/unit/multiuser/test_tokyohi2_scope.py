"""
TokyoHi 2 must behave like a Song feature, not a separate site: the page is
behind the Song login, the API answers 401 instead of redirecting, and the
mirrored progress belongs to the signed-in account.

Skipped when the local plugin is not installed.
"""

import json
import re

import pytest

pytest.importorskip("lute_tokyohi2")


def _bootstrap(html):
    match = re.search(r"window\.__SONG__ = (\{.*?\});", html)
    assert match, "no bootstrap script"
    return json.loads(match.group(1))


def test_page_redirects_and_api_returns_401(mu_client):
    page = mu_client.get("/tokyohi2/")
    assert page.status_code == 302
    assert "/login" in page.headers["Location"]

    # A JSON client cannot follow a login redirect, so the API must say 401.
    for url in (
        "/tokyohi2/api/state",
        "/tokyohi2/api/report",
        "/tokyohi2/api/study/report",
    ):
        response = mu_client.get(url)
        assert response.status_code == 401, url
        assert response.get_json()["error"] == "login required"


def test_identity_comes_from_the_song_session(mu_client):
    mu_client.login("admin", "pass1234")
    response = mu_client.get("/tokyohi2/")
    assert response.status_code == 200
    song = _bootstrap(response.get_data(as_text=True))
    assert song["username"] == "admin"
    assert song["api"] == "/tokyohi2/api/"

    session = mu_client.get("/tokyohi2/api/session").get_json()
    assert session["username"] == "admin"


def test_state_is_isolated_per_account(mu_client):
    mu_client.login("admin", "pass1234")
    created = mu_client.post(
        "/users/new",
        data={"username": "bob", "password": "bobpass", "confirm": "bobpass"},
        follow_redirects=True,
    )
    assert b"created" in created.data

    payload = {"items": [{"key": "tokyohi-shibuya-2", "value": '{"steps":3}'}]}
    assert mu_client.put("/tokyohi2/api/state", json=payload).status_code == 200
    keys = mu_client.get("/tokyohi2/api/state").get_json()["keys"]
    assert keys["tokyohi-shibuya-2"]["value"] == '{"steps":3}'

    mu_client.post("/logout")
    mu_client.login("bob", "bobpass")
    assert mu_client.get("/tokyohi2/api/state").get_json()["keys"] == {}
    mu_client.put(
        "/tokyohi2/api/state",
        json={"items": [{"key": "tokyohi-words-v1", "value": "{}"}]},
    )
    keys = mu_client.get("/tokyohi2/api/state").get_json()["keys"]
    assert set(keys) == {"tokyohi-words-v1"}


def test_default_practice_records_land_in_the_report(mu_client):
    mu_client.login("admin", "pass1234")
    data = {"level": "N5", "area": "vocab", "seed": "pytest"}
    data.update({f"q{i}": "1" for i in range(10)})
    page = mu_client.post("/tokyohi2/practice", data=data)
    assert page.status_code == 200

    report = mu_client.get("/tokyohi2/api/report").get_json()
    assert report["attempts"], "practice score was not recorded"
    assert report["attempts"][-1]["level"] == 5
    assert report["levels"]["5"]["answered"] == 10


def test_metrics_and_attempts_tolerate_older_shapes(mu_client):
    "A dict-shaped paper or a flat metrics body must not 500 the report."
    mu_client.login("admin", "pass1234")

    assert (
        mu_client.post("/tokyohi2/api/metrics", json={"ms": 90000}).status_code == 200
    )
    days = mu_client.get("/tokyohi2/api/study/report").get_json()
    assert days[-1]["ms"] >= 90000

    paper = {
        "config": {"level": 5, "mode": "single", "subject": "vocab"},
        "number": "ZZZ",
        "day": "2026-12-25",
        "picks": {"n5-a-1": 2, "n5-a-2": 1},
        "answers": {"n5-a-1": 2, "n5-a-2": 3},
    }
    key = "tokyohi-mock-v1-legacy-results"
    assert (
        mu_client.put(
            "/tokyohi2/api/state",
            json={"items": [{"key": key, "value": json.dumps([paper])}]},
        ).status_code
        == 200
    )

    page = mu_client.get("/tokyohi2/report")
    assert page.status_code == 200
    report = mu_client.get("/tokyohi2/api/report").get_json()
    legacy = [a for a in report["attempts"] if a["number"] == "ZZZ"]
    assert legacy and legacy[-1]["answered"] == 2 and legacy[-1]["correct"] == 1

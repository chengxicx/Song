"""
SeoulHi behaves like a Song feature, not a separate site: the page sits
behind the Song login, API calls answer 401 instead of redirecting, progress
is isolated per account, and saved words land in the Song term database with
the ``seoulhi`` tag.

Skipped when the local plugin is not installed.
"""

import json
import re

import pytest

pytest.importorskip("lute_seoulhi")


def _bootstrap(html):
    match = re.search(r"window\.__SONG__ = (\{.*?\});", html)
    assert match, "no bootstrap script"
    return json.loads(match.group(1))


def test_page_redirects_and_api_returns_401(mu_client):
    page = mu_client.get("/seoulhi/")
    assert page.status_code == 302
    assert "/login" in page.headers["Location"]

    for url in (
        "/seoulhi/api/state",
        "/seoulhi/api/report",
        "/seoulhi/api/study/report",
        "/seoulhi/api/words",
        "/seoulhi/api/bank/levels",
        "/seoulhi/api/bank/questions?level=A&area=vocab",
    ):
        response = mu_client.get(url)
        assert response.status_code == 401, url
        assert response.get_json()["error"] == "login required"


def test_versioned_assets_are_public_but_not_the_shell(mu_client):
    "The login page can still preload the static build; the page itself is gated."
    response = mu_client.get(
        "/seoulhi/a/0.1.0-deadbeef/assets/main.js", follow_redirects=True
    )
    assert response.status_code == 200
    assert "javascript" in response.mimetype
    assert mu_client.get("/seoulhi/").status_code == 302


def test_identity_comes_from_the_song_session(mu_client):
    mu_client.login("admin", "pass1234")
    response = mu_client.get("/seoulhi/")
    assert response.status_code == 200
    song = _bootstrap(response.get_data(as_text=True))
    assert song["username"] == "admin"
    assert song["api"] == "/seoulhi/api/"
    assert song["tts"] == "/tts/ko/"

    session = mu_client.get("/seoulhi/api/session").get_json()
    assert session["username"] == "admin"
    assert session["api"] == "/seoulhi/api/"


def test_static_build_loads_after_login(mu_client):
    mu_client.login("admin", "pass1234")
    html = mu_client.get("/seoulhi/").get_data(as_text=True)
    base = re.search(r'<base href="([^"]+)">', html).group(1)
    assert base.startswith("/seoulhi/a/")
    for rel, mime in (
        ("assets/main.js", "javascript"),
        ("assets/style.css", "css"),
        ("vendor/three.module.min.js", "javascript"),
        ("content/data/world.json", "json"),
        ("reuse/characters.json", "json"),
        ("reuse/duo-full.webp", ""),
        ("reuse/bgm-letter.mp3", "audio"),
    ):
        response = mu_client.get(base + rel)
        assert response.status_code == 200, rel
        if mime:
            assert mime in response.mimetype, (rel, response.mimetype)


def test_state_is_isolated_per_account(mu_client):
    mu_client.login("admin", "pass1234")
    created = mu_client.post(
        "/users/new",
        data={"username": "bob", "password": "bobpass", "confirm": "bobpass"},
        follow_redirects=True,
    )
    assert b"created" in created.data

    payload = {"items": [{"key": "seoulhi-profile-v1", "value": '{"character":"duo"}'}]}
    assert mu_client.put("/seoulhi/api/state", json=payload).status_code == 200
    keys = mu_client.get("/seoulhi/api/state").get_json()["keys"]
    assert keys["seoulhi-profile-v1"]["value"] == '{"character":"duo"}'

    mu_client.post("/logout")
    mu_client.login("bob", "bobpass")
    assert mu_client.get("/seoulhi/api/state").get_json()["keys"] == {}
    mu_client.put(
        "/seoulhi/api/state",
        json={"items": [{"key": "seoulhi-words-v1", "value": '{"cards":[]}'}]},
    )
    keys = mu_client.get("/seoulhi/api/state").get_json()["keys"]
    assert set(keys) == {"seoulhi-words-v1"}

    mu_client.post("/logout")
    mu_client.login("admin", "pass1234")
    keys = mu_client.get("/seoulhi/api/state").get_json()["keys"]
    assert set(keys) == {"seoulhi-profile-v1"}


def test_metrics_and_attempts_land_in_the_report(mu_client):
    mu_client.login("admin", "pass1234")
    assert mu_client.post("/seoulhi/api/metrics", json={"ms": 90000}).status_code == 200
    days = mu_client.get("/seoulhi/api/study/report").get_json()
    assert days[-1]["ms"] >= 90000

    paper = {
        "number": "PYTEST-1",
        "day": "2026-12-30",
        "config": {"band": "B", "mode": "single", "subject": "listening"},
        "picks": [1, 2, 0],
        "answers": [1, 3, 4],
    }
    assert (
        mu_client.put(
            "/seoulhi/api/state",
            json={
                "items": [
                    {"key": "seoulhi-mock-v1-web-results", "value": json.dumps([paper])}
                ]
            },
        ).status_code
        == 200
    )
    report = mu_client.get("/seoulhi/api/report").get_json()
    row = [a for a in report["attempts"] if a["number"] == "PYTEST-1"]
    assert row, "attempt missing from report"
    assert (
        row[-1]["band"] == "B" and row[-1]["answered"] == 2 and row[-1]["correct"] == 1
    )
    assert report["levels"]["B"]["accuracy"] == 50


def test_saving_a_word_writes_a_song_term_once_and_unsave_keeps_it(
    mu_client, mu_enabled_app
):
    from sqlalchemy import text  # pylint: disable=C0415

    from lute.db import db  # pylint: disable=C0415
    from lute.language.service import (
        Service as LanguageService,
    )  # pylint: disable=C0415
    from lute.multiuser import context  # pylint: disable=C0415

    mu_client.login("admin", "pass1234")
    with mu_enabled_app.app_context(), context.user_scope("admin"):
        lang = LanguageService(db.session).get_language_def("Korean").language
        db.session.add(lang)
        db.session.commit()

    payload = {
        "id": "가게|gage",
        "word": "가게",
        "reading": "gage",
        "level": "TOPIK-A",
        "save": True,
    }
    saved = mu_client.post("/seoulhi/api/words", json=payload)
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()["saved"] is True

    with mu_enabled_app.app_context(), context.user_scope("admin"):
        count = db.session.execute(
            text("SELECT COUNT(*) FROM words WHERE WoText = '가게'")
        ).scalar()
        assert count == 1
        tagged = db.session.execute(
            text(
                "SELECT COUNT(*) FROM wordtags wt JOIN tags t ON t.TgID = wt.WtTgID "
                "JOIN words w ON w.WoID = wt.WtWoID WHERE w.WoText = '가게' AND t.TgText = 'seoulhi'"
            )
        ).scalar()
        assert tagged == 1
        translation = db.session.execute(
            text("SELECT WoTranslation FROM words WHERE WoText = '가게'")
        ).scalar()
        assert translation == "店铺"

    unsaved = mu_client.post("/seoulhi/api/words", json={**payload, "save": False})
    assert unsaved.status_code == 200
    assert unsaved.get_json()["saved"] is False
    report = mu_client.get("/seoulhi/api/report").get_json()
    assert report["words"]["saved"] == 0

    with mu_enabled_app.app_context(), context.user_scope("admin"):
        count = db.session.execute(
            text("SELECT COUNT(*) FROM words WHERE WoText = '가게'")
        ).scalar()
        assert count == 1, "unsaving must not delete the Song term"


def test_bank_reports_only_public_question_fields(mu_client):
    mu_client.login("admin", "pass1234")
    data = mu_client.get(
        "/seoulhi/api/bank/questions?level=A&area=grammar&limit=3"
    ).get_json()
    assert data["total"] == 22
    assert len(data["items"]) == 3
    assert all("answer" not in item for item in data["items"])
    detail = mu_client.get(
        f"/seoulhi/api/bank/question/{data['items'][0]['id']}"
    ).get_json()
    assert isinstance(detail["answer"], int)

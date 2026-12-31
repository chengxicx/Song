"""
The Game menu in base.html.

Games (Lexitown, Murmur Town, PicWords, TokyoHi 2) sit under their own
top-level tab between Book and Term.  The tab is contributed by plugins
through the registry, so it must not render at all when no game plugin
is installed.
"""

import re

from lute.feature import get_registry
from lute.feature.registry import MenuItem


def _menu_bar_html(client):
    "A page rendered by base.html, so it carries the menu bar."
    return client.get("/term/index").data.decode("utf-8")


def test_game_menu_hidden_without_game_plugins(english, client, monkeypatch):
    "No game plugin means no Game tab, even though the book menu exists."
    registry = get_registry()
    monkeypatch.setattr(registry, "menu_items", [])
    html = _menu_bar_html(client)
    assert 'id="menu_books"' in html
    assert 'id="menu_game"' not in html


def test_game_menu_lists_the_games(english, client, monkeypatch):
    "With game items registered the tab shows up between Book and Term."
    registry = get_registry()
    monkeypatch.setattr(
        registry,
        "menu_items",
        [
            MenuItem(parent="book", label="故事生成器", url="/storygen/", order=50),
            MenuItem(parent="game", label="莫斯科hi", url="/moscowhi/", order=49),
            MenuItem(parent="game", label="首尔hi", url="/seoulhi/", order=48),
            MenuItem(parent="game", label="东京日和", url="/tokyohi/", order=47),
            MenuItem(parent="game", label="看图背单词", url="/picwords/", order=45),
            MenuItem(parent="game", label="低语镇", url="/murmurtown/", order=44),
            MenuItem(parent="game", label="词彩小镇", url="/lexitown/", order=40),
        ],
    )
    html = _menu_bar_html(client)
    books_at = html.index('id="menu_books"')
    game_at = html.index('id="menu_game"')
    terms_at = html.index('id="menu_terms"')
    assert books_at < game_at < terms_at

    game = html[game_at:terms_at]
    assert re.findall(r'href="([^"]+)"', game) == [
        "/lexitown/",
        "/murmurtown/",
        "/picwords/",
        "/tokyohi/",
        "/seoulhi/",
        "/moscowhi/",
    ]
    assert "/storygen/" not in game


def test_game_tab_follows_ui_language(english, client):
    "The tab header is translated; the installed plugins keep their labels."
    from lute.settings.current import current_settings

    try:
        current_settings()["ui_language"] = "zh"
        html = _menu_bar_html(client)
        game = html[html.index('id="menu_game"') : html.index('id="menu_terms"')]
        assert ">游戏<" in game
        assert "低语镇" in game
        assert "看图背单词" in game
        assert "东京日和" in game
        assert "东京日和 2" not in game
    finally:
        current_settings().pop("ui_language", None)

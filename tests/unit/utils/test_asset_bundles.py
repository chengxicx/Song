"""
Tests for runtime asset bundles (lute.utils.asset_bundles).
"""

import re

import pytest

from lute.utils import asset_bundles


def _touch(root, relpath, text):
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_bundle_sources(tmp_path, name):
    for rel in asset_bundles.BUNDLES[name]["files"]:
        _touch(tmp_path, rel, f"/* {rel} */\n")


def test_bundle_concatenates_in_order_with_content_hash_url(tmp_path):
    _make_bundle_sources(tmp_path, "lute-base-js")
    bundle = asset_bundles.get_bundle(str(tmp_path), "lute-base-js")
    assert bundle is not None
    text = bundle["content"].decode("utf-8")
    # Files appear in load order.
    positions = [
        text.index(f"/* {rel} */")
        for rel in asset_bundles.BUNDLES["lute-base-js"]["files"]
    ]
    assert positions == sorted(positions)
    assert bundle["ext"] == "js"
    assert "javascript" in bundle["content_type"]
    url = asset_bundles.bundle_url(str(tmp_path), "lute-base-js")
    assert url == f"/bundles/lute-base-js.js?v={bundle['version']}"
    assert len(bundle["version"]) == 10


def test_bundle_rebuilds_when_a_source_file_changes(tmp_path):
    _make_bundle_sources(tmp_path, "lute-base-js")
    first = asset_bundles.get_bundle(str(tmp_path), "lute-base-js")
    again = asset_bundles.get_bundle(str(tmp_path), "lute-base-js")
    assert again["version"] == first["version"], "cached while unchanged"

    rel = asset_bundles.BUNDLES["lute-base-js"]["files"][0]
    _touch(tmp_path, rel, "/* changed content */\n")
    changed = asset_bundles.get_bundle(str(tmp_path), "lute-base-js")
    assert changed["version"] != first["version"]
    assert "changed content" in changed["content"].decode("utf-8")


def test_css_bundle_rewrites_relative_urls_and_drops_charset(tmp_path):
    _touch(
        tmp_path,
        "vendor/jquery/jquery-ui.css",
        '.ui { background: url("/static/img/x.png"); }\n',
    )
    _touch(
        tmp_path,
        "css/styles.css",
        '@charset "UTF-8";\n.a { background: url("../icn/reload.png"); }\n',
    )
    _touch(
        tmp_path,
        "css/player-styles.css",
        ".b { background: url('/static/icn/play.svg'); }\n",
    )
    _touch(tmp_path, "css/review.css", ".c { color: red; }\n")

    bundle = asset_bundles.get_bundle(str(tmp_path), "core-css")
    text = bundle["content"].decode("utf-8")
    assert "/static/icn/reload.png" in text
    assert "../icn/reload.png" not in text
    assert "@charset" not in text.lower()
    assert 'url("/static/img/x.png")' in text
    assert "/static/icn/play.svg" in text
    assert bundle["ext"] == "css"
    assert bundle["content_type"].startswith("text/css")


def test_listing_css_skips_leading_charset_in_tagify(tmp_path):
    _touch(tmp_path, "vendor/tagify/tagify.css", '@charset "UTF-8";.tagify{}\n')
    _touch(tmp_path, "vendor/tagify/tagify_overrides.css", ".o{}\n")
    _touch(tmp_path, "vendor/datatables/datatables.min.css", ".d{}\n")
    content = asset_bundles.get_bundle(str(tmp_path), "listing-css")["content"]
    assert b"@charset" not in content


def test_unknown_bundle_is_none_and_url_raises(tmp_path):
    assert asset_bundles.get_bundle(str(tmp_path), "does-not-exist") is None
    with pytest.raises(KeyError):
        asset_bundles.bundle_url(str(tmp_path), "does-not-exist")


def test_missing_sources_yield_placeholder_url_instead_of_raising(tmp_path):
    """
    A scratch static folder (tests redirect app.static_folder to isolate
    uploads) has no vendor files; rendering a page must still work.
    """
    assert asset_bundles.get_bundle(str(tmp_path), "core-css") is None
    assert (
        asset_bundles.bundle_url(str(tmp_path), "core-css")
        == "/bundles/core-css.css?v=0"
    )
    assert (
        asset_bundles.bundle_url(str(tmp_path), "lute-base-js")
        == "/bundles/lute-base-js.js?v=0"
    )
    assert asset_bundles.bundle_url(None, "core-css") == "/bundles/core-css.css?v=0"


def test_bundle_routes_serve_immutable_cache_headers(app):
    client = app.test_client()
    resp = client.get("/bundles/core-css.css")
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("text/css")
    assert "immutable" in resp.headers["Cache-Control"]
    assert "max-age=31536000" in resp.headers["Cache-Control"]
    assert client.get("/bundles/nope.js").status_code == 404
    # Wrong extension for a known bundle is a 404, not a mislabeled asset.
    assert client.get("/bundles/core-css.js").status_code == 404


def test_rendered_page_uses_bundles_instead_of_individual_assets(app, app_context):
    client = app.test_client()
    client.get("/")
    resp = client.get("/settings/index")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "/bundles/core-css.css?v=" in html
    assert "/bundles/listing-css.css?v=" in html
    assert "/bundles/vendor-js.js?v=" in html
    assert "/bundles/lute-base-js.js?v=" in html
    # The vendor files and per-file first-party scripts are not requested.
    assert "vendor/datatables/datatables.min.js" not in html
    assert "vendor/tagify/tagify.min.js" not in html
    assert "js/never_cache/lute.js?" not in html
    assert "js/never_cache/lute-commands.js?" not in html


def test_home_page_uses_external_book_listing_script(app, app_context, english):
    client = app.test_client()
    client.get("/")
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.data.decode("utf-8")
    assert "window.LUTE_BOOK_LISTING = {" in html
    assert "/static/js/never_cache/book-listing.js?v=" in html
    assert "var book_listing_table;" not in html

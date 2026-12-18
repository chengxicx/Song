"""
Tests for the YouTube video book feature.
"""

import gzip
import io
import json
from unittest.mock import patch
from lute.db import db
from lute.book import sensevoice, whisper_transcribe, youtube_media
from lute.book.service import (
    youtube_video_id,
    parse_subtitle_file,
    Service as BookService,
)
from lute.read.routes import _subtitle_words_html
from lute.models.repositories import BookRepository


SAMPLE_SRT = """1
00:00:01,000 --> 00:00:04,200
Hello world.

2
00:00:05,000 --> 00:00:08,500
This is a test subtitle.

3
00:00:10,000 --> 00:00:13,000
Goodbye!
"""

SAMPLE_VTT = """WEBVTT

Kind: captions
Language: en

00:00:01.000 --> 00:00:04.200
Hello world.

00:00:05.000 --> 00:00:08.500
This is a test subtitle.
"""


# ---------------------------------------------------------------------
# youtube_video_id
# ---------------------------------------------------------------------


def test_youtube_video_id_watch_url():
    assert (
        youtube_video_id("https://www.youtube.com/watch?v=J7BXhKSqH6o") == "J7BXhKSqH6o"
    )


def test_youtube_video_id_watch_with_extra_params():
    assert (
        youtube_video_id(
            "https://www.youtube.com/watch?v=J7BXhKSqH6o&t=30s&ab_channel=x"
        )
        == "J7BXhKSqH6o"
    )


def test_youtube_video_id_youtu_be():
    assert youtube_video_id("https://youtu.be/J7BXhKSqH6o") == "J7BXhKSqH6o"


def test_youtube_video_id_embed():
    assert (
        youtube_video_id("https://www.youtube.com/embed/J7BXhKSqH6o") == "J7BXhKSqH6o"
    )


def test_youtube_video_id_shorts():
    assert (
        youtube_video_id("https://www.youtube.com/shorts/J7BXhKSqH6o") == "J7BXhKSqH6o"
    )


def test_youtube_video_id_invalid():
    assert youtube_video_id("https://example.com/not-youtube") is None
    assert youtube_video_id("") is None
    assert youtube_video_id(None) is None


# ---------------------------------------------------------------------
# parse_subtitle_file
# ---------------------------------------------------------------------


def test_parse_srt_file():
    text, cues_json = parse_subtitle_file("sub.srt", io.BytesIO(SAMPLE_SRT.encode()))
    assert text == "Hello world.\nThis is a test subtitle.\nGoodbye!"
    cues = json.loads(cues_json)
    assert len(cues) == 3
    assert cues[0]["start"] == 1.0
    assert cues[0]["end"] == 4.2
    assert cues[0]["text"] == "Hello world."
    assert cues[1]["start"] == 5.0
    assert cues[2]["text"] == "Goodbye!"


def test_parse_vtt_file_with_youtube_header():
    text, cues_json = parse_subtitle_file("sub.vtt", io.BytesIO(SAMPLE_VTT.encode()))
    assert text == "Hello world.\nThis is a test subtitle."
    cues = json.loads(cues_json)
    assert len(cues) == 2
    assert cues[0]["start"] == 1.0


def test_parse_vtt_with_cue_settings_and_metadata():
    "Real YouTube VTT (align settings + X-TIMESTAMP-MAP) parses fine."
    yt_vtt = """WEBVTT
Kind: captions
Language: en

X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0

1
00:00:01.000 --> 00:00:04.200 align:start position:0%
Hello world.

2
00:00:05.000 --> 00:00:08.500 align:start position:0%
This is a test subtitle.
"""
    text, cues_json = parse_subtitle_file("sub.vtt", io.BytesIO(yt_vtt.encode()))
    assert text == "Hello world.\nThis is a test subtitle."
    cues = json.loads(cues_json)
    assert len(cues) == 2
    assert cues[0]["start"] == 1.0
    assert cues[0]["end"] == 4.2
    assert cues[1]["text"] == "This is a test subtitle."


def test_cues_to_srt_text_round_trip():
    "cues -> SRT text -> parse yields the same cues."
    from lute.book.service import cues_to_srt_text, parse_subtitle_content

    cues = [
        {"start": 1.0, "end": 4.2, "text": "Hello world."},
        {"start": 5.5, "end": 65.75, "text": "This is a test subtitle."},
    ]
    srt_text = cues_to_srt_text(cues)
    assert "00:00:01,000 --> 00:00:04,200" in srt_text
    assert "00:01:05,750" in srt_text

    text, cues_json = parse_subtitle_content(srt_text, ext=".srt")
    assert text == "Hello world.\nThis is a test subtitle."
    reparsed = json.loads(cues_json)
    assert reparsed == cues


# ---------------------------------------------------------------------
# Book creation / import
# ---------------------------------------------------------------------


def test_create_youtube_book(app, app_context, spanish):
    "A Book BO with youtube fields saves with the right data."
    from lute.book.model import Book

    b = Book()
    b.title = "My YouTube Book"
    b.language_id = spanish.id
    b.text = "Hello world.\nThis is a test subtitle.\nGoodbye!"
    b.book_type = "youtube"
    b.srt_data = json.dumps(
        [
            {"start": 1.0, "end": 4.2, "text": "Hello world."},
            {"start": 5.0, "end": 8.5, "text": "This is a test subtitle."},
        ]
    )
    b.source_uri = "https://www.youtube.com/watch?v=J7BXhKSqH6o"
    b.book_tags = ["youtube"]
    b.video_current_pos = 2.5

    svc = BookService()
    dbbook = svc.import_book(b, db.session)

    repo = BookRepository(db.session)
    book = repo.find(dbbook.id)
    assert book.book_type == "youtube"
    assert book.source_uri == "https://www.youtube.com/watch?v=J7BXhKSqH6o"
    assert book.video_current_pos == 2.5
    cues = book.cues
    assert len(cues) == 2
    assert cues[0]["text"] == "Hello world."
    assert [t.text for t in book.book_tags] == ["youtube"]


def test_book_cues_empty_when_no_srt():
    from lute.models.book import Book

    b = Book()
    b.srt_data = None
    assert b.cues == []

    b.srt_data = "not valid json"
    assert b.cues == []


# ---------------------------------------------------------------------
# _subtitle_words_html aligns with cues
# ---------------------------------------------------------------------


def test_subtitle_words_html_aligns_with_cues(app, app_context, english):
    "Each cue gets a rendered word chunk, in order."
    from lute.book.model import Book

    b = Book()
    b.title = "YT"
    b.language_id = english.id
    b.text = "Hello world.\nThis is a test subtitle.\nGoodbye!"
    b.book_type = "youtube"
    b.srt_data = json.dumps(
        [
            {"start": 1.0, "end": 4.2, "text": "Hello world."},
            {"start": 5.0, "end": 8.5, "text": "This is a test subtitle."},
            {"start": 10.0, "end": 13.0, "text": "Goodbye!"},
        ]
    )

    svc = BookService()
    dbbook = svc.import_book(b, db.session)

    words = _subtitle_words_html(dbbook)
    assert len(words) == 3, "one HTML chunk per cue"
    assert "Hello" in words[0] and "world" in words[0]
    assert "This" in words[1] and "subtitle" in words[1]
    assert "Goodbye" in words[2]


def test_subtitle_words_html_pads_missing_chunks(app, app_context, english):
    "If tokenization yields fewer chunks, the list is padded to the cue count."
    from lute.book.model import Book

    b = Book()
    b.title = "YT2"
    b.language_id = english.id
    b.text = "One line only"
    b.book_type = "youtube"
    b.srt_data = json.dumps(
        [
            {"start": 1.0, "end": 2.0, "text": "One"},
            {"start": 2.0, "end": 3.0, "text": "line only"},
        ]
    )

    svc = BookService()
    dbbook = svc.import_book(b, db.session)

    words = _subtitle_words_html(dbbook)
    assert len(words) == 2
    assert words[0] != ""
    assert words[1] != ""


def test_subtitle_words_html_rebuilds_when_term_status_changes(
    app, app_context, english
):
    "A cached subtitle render must not keep serving a stale status."
    import re

    from lute.book.model import Book
    from lute.models.term import Term
    from lute.read.routes import _subtitle_words_html

    b = Book()
    b.title = "YT_STALE"
    b.language_id = english.id
    b.text = "Hello world."
    b.book_type = "youtube"
    b.srt_data = json.dumps([{"start": 1.0, "end": 4.0, "text": "Hello world."}])

    svc = BookService()
    dbbook = svc.import_book(b, db.session)

    # Build the cache while the term is unknown (status 0).
    first = _subtitle_words_html(dbbook)
    assert "status0" in first[0]

    # Simulate a status change applied directly to the shared DB by
    # another worker (i.e. this worker's in-memory cache was NOT
    # invalidated by the status-update POST).
    wid = int(re.search(r'data-wid="(\d+)"', first[0]).group(1))
    term = db.session.get(Term, wid)
    assert term is not None
    term.status = 2
    db.session.add(term)
    db.session.commit()

    # The stale cache entry must be detected and rebuilt with the new
    # status instead of serving the old status0 HTML.
    second = _subtitle_words_html(dbbook)
    hello_span = re.search(r"<span[^>]*>Hello</span>", second[0]).group(0)
    assert 'data-status-class="status2"' in hello_span
    assert 'data-status-class="status0"' not in hello_span


# ---------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------


def _make_youtube_book(app, app_context, english):
    from lute.book.model import Book

    b = Book()
    b.title = "Route YouTube Book"
    b.language_id = english.id
    b.text = "Hello world.\nThis is a test subtitle.\nGoodbye!"
    b.book_type = "youtube"
    b.srt_data = json.dumps(
        [
            {"start": 1.0, "end": 4.2, "text": "Hello world."},
            {"start": 5.0, "end": 8.5, "text": "This is a test subtitle."},
            {"start": 10.0, "end": 13.0, "text": "Goodbye!"},
        ]
    )
    b.source_uri = "https://www.youtube.com/watch?v=J7BXhKSqH6o"
    b.book_tags = ["youtube"]
    svc = BookService()
    dbbook = svc.import_book(b, db.session)
    return dbbook


# ---------------------------------------------------------------------
# Incremental subtitle refresh (?term= / ?cue=)
# ---------------------------------------------------------------------


def _make_three_cue_book(english, title):
    "A 3-cue youtube book whose cue 0 contains 'Hello'."
    from lute.book.model import Book

    b = Book()
    b.title = title
    b.language_id = english.id
    b.text = "Hello world.\nThis is a test subtitle.\nGoodbye!"
    b.book_type = "youtube"
    b.srt_data = json.dumps(
        [
            {"start": 1.0, "end": 4.2, "text": "Hello world."},
            {"start": 5.0, "end": 8.5, "text": "This is a test subtitle."},
            {"start": 10.0, "end": 13.0, "text": "Goodbye!"},
        ]
    )
    return BookService().import_book(b, db.session)


def _save_term(language, text, status):
    "Create/update a term through the repository, as a term save would."
    from lute.term.model import Repository

    repo = Repository(db.session)
    term = repo.find_or_new(language.id, text)
    term.status = status
    repo.add(term)
    repo.commit()
    return term


def test_render_cue_chunks_skips_context_processor_per_token(app, app_context, english):
    """
    Subtitle word HTML renders each token from the Jinja template
    directly; going through render_template() runs the app-wide context
    processor (backup settings, languages, theme CSS) for every single
    token, which made a 40-cue window take ~2.5s and queued other
    requests behind it.
    """
    from sqlalchemy import event

    from lute.read.routes import _render_cue_chunks

    dbbook = _make_three_cue_book(english, "YT_FAST_RENDER")
    cues = list(dbbook.cues)
    # Warm terms/indexes so the measured pass is pure rendering work.
    _render_cue_chunks(cues, dbbook.language)

    selects = []
    engine = db.session.connection().engine

    def _record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().lower().startswith("select"):
            selects.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        html, statuses = _render_cue_chunks(cues, dbbook.language)
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    assert sum(len(h) for h in html) > 100, "cues rendered to word HTML"
    assert statuses, "term statuses returned for cache freshness"
    # A handful of token/term lookups; the old per-token render_template
    # path ran the context processor (several queries per word) instead.
    assert len(selects) < 40, f"too many queries per render: {len(selects)}"


def test_incremental_term_patch_updates_cache_in_place(app, app_context, english):
    "GET ?term= re-renders just the cues containing the term; cache stays."
    import re

    from lute.read.routes import (
        _subtitle_words_html,
        _yt_subtitle_words_cache,
    )

    dbbook = _make_three_cue_book(english, "YT_INCR")
    _subtitle_words_html(dbbook)  # build the cache with unknown words
    term = _save_term(english, "Hello", 2)

    client = app.test_client()
    resp = client.get(
        f"/read/youtube_subtitle_words/{dbbook.id}",
        query_string={"term": term.text},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["patched"] is True, "a cache entry existed and was updated"
    assert list(data["cues"].keys()) == ["0"], "only cue 0 contains 'Hello'"
    hello_span = re.search(r"<span[^>]*>Hello</span>", data["cues"]["0"]).group(0)
    assert 'data-status-class="status2"' in hello_span

    # The cache entry was patched in place, not dropped: a later full
    # fetch reuses it (with the fresh status) instead of re-tokenizing.
    keys = [k for k in _yt_subtitle_words_cache if k[1] == dbbook.id]
    assert keys, "cache entry must survive the patch"
    full = _subtitle_words_html(dbbook)
    assert 'data-status-class="status2"' in re.search(
        r"<span[^>]*>Hello</span>", full[0]
    ).group(0)


def test_incremental_cue_param_rerenders_single_cue(app, app_context, english):
    "GET ?cue=N returns just that cue's HTML."
    from lute.read.routes import _subtitle_words_html

    dbbook = _make_three_cue_book(english, "YT_CUE")
    _subtitle_words_html(dbbook)

    client = app.test_client()
    resp = client.get(f"/read/youtube_subtitle_words/{dbbook.id}?cue=2")
    assert resp.status_code == 200
    data = resp.get_json()
    assert list(data["cues"].keys()) == ["2"]
    assert "Goodbye" in data["cues"]["2"]


def test_incremental_reports_patched_false_after_invalidate(app, app_context, english):
    "After an invalidation the player learns it needs a full refresh."
    from lute.read.routes import _subtitle_words_html, invalidate_yt_subtitle_cache

    dbbook = _make_three_cue_book(english, "YT_INVALIDATED")
    _subtitle_words_html(dbbook)
    invalidate_yt_subtitle_cache()

    client = app.test_client()
    resp = client.get(f"/read/youtube_subtitle_words/{dbbook.id}?cue=0")
    data = resp.get_json()
    assert data["patched"] is False
    assert "Hello" in data["cues"]["0"]


def test_incremental_term_patch_strips_zero_width_spaces(app, app_context, english):
    "Multiword term text carries ZWS; matching must still hit cue text."
    from lute.read.routes import _subtitle_words_html

    dbbook = _make_three_cue_book(english, "YT_ZWS")
    _subtitle_words_html(dbbook)
    term = _save_term(english, "Hello world", 3)
    assert "\u200b" in term.text, "multiword terms contain zero-width spaces"

    client = app.test_client()
    resp = client.get(
        f"/read/youtube_subtitle_words/{dbbook.id}",
        query_string={"term": term.text},
    )
    data = resp.get_json()
    assert list(data["cues"].keys()) == ["0"], "ZWS-stripped needle matches cue 0"


def test_bulk_update_status_patches_subtitle_cache(app, app_context, english):
    "Bulk status changes patch the cache in place instead of clearing it."
    import re

    from lute.read.routes import (
        _subtitle_words_html,
        _yt_subtitle_words_cache,
    )

    dbbook = _make_three_cue_book(english, "YT_BULK")
    _save_term(english, "Hello", 1)
    first = _subtitle_words_html(dbbook)
    wid = int(re.search(r'data-wid="(\d+)"', first[0]).group(1))

    client = app.test_client()
    resp = client.post(
        "/term/bulk_update_status",
        json={"updates": [{"new_status": 5, "termids": [str(wid)]}]},
    )
    assert resp.status_code == 200

    keys = [k for k in _yt_subtitle_words_cache if k[1] == dbbook.id]
    assert keys, "bulk update must patch, not clear, the cache"
    full = _subtitle_words_html(dbbook)
    hello_span = re.search(r"<span[^>]*>Hello</span>", full[0]).group(0)
    assert 'data-status-class="status5"' in hello_span


def test_subtitle_words_gzip_response(app, app_context, english):
    "The endpoint gzips its body when the client accepts gzip."
    dbbook = _make_three_cue_book(english, "YT_GZIP")
    _subtitle_words_html(dbbook)

    client = app.test_client()
    gzipped = client.get(
        f"/read/youtube_subtitle_words/{dbbook.id}",
        headers={"Accept-Encoding": "gzip"},
    )
    assert gzipped.status_code == 200
    assert gzipped.headers.get("Content-Encoding") == "gzip"
    words = json.loads(gzip.decompress(gzipped.data))
    assert words[0] != ""

    plain = client.get(f"/read/youtube_subtitle_words/{dbbook.id}")
    assert plain.headers.get("Content-Encoding") is None
    assert plain.get_json()[0] != ""


def test_window_params_return_only_the_requested_cues(app, app_context, english):
    "GET ?from=&to= returns that range plus the total cue count."
    from lute.read.routes import _subtitle_words_html

    dbbook = _make_three_cue_book(english, "YT_WINDOW")
    _subtitle_words_html(dbbook)

    client = app.test_client()
    resp = client.get(
        f"/read/youtube_subtitle_words/{dbbook.id}",
        query_string={"from": 1, "to": 2},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["total"] == 3
    assert sorted(data["cues"].keys()) == ["1", "2"]
    assert "Goodbye" in data["cues"]["2"]


def test_window_params_are_clamped_to_the_book(app, app_context, english):
    "A window past the last cue is clamped, not an error."
    from lute.read.routes import _subtitle_words_html

    dbbook = _make_three_cue_book(english, "YT_WINDOW_CLAMP")
    _subtitle_words_html(dbbook)

    client = app.test_client()
    resp = client.get(
        f"/read/youtube_subtitle_words/{dbbook.id}",
        query_string={"from": 0, "to": 99},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["total"] == 3
    assert sorted(data["cues"].keys()) == ["0", "1", "2"]


def test_window_does_not_tokenize_the_whole_book_when_uncached(
    app, app_context, english
):
    "With no cached render, only the requested cues are tokenized."
    from lute.read.routes import (
        _subtitle_words_html,
        _yt_subtitle_words_cache,
        invalidate_yt_subtitle_cache,
    )

    dbbook = _make_three_cue_book(english, "YT_WINDOW_COLD")
    invalidate_yt_subtitle_cache()
    _yt_subtitle_words_cache.clear()

    client = app.test_client()
    resp = client.get(
        f"/read/youtube_subtitle_words/{dbbook.id}",
        query_string={"from": 1, "to": 2},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["total"] == 3
    assert sorted(data["cues"].keys()) == ["1", "2"]

    # A long book is expensive to tokenize, so a windowed request must
    # not trigger the full-book render as a side effect.
    keys = [k for k in _yt_subtitle_words_cache if k[1] == dbbook.id]
    assert keys == [], "window request must not build the full-book cache"

    _subtitle_words_html(dbbook)  # still available, renders on demand
    assert len(_subtitle_words_html(dbbook)) == 3


def test_read_page_passes_youtube_data(app, app_context, english, client):
    "Reading a youtube book renders the player with cues and words."
    dbbook = _make_youtube_book(app, app_context, english)

    resp = client.get(f"/read/{dbbook.id}/page/1")
    assert resp.status_code == 200
    content = resp.get_data(as_text=True)

    assert "yt-player-container" in content
    assert "J7BXhKSqH6o" in content
    assert "youtube-player.js" in content
    assert "Hello world." in content
    assert "This is a test subtitle." in content

    # The opaque pause cover lives inside the video wrap (so it also
    # covers the iframe in fullscreen) and uses the video's own poster,
    # with hqdefault as the fallback when maxresdefault is missing.
    wrap = content[content.index('class="yt-player-video-wrap"') :]
    wrap = wrap[: wrap.index('id="yt-player-loading"')]
    assert 'id="yt-player-pause-cover"' in wrap
    assert "https://i.ytimg.com/vi/J7BXhKSqH6o/maxresdefault.jpg" in wrap
    assert "https://i.ytimg.com/vi/J7BXhKSqH6o/hqdefault.jpg" in wrap


def test_youtube_player_suppresses_captions_and_paused_chrome():
    """
    YouTube's embedded player paints its own captions and paused chrome
    (title / avatar / share / watch later / more videos / logo) inside the
    cross-origin iframe.  The player must tear the captions module down and
    toggle the opaque pause cover on the IFrame API state changes; a
    missing call site would silently bring the clutter back.
    """
    import os

    import lute

    root = os.path.dirname(lute.__file__)
    with open(
        os.path.join(root, "static", "js", "youtube-player.js"), encoding="utf-8"
    ) as f:
        js = f.read()
    with open(
        os.path.join(root, "static", "css", "player-styles.css"), encoding="utf-8"
    ) as f:
        css = f.read()

    assert "cc_load_policy: 0" in js
    assert 'unloadModule("captions")' in js
    assert 'setOption("captions", "track", {})' in js
    assert "onApiChange" in js, "late-loaded captions module must be torn down"
    assert "ytUpdatePauseCover(api, state)" in js
    assert "ytUpdatePauseCover(api, e.data)" in js

    # The cover's flex display would beat the UA [hidden] rule without
    # its own [hidden] rule; it must also stack above the iframe and below
    # the loading overlay (which is a following sibling).
    assert ".yt-player-pause-cover[hidden]" in css
    cover_rule = css[css.index(".yt-player-pause-cover {") :]
    cover_rule = cover_rule[: cover_rule.index("}")]
    assert "z-index: 2" in cover_rule
    assert ".yt-player-pause-cover ~ .yt-player-loading" in css


def test_import_webpage_form_renders_youtube_fields(app, app_context, english, client):
    "The import page has a language selector and a youtube form."
    resp = client.get("/book/import_webpage")
    assert resp.status_code == 200
    content = resp.get_data(as_text=True)

    # Language selector (for subtitle parsing).
    assert 'id="webpage-language"' in content
    assert 'id="youtube-language"' in content
    assert "English" in content

    # Youtube type option + fields.
    assert 'value="youtube"' in content
    assert 'id="youtube_url"' in content
    assert 'id="youtube_tag"' in content
    assert '[{"value":"youtube"}]' not in content, "no default tag preset"
    assert 'id="srt_file"' in content


def test_import_youtube_video_route(app, app_context, english, client):
    "POSTing to import_webpage with type=youtube creates a book."
    with patch.object(BookService, "youtube_title", return_value="Route YouTube Book"):
        data = {
            "import_type": "youtube",
            "youtube_url": "https://www.youtube.com/watch?v=J7BXhKSqH6o",
            "youtube_tag": "my-tag",
            "language_id": str(english.id),
            "srt_file": (io.BytesIO(SAMPLE_SRT.encode()), "sub.srt"),
        }
        resp = client.post(
            "/book/import_webpage",
            data=data,
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "/read/" in resp.headers["Location"]

        repo = BookRepository(db.session)
        book = repo.find_by_title("Route YouTube Book", english.id)
        assert book is not None, "book created with the given title"

        assert book.book_type == "youtube"
        assert book.source_uri == "https://www.youtube.com/watch?v=J7BXhKSqH6o"
        assert len(book.cues) == 3
        assert [t.text for t in book.book_tags] == ["my-tag"]


def test_edit_page_propagates_text_to_cues(app, app_context, english, client):
    "Editing a page of a media book updates the subtitle cues used by the player."
    dbbook = _make_youtube_book(app, app_context, english)
    assert len(dbbook.cues) == 3
    assert dbbook.cues[1]["text"] == "This is a test subtitle."

    new_text = "Hello world.\nThis line was edited.\nGoodbye!"
    resp = client.post(
        f"/read/editpage/{dbbook.id}/1",
        data={"text": new_text},
        follow_redirects=False,
    )
    assert resp.status_code == 302

    repo = BookRepository(db.session)
    book = repo.find(dbbook.id)
    assert len(book.cues) == 3
    assert book.cues[0]["text"] == "Hello world."
    assert book.cues[1]["text"] == "This line was edited."
    assert book.cues[2]["text"] == "Goodbye!"
    # Timing data is untouched.
    assert book.cues[1]["start"] == 5.0
    assert book.cues[2]["end"] == 13.0


def test_edit_page_shows_timing_panel(app, app_context, english, client):
    "The page edit form of a media book offers the lyrics timing panel."
    dbbook = _make_youtube_book(app, app_context, english)
    resp = client.get(f"/read/editpage/{dbbook.id}/1")
    assert resp.status_code == 200
    content = resp.get_data(as_text=True)
    assert "Lyrics &amp; timing" in content
    assert "cueDataInput" in content
    assert 'mode: "page"' in content
    assert '"i": 0' in content
    assert '"start": 1.0' in content


def test_edit_page_cue_data_updates_timings(app, app_context, english, client):
    "The timing panel's cue_data writes text + start/end back into the cues."
    dbbook = _make_youtube_book(app, app_context, english)

    cue_data = json.dumps(
        [
            {"i": 0, "start": 1.5, "end": 4.0, "text": "Hello world."},
            {"i": 1, "start": 5.25, "end": 8.0, "text": "Edited via panel."},
            {"i": 2, "start": 10.0, "end": 13.0, "text": "Goodbye!"},
        ]
    )
    resp = client.post(
        f"/read/editpage/{dbbook.id}/1",
        data={
            "text": "Hello world.\nEdited via panel.\nGoodbye!",
            "cue_data": cue_data,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302

    book = BookRepository(db.session).find(dbbook.id)
    assert book.cues[1]["text"] == "Edited via panel."
    assert book.cues[1]["start"] == 5.25
    assert book.cues[1]["end"] == 8.0
    assert book.cues[0]["start"] == 1.5
    # Cues outside the submitted set are untouched.
    assert book.cues[2]["start"] == 10.0
    assert book.cues[2]["end"] == 13.0


def test_edit_page_cue_data_mismatch_keeps_cues(app, app_context, english, client):
    "cue_data for a page whose line count changed is ignored (same guard as text sync)."
    dbbook = _make_youtube_book(app, app_context, english)

    cue_data = json.dumps(
        [
            {"i": 0, "start": 99.0, "end": 99.5, "text": "Hello world."},
            {"i": 1, "start": 99.0, "end": 99.5, "text": "This is a test subtitle."},
            {"i": 2, "start": 99.0, "end": 99.5, "text": "Goodbye!"},
        ]
    )
    resp = client.post(
        f"/read/editpage/{dbbook.id}/1",
        data={
            "text": "Hello world.\nAn extra line.\nThis is a test subtitle.\nGoodbye!",
            "cue_data": cue_data,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302

    book = BookRepository(db.session).find(dbbook.id)
    # Nothing written: the page no longer maps one line per cue.
    assert book.cues[0]["start"] == 1.0
    assert book.cues[1]["start"] == 5.0
    assert book.cues[1]["text"] == "This is a test subtitle."
    assert book.cues[2]["end"] == 13.0


def test_edit_page_cue_data_bad_values_ignored(app, app_context, english, client):
    "Invalid cue_data entries are skipped; the rest still applies."
    dbbook = _make_youtube_book(app, app_context, english)

    cue_data = json.dumps(
        [
            {"i": 0, "start": "not-a-number", "end": 4.0, "text": "Hello world."},
            {"i": 1, "start": -3.0, "end": 8.0, "text": "This is a test subtitle."},
            {"i": 2, "start": 10.5, "end": 13.0, "text": "Goodbye!"},
        ]
    )
    resp = client.post(
        f"/read/editpage/{dbbook.id}/1",
        data={
            "text": "Hello world.\nThis is a test subtitle.\nGoodbye!",
            "cue_data": cue_data,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302

    book = BookRepository(db.session).find(dbbook.id)
    # Entries 0 and 1 are invalid (unparsable / negative time): untouched.
    assert book.cues[0]["start"] == 1.0
    assert book.cues[1]["start"] == 5.0
    # Entry 2 is valid and applied.
    assert book.cues[2]["start"] == 10.5


def test_sync_media_page_text_crlf_line_endings(app, app_context, english):
    "Page text with CRLF line endings still syncs to the cues (mp3 books)."
    from lute.read.routes import _sync_media_page_text_to_cues

    dbbook = _make_youtube_book(app, app_context, english)
    # Stored page text uses CRLF line endings; cue lines split on \n only.
    original_text = "Hello world.\r\nThis is a test subtitle.\r\nGoodbye!"
    new_text = "Hello world.\r\nThis line was edited.\r\nGoodbye!"
    assert (
        _sync_media_page_text_to_cues(dbbook, 1, original_text, new_text) == "updated"
    )

    book = BookRepository(db.session).find(dbbook.id)
    assert book.cues[0]["text"] == "Hello world."
    assert book.cues[1]["text"] == "This line was edited."
    assert book.cues[2]["text"] == "Goodbye!"


def test_sync_media_page_text_drifted_line(app, app_context, english):
    "A page line that already drifted from the cue is still located via best alignment."
    from lute.read.routes import _sync_media_page_text_to_cues

    dbbook = _make_youtube_book(app, app_context, english)
    # Cue 1 is "This is a test subtitle.", but the page already carries an
    # edited (drifted) version of that line.  Best-position alignment must
    # still find the page block and apply an edit made on another line.
    original_text = "Hello world.\nThis is a drifted line.\nGoodbye!"
    new_text = "Hello world.\nThis is a drifted line.\nGoodbye again!"
    assert (
        _sync_media_page_text_to_cues(dbbook, 1, original_text, new_text) == "updated"
    )

    book = BookRepository(db.session).find(dbbook.id)
    assert book.cues[0]["text"] == "Hello world."
    # The drifted line is synced to match the page, and the new edit landed.
    assert book.cues[1]["text"] == "This is a drifted line."
    assert book.cues[2]["text"] == "Goodbye again!"


def test_sync_media_page_text_no_match_does_nothing(app, app_context, english):
    "When the page shares no lines with the cues, the cues are left alone."
    from lute.read.routes import _sync_media_page_text_to_cues

    dbbook = _make_youtube_book(app, app_context, english)
    before = json.loads(dbbook.srt_data)
    original_text = "Completely\nUnrelated\nLines"
    new_text = "Completely\nUnrelated\nChange"
    assert (
        _sync_media_page_text_to_cues(dbbook, 1, original_text, new_text) == "mismatch"
    )
    assert json.loads(dbbook.srt_data) == before


_FIVE_LINES = ["Line one.", "Line two.", "Line three.", "Line four.", "Line five."]


def _make_five_cue_book(app, app_context, english):
    "A 5-cue youtube book, one cue per page line."
    from lute.book.model import Book

    b = Book()
    b.title = "Five cue book"
    b.language_id = english.id
    b.text = "\n".join(_FIVE_LINES)
    b.book_type = "youtube"
    b.srt_data = json.dumps(
        [
            {"start": float(i), "end": float(i) + 0.8, "text": t}
            for i, t in enumerate(_FIVE_LINES)
        ]
    )
    b.source_uri = "https://www.youtube.com/watch?v=J7BXhKSqH6o"
    b.book_tags = ["youtube"]
    return BookService().import_book(b, db.session)


def test_sync_media_page_text_refuses_to_shift_a_drifted_page(
    app, app_context, english
):
    """
    A page whose text has drifted by a line is never re-anchored to a
    neighbouring run of cues.

    Regression: matching the page anywhere in the book let a page that had
    lost a line (two lines merged) bind to the cues one slot later, and the
    page's lines were then written there -- overwriting the correct cue
    texts, so every subtitle in that run showed the previous line.
    """
    from lute.read.routes import _sync_media_page_text_to_cues

    dbbook = _make_five_cue_book(app, app_context, english)
    before = json.loads(dbbook.srt_data)
    assert [c["text"] for c in before] == _FIVE_LINES

    # The page carries a merged line: 4 page lines for 5 cues.  (Such an
    # edit changed the line count, so the sync refused to apply it and the
    # page kept the merged text.)
    page_text = "Line one.\nLine two. Line three.\nLine four.\nLine five."
    assert _sync_media_page_text_to_cues(dbbook, 1, page_text, page_text) == "mismatch"
    assert json.loads(dbbook.srt_data) == before

    # An edit made on that drifted page is refused as well -- never guess.
    edited = "Line one.\nLine two. Line three.\nLine four.\nLine five edited."
    assert _sync_media_page_text_to_cues(dbbook, 1, page_text, edited) == "mismatch"
    assert json.loads(dbbook.srt_data) == before


def test_sync_media_page_text_anchors_to_the_page_position(app, app_context, english):
    """
    Page N's lines go to the cues at page N's own position, not to the cues
    that happen to look most similar earlier in the book.
    """
    from lute.models.book import Text
    from lute.read.routes import _sync_media_page_text_to_cues

    dbbook = _make_five_cue_book(app, app_context, english)
    # Split the single page into two: page 2 starts at cue line 2.
    dbbook.texts[0].text = "Line one.\nLine two."
    db.session.add(Text(dbbook, "Line three.\nLine four.\nLine five.", 2))
    db.session.commit()

    edited = "Line three.\nLine four changed.\nLine five."
    assert (
        _sync_media_page_text_to_cues(
            dbbook, 2, "Line three.\nLine four.\nLine five.", edited
        )
        == "updated"
    )

    book = BookRepository(db.session).find(dbbook.id)
    assert [c["text"] for c in book.cues] == [
        "Line one.",
        "Line two.",
        "Line three.",
        "Line four changed.",
        "Line five.",
    ]


def test_save_youtube_player_data(app, app_context, english, client):
    "The player position is saved via the ajax route."
    dbbook = _make_youtube_book(app, app_context, english)

    resp = client.post(
        "/read/save_youtube_player_data",
        data=json.dumps({"bookid": dbbook.id, "position": 12.5}),
        content_type="application/json",
    )
    assert resp.status_code == 200

    repo = BookRepository(db.session)
    book = repo.find(dbbook.id)
    assert book.video_current_pos == 12.5


def test_books_datatables_show_youtube_book(app, app_context, english, client):
    "The main book list shows youtube books."
    dbbook = _make_youtube_book(app, app_context, english)

    from lute.book.datatables import get_data_tables_list

    params = {
        "draw": "1",
        "columns": [
            {"data": "0", "name": "BkID", "searchable": False, "orderable": False},
            {"data": "1", "name": "BkTitle", "searchable": True, "orderable": True},
            {
                "data": "2",
                "name": "IsCompleted",
                "searchable": False,
                "orderable": False,
            },
        ],
        "order": [{"column": "1", "dir": "asc"}],
        "start": "0",
        "length": "10",
        "search": {"value": "", "regex": False},
        "filtLanguage": "0",
    }
    d = get_data_tables_list(params, False, db.session)
    titles = [row["BkTitle"] for row in d["data"]]
    assert "Route YouTube Book" in titles


def test_edit_book_preserves_type(app, app_context, english, client):
    "Editing a youtube book and saving keeps the youtube data."
    dbbook = _make_youtube_book(app, app_context, english)

    resp = client.get(f"/book/edit/{dbbook.id}")
    assert resp.status_code == 200
    content = resp.get_data(as_text=True)
    assert "youtube" in content
    # The text field holds the SRT original with timestamps (the ">"
    # is HTML-escaped in the rendered textarea).
    assert "00:00:01,000 --&gt; 00:00:04,200" in content

    # POST the edit form, keeping the same (SRT) data.
    form_data = {
        "title": "Route YouTube Book",
        "text": (
            "1\n"
            "00:00:01,000 --> 00:00:04,200\n"
            "Hello world.\n\n"
            "2\n"
            "00:00:05,000 --> 00:00:08,500\n"
            "This is a test subtitle.\n\n"
            "3\n"
            "00:00:10,000 --> 00:00:13,000\n"
            "Goodbye!"
        ),
        "split_by": "paragraphs",
        "threshold_page_tokens": "250",
        "source_uri": "https://www.youtube.com/watch?v=J7BXhKSqH6o",
        "book_tags": '[{"value": "youtube"}]',
        "book_type": "youtube",
    }
    resp = client.post(
        f"/book/edit/{dbbook.id}", data=form_data, follow_redirects=False
    )
    assert resp.status_code == 302

    repo = BookRepository(db.session)
    book = repo.find(dbbook.id)
    assert book.book_type == "youtube"
    assert len(book.cues) == 3


def test_edit_book_updates_cues_from_srt_text(app, app_context, english, client):
    "Editing the SRT text in the edit page updates the cues on save."
    dbbook = _make_youtube_book(app, app_context, english)

    form_data = {
        "title": "Route YouTube Book",
        "text": (
            "1\n"
            "00:00:01,000 --> 00:00:04,200\n"
            "Hello world.\n\n"
            "2\n"
            "00:00:05,000 --> 00:00:08,500\n"
            "This text was edited.\n\n"
            "3\n"
            "00:00:10,000 --> 00:00:13,000\n"
            "Brand new line."
        ),
        "split_by": "paragraphs",
        "threshold_page_tokens": "250",
        "source_uri": "https://www.youtube.com/watch?v=J7BXhKSqH6o",
        "book_tags": '[{"value": "youtube"}]',
        "book_type": "youtube",
    }
    resp = client.post(
        f"/book/edit/{dbbook.id}", data=form_data, follow_redirects=False
    )
    assert resp.status_code == 302

    repo = BookRepository(db.session)
    book = repo.find(dbbook.id)
    assert len(book.cues) == 3
    assert book.cues[1]["text"] == "This text was edited."
    assert book.cues[2]["text"] == "Brand new line."
    assert book.cues[2]["start"] == 10.0


# ---------------------------------------------------------------------
# Subtitle sources: uploaded file / caption track / speech / none
# ---------------------------------------------------------------------

YOUTUBE_URL = "https://www.youtube.com/watch?v=J7BXhKSqH6o"
XHR = {"X-Requested-With": "XMLHttpRequest"}


def _post_youtube(client, english, source, **extra):
    data = {
        "import_type": "youtube",
        "youtube_url": YOUTUBE_URL,
        "language_id": str(english.id),
        "youtube_subtitle_source": source,
    }
    data.update(extra)
    return client.post(
        "/book/import_webpage",
        data=data,
        content_type="multipart/form-data",
        follow_redirects=False,
    )


def test_import_form_renders_subtitle_source_picker(app, app_context, english, client):
    "The youtube form offers the source picker, a unique file id and the engine."
    content = client.get("/book/import_webpage").get_data(as_text=True)
    assert 'id="youtube_subtitle_source"' in content
    assert 'name="youtube_subtitle_source"' in content
    assert 'value="track:' not in content, "tracks are injected by JS"
    assert 'id="youtube_srt_file"' in content
    assert 'id="youtube_whisper_model"' in content
    assert 'id="youtube_tracks_hint"' in content


def test_import_youtube_from_a_caption_track(app, app_context, english, client):
    "Picking a track downloads it and cleans YouTube's VTT markup."
    vtt = (
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:02.000\n"
        "<c>Hello</c> &amp; welcome\n\n"
        "00:00:02.000 --> 00:00:03.000\n"
        "<c>Hello</c> &amp; welcome\n"
    )
    with patch.object(
        BookService, "youtube_title", return_value="Track Book"
    ), patch.object(youtube_media, "download_caption", return_value=(vtt, ".vtt")):
        resp = _post_youtube(client, english, "track:manual:en")

    assert resp.status_code == 302
    book = BookRepository(db.session).find_by_title("Track Book", english.id)
    assert book is not None
    assert book.book_type == "youtube"
    # The repeated rolling cue is dropped, and the markup is gone.
    assert len(book.cues) == 1
    assert book.cues[0]["text"] == "Hello & welcome"


def test_import_youtube_without_subtitles_lands_on_the_edit_page(
    app, app_context, english, client
):
    "Choosing 'no subtitles' creates a readable book with one empty page."
    with patch.object(BookService, "youtube_title", return_value="No Subs Book"):
        resp = _post_youtube(client, english, "none")

    assert resp.status_code == 302
    book = BookRepository(db.session).find_by_title("No Subs Book", english.id)
    assert book is not None
    assert resp.headers["Location"] == f"/book/edit/{book.id}"
    assert len(book.texts) == 1, "one empty page keeps the reader usable"
    assert book.texts[0].text == ""
    assert book.cues == []

    # The reader must still open (the video plays; there is just no text).
    page = client.get(f"/read/{book.id}/page/1")
    assert page.status_code == 200
    assert "yt-player-container" in page.get_data(as_text=True)


def test_import_youtube_auto_without_any_source_reports_an_error(
    app, app_context, english, client
):
    "Auto with no captions and no engine must not silently create an empty book."
    with patch.object(
        youtube_media,
        "youtube_status",
        return_value={"installed": False, "missing": ["yt_dlp"]},
    ), patch.object(
        whisper_transcribe,
        "whisper_status",
        return_value={"installed": False, "missing": []},
    ), patch.object(
        sensevoice, "installed", return_value=False
    ):
        resp = _post_youtube(client, english, "auto")

    assert resp.status_code == 302, "plain posts fall back to a flash+redirect"
    assert (
        BookRepository(db.session).find_by_title("Route YouTube Book", english.id)
        is None
    )


def test_import_youtube_auto_without_any_source_reports_json_to_xhr(
    app, app_context, english, client
):
    "The import page's XHR post gets the reason inline."
    with patch.object(
        youtube_media,
        "youtube_status",
        return_value={"installed": False, "missing": ["yt_dlp"]},
    ), patch.object(
        whisper_transcribe,
        "whisper_status",
        return_value={"installed": False, "missing": []},
    ), patch.object(
        sensevoice, "installed", return_value=False
    ):
        resp = client.post(
            "/book/import_webpage",
            data={
                "import_type": "youtube",
                "youtube_url": YOUTUBE_URL,
                "language_id": str(english.id),
                "youtube_subtitle_source": "auto",
            },
            content_type="multipart/form-data",
            headers=XHR,
            follow_redirects=False,
        )

    assert resp.status_code == 400
    assert "No subtitles are available" in resp.get_json()["error"]


def test_import_youtube_asr_hands_off_to_the_transcription_queue(
    app, app_context, english, client
):
    "The asr source answers with the action the page then posts to /whisper/prepare."
    with patch("lute.book.routes._youtube_asr_ready", return_value=True):
        resp = client.post(
            "/book/import_webpage",
            data={
                "import_type": "youtube",
                "youtube_url": YOUTUBE_URL,
                "language_id": str(english.id),
                "youtube_subtitle_source": "asr",
                "whisper_model": "small",
            },
            content_type="multipart/form-data",
            headers=XHR,
            follow_redirects=False,
        )

    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "action": "transcribe"}


def test_import_youtube_requires_a_language(app, app_context, english, client):
    "A missing language is rejected before any book is built."
    with patch.object(BookService, "youtube_title", return_value="Never"):
        resp = client.post(
            "/book/import_webpage",
            data={
                "import_type": "youtube",
                "youtube_url": YOUTUBE_URL,
                "youtube_subtitle_source": "none",
            },
            content_type="multipart/form-data",
            headers=XHR,
            follow_redirects=False,
        )
    assert resp.status_code == 400
    assert "language" in resp.get_json()["error"].lower()


# ---------------------------------------------------------------------
# /book/youtube endpoints
# ---------------------------------------------------------------------


def test_caption_tracks_endpoint_returns_tracks(app, app_context, english, client):
    track = {"key": "manual:en", "lang": "en", "kind": "manual", "name": "English"}
    with patch.object(
        youtube_media, "youtube_status", return_value={"installed": True, "missing": []}
    ), patch.object(
        youtube_media,
        "list_caption_tracks",
        return_value={"title": "A video", "tracks": [track]},
    ):
        resp = client.get(
            f"/book/youtube/caption_tracks?url={YOUTUBE_URL}&language_id={english.id}"
        )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["title"] == "A video"
    assert data["tracks"] == [track]
    assert "transcribe_ready" in data


def test_caption_tracks_endpoint_rejects_a_bad_url(client):
    resp = client.get("/book/youtube/caption_tracks?url=nope")
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_caption_tracks_endpoint_when_ytdlp_is_missing(client):
    "No yt-dlp: answer installed=false so the page shows the install button."
    with patch.object(
        youtube_media,
        "youtube_status",
        return_value={"installed": False, "missing": ["yt_dlp"]},
    ):
        resp = client.get(f"/book/youtube/caption_tracks?url={YOUTUBE_URL}")
    data = resp.get_json()
    assert data["installed"] is False
    assert data["tracks"] == []


def test_caption_tracks_endpoint_reports_a_bot_check(client):
    with patch.object(
        youtube_media, "youtube_status", return_value={"installed": True, "missing": []}
    ), patch.object(
        youtube_media,
        "list_caption_tracks",
        side_effect=youtube_media.YoutubeBlockedError("blocked by YouTube"),
    ):
        resp = client.get(f"/book/youtube/caption_tracks?url={YOUTUBE_URL}")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "blocked"


def test_youtube_available_and_install_endpoints(client):
    with patch.object(
        youtube_media, "youtube_status", return_value={"installed": True, "missing": []}
    ):
        assert client.get("/book/youtube/available").get_json()["installed"] is True

    with patch.object(
        youtube_media, "install_ytdlp", return_value=(True, "Installed yt-dlp.")
    ):
        data = client.post("/book/youtube/install").get_json()
    assert data["ok"] is True
    assert data["message"] == "Installed yt-dlp."


# ---------------------------------------------------------------------
# Editing a book that has no subtitles yet
# ---------------------------------------------------------------------


def test_edit_page_of_a_book_without_subtitles_can_save_metadata(
    app, app_context, english, client
):
    with patch.object(BookService, "youtube_title", return_value="No Subs Book"):
        _post_youtube(client, english, "none")
    book = BookRepository(db.session).find_by_title("No Subs Book", english.id)

    content = client.get(f"/book/edit/{book.id}").get_data(as_text=True)
    assert "No subtitles yet" in content

    resp = client.post(
        f"/book/edit/{book.id}",
        data={
            "title": "Renamed Book",
            "text": "",
            "split_by": "paragraphs",
            "threshold_page_tokens": "250",
            "source_uri": YOUTUBE_URL,
            "book_tags": "[]",
            "book_type": "youtube",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302, "metadata-only save succeeds"

    repo = BookRepository(db.session)
    assert repo.find(book.id).title == "Renamed Book"

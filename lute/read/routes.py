"""
/read endpoints.
"""

import gzip
import json
import math
import os
import uuid
from urllib.parse import quote
from flask import (
    Blueprint,
    current_app,
    flash,
    request,
    render_template,
    redirect,
    jsonify,
    Response,
    url_for,
)
from lute.read.service import Service
from lute.read.render.service import Service as RenderService
from lute.read import shadowing
from lute.read.render.grammar_analysis import is_thai_language
from lute.read.render.grammar_analysis_matcher import (
    release_idle_spacy_models,
    trim_arenas,
)
from lute.read.render.grammar_levels import filter_hidden_grammar
from lute.read.grammar_analysis_service import (
    analyze_text,
    book_grammar_text,
    clean_grammar_text,
    display_lang_for,
    text_hash,
)
from lute.read import grammar_precompute
from lute.read.forms import TextForm
from lute.read import bilibili_stream
from lute.i18n import t, current_language
from lute.dict import service as dict_service
from lute.dict import gloss_format
from lute.term.model import Repository
from lute.term.routes import handle_term_form, serialize_term_form_data
from lute.settings.current import current_settings
from lute.multiuser.context import current_scope_key, get_current_user
from lute.models.book import Text
from lute.models.language import Language
from lute.models.repositories import BookRepository, LanguageRepository
from lute.models.term import Term
from lute.book.service import (
    youtube_video_id,
    bilibili_embed_url,
    bilibili_video_id,
    bilibili_page,
    media_audio_url,
)
from lute.tts.routes import get_lang_code_for
from lute.read.reader_fonts import font_choices as reader_font_choices
from lute.book.series import series_neighbours, series_tag_for_book
from lute.book.types import subtitle_book_types
from lute.db import db

bp = Blueprint("read", __name__, url_prefix="/read")


@bp.before_request
def _release_idle_grammar_models():
    """
    Give back grammar-engine memory that has gone unused.

    A language's spaCy pipeline used to stay resident for the life of the
    process once the grammar panel had been opened for it (see
    grammar_analysis_matcher's lifetime note).  Freezing the language
    releases it at once; this hook covers the case where nothing was
    frozen -- reading Japanese for a week should not keep the English
    model loaded.  One timestamp comparison per request.

    The second call trims the malloc arenas.  Nothing was released, but
    every request thread has its own arena and they hold the pages a
    heavy analysis freed: measured on the production host, grammar-panel
    requests took RSS from 216 MB to 303 MB and it stayed there.  Also
    one timestamp comparison per request; the trim itself runs at most
    once every five minutes.
    """
    release_idle_spacy_models()
    trim_arenas()


def _furigana_script(lang):
    """
    The script flag handed to the furigana front-end: "thai" for Thai
    (every word gets a reading, the script shows no pronunciation of
    its own), "han" for the Han-script languages (only words bearing
    Han characters get one -- kana, hangul and Latin already show
    their own pronunciation).
    """
    return "thai" if is_thai_language(lang) else "han"


# Module-level cache for subtitle word HTML, keyed by (book id, srt_data).
# The tokenization of all cues (parser parse + term lookup + Jinja
# render per word) is expensive (10-20s for long videos).  The result
# is deterministic for a given set of cues + terms, so we compute it
# once and reuse it on subsequent page loads.  Each gunicorn worker
# has its own cache; that's fine — the first request per worker pays
# the cost, the rest are instant.
_yt_subtitle_words_cache = {}


# Whole-book grammar analyses, keyed by (user scope, book id, text identity,
# display language).  The database row (lute/read/grammar_precompute.py) is
# the durable copy; this is only the last-few-books shortcut in front of it.
# Keyed on the *text* rather than the book alone, so an edited page misses
# instead of serving a stale analysis, and the value is the engine's raw
# output -- the hidden-level filter is applied per request, so toggling a
# hidden level never recomputes.  Bounded, because a big library would
# otherwise grow it without limit; the oldest entry is dropped on overflow.
_book_grammar_cache = {}
_BOOK_GRAMMAR_CACHE_MAX = 8


def _remember_book_grammar(key, results):
    "Store one whole-book analysis, evicting the oldest entry on overflow."
    if len(_book_grammar_cache) >= _BOOK_GRAMMAR_CACHE_MAX:
        _book_grammar_cache.pop(next(iter(_book_grammar_cache)), None)
    _book_grammar_cache[key] = results


def _subtitle_cache_key(book_id, srt_data):
    "Cache key scoped per user: book ids differ between user dbs."
    return (current_scope_key(), book_id, srt_data)


def invalidate_yt_subtitle_cache(book_id=None):
    """Clear the subtitle word-HTML cache.

    Called after term status updates so the subtitle re-renders with
    fresh data-status-class values.  If book_id is given, only the
    current user's entry for that book is cleared; otherwise the
    entire cache is wiped.
    """
    if book_id is not None:
        scope = current_scope_key()
        for k in [
            k for k in _yt_subtitle_words_cache if k[0] == scope and k[1] == book_id
        ]:
            _yt_subtitle_words_cache.pop(k, None)
    else:
        _yt_subtitle_words_cache.clear()


def patch_yt_subtitle_caches_for_term(texts):
    """
    Re-render cues containing any of *texts* in every cached book.

    Called after a single-word term save.  Such a save doesn't change
    how texts tokenize, so patching the rendered HTML in place keeps
    every book's cache correct without the full-book re-tokenization
    (10-20s for long books) that invalidation would force on the next
    fetch.  Multiword terms still need invalidate_yt_subtitle_cache().
    """
    needles = [(t or "").replace("\u200b", "").strip().lower() for t in (texts or [])]
    needles = [n for n in needles if n]
    if not needles:
        return
    br = BookRepository(db.session)
    scope = current_scope_key()
    for entry_scope, book_id, srt_data in list(_yt_subtitle_words_cache.keys()):
        if entry_scope != scope:
            # Another user's cached book: not visible from this db.
            continue
        haystack = (srt_data or "").lower()
        if not any(n in haystack for n in needles):
            continue
        book = br.find(book_id)
        if book is None:
            continue
        cues = list(book.cues)
        indices = []
        for n in needles:
            indices.extend(_cue_indices_matching_term(cues, n))
        _rerender_subtitle_cues(book, indices)


def _fmt_seconds(secs):
    "Format seconds as m:ss or h:mm:ss."
    secs = max(0, int(round(secs or 0)))
    h = secs // 3600
    m = (secs % 3600) // 60
    s = secs % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


# Subtitle books: their reading text comes from SRT cues.  From the
# single book-type registry (lute.book.types).
_SUBTITLE_BOOK_TYPES = subtitle_book_types()


def _render_cue_chunks(cues, lang):
    """
    Tokenize the given cues and render each cue's word spans.

    The cue texts are joined by newlines, so tokenizing the joined text
    and splitting on the end-of-paragraph sentinel (¶) yields one chunk
    per cue.  Returns (rendered, statuses): a list of HTML strings
    aligned with `cues`, plus the term statuses baked into them (used to
    detect a stale cache entry, see _subtitle_cache_is_fresh).
    """
    render_service = RenderService(db.session)
    # Internal newlines in a single cue are replaced with a space so
    # each cue maps to exactly one paragraph (and therefore one chunk).
    join_text = "\n".join((c.get("text") or "").replace("\n", " ") for c in cues)
    textitems = render_service.get_textitems(join_text, lang)

    # Save new status-0 terms created during subtitle tokenization.
    # Without this, every page load re-creates (and re-parses readings
    # for) the same terms, and subtitle words lack data-wid attributes
    # (causing the NaN/edit_term bug).
    _save_new_subtitle_terms(textitems)

    chunks = []
    curr = []
    for ti in textitems:
        if ti.text == "¶":
            if curr:
                chunks.append(curr)
                curr = []
        else:
            curr.append(ti)
    if curr:
        chunks.append(curr)

    rendered = []
    # Render from the Jinja environment directly: render_template() runs
    # the app-wide context processor (backup settings, Language scan,
    # theme css read+hash) on every call.  Per-word calls made a 40-cue
    # subtitle window cost thousands of queries instead of a few ms.
    textitem_template = current_app.jinja_env.get_template("read/textitem.html")
    for i, chunk in enumerate(chunks):
        snum = i + 1
        parts = []
        for ti in chunk:
            ti.sentence_number = snum
            parts.append(textitem_template.render(item=ti))
        rendered.append("".join(parts))
    # Pad/truncate so the list aligns with the cues.
    while len(rendered) < len(cues):
        rendered.append("")
    statuses = {
        ti.wo_id: ti.wo_status
        for chunk in chunks
        for ti in chunk
        if ti.wo_id is not None
    }
    return rendered[: len(cues)], statuses


def _subtitle_words_html(book):
    """
    Render word-by-word HTML for each subtitle cue, so the scrolling
    subtitle line can reuse the exact reading-page tokenization and
    click behavior.  Returns a list of HTML strings aligned with
    book.cues.

    Results are cached per book, keyed by (book id, srt_data) so that
    subtitle changes produce a fresh render (see
    _yt_subtitle_words_cache).
    """
    if (book.book_type or "") not in _SUBTITLE_BOOK_TYPES:
        return []
    cache_key = _subtitle_cache_key(book.id, book.srt_data)
    cached = _yt_subtitle_words_cache.get(cache_key)
    if cached is not None and _subtitle_cache_is_fresh(cached):
        return cached["html"]
    cues = list(book.cues)
    if not cues:
        return []
    rendered, statuses = _render_cue_chunks(cues, book.language)
    _yt_subtitle_words_cache[cache_key] = {"html": rendered, "statuses": statuses}
    return rendered


def _subtitle_words_window(book, start, end):
    """
    Word HTML for cues [start, end] only, as (total, {index: html}).

    Served from the full-book cache when one exists; otherwise just this
    range is tokenized.  Tokenizing a whole book's subtitles (a long
    video is tens of thousands of words) takes tens of seconds and holds
    a request thread the whole time -- far too long to make the first
    subtitle line wait for, and enough to stall the app on its own.
    """
    if (book.book_type or "") not in _SUBTITLE_BOOK_TYPES:
        return 0, {}
    cues = list(book.cues)
    total = len(cues)
    if total == 0:
        return 0, {}
    start = max(0, min(start, total - 1))
    end = max(start, min(end, total - 1))

    cache_key = _subtitle_cache_key(book.id, book.srt_data)
    cached = _yt_subtitle_words_cache.get(cache_key)
    if cached is not None and _subtitle_cache_is_fresh(cached):
        html = cached["html"]
        return total, {str(i): html[i] for i in range(start, end + 1)}

    rendered, _statuses = _render_cue_chunks(cues[start : end + 1], book.language)
    return total, {str(start + i): h for i, h in enumerate(rendered)}


def _save_new_subtitle_terms(textitems):
    "Save status-0 terms created while tokenizing subtitle text."
    Service(db.session).save_new_textitem_terms(textitems)


def _cue_indices_matching_term(cues, term_text):
    """
    Indices of cues whose text contains term_text (case-insensitive).

    Multiword term text carries zero-width spaces between tokens, which
    the raw cue text never has, so they are stripped before matching.
    Over-matching (a cue containing a longer word) is harmless: those
    cues simply get re-rendered to identical HTML.
    """
    ZWS = "\u200b"
    needle = (term_text or "").replace(ZWS, "").strip().lower()
    if not needle:
        return []
    return [i for i, c in enumerate(cues) if needle in (c.get("text") or "").lower()]


def _rerender_subtitle_cues(book, indices):
    """
    Re-render the given cue indices and patch the cached entry in place,
    so a term save only re-tokenizes the affected cues instead of the
    whole book.  Returns {cue_index: html}.

    If no cached entry exists for the book yet, the cues are still
    rendered fresh but the cache is left untouched -- writing a partial
    list would corrupt the full-render path, which expects html aligned
    with every cue.
    """
    cues = list(book.cues)
    valid = sorted({i for i in indices if 0 <= i < len(cues)})
    if not valid:
        return {}
    lang = book.language
    render_service = RenderService(db.session)
    # One indexer reused across every cue being re-rendered, instead of
    # a fresh multiword-table query per cue.
    mw = render_service.get_multiword_indexer(lang)
    cache_key = _subtitle_cache_key(book.id, book.srt_data)
    cached = _yt_subtitle_words_cache.get(cache_key)
    # Direct Jinja render (not render_template) avoids the app-wide
    # context processor's DB queries and disk reads per token.
    textitem_template = current_app.jinja_env.get_template("read/textitem.html")
    result = {}
    for i in valid:
        cue_text = (cues[i].get("text") or "").replace("\n", " ")
        textitems = render_service.get_textitems(cue_text, lang, mw)
        _save_new_subtitle_terms(textitems)
        parts = []
        for ti in textitems:
            if ti.text == "¶":
                continue
            ti.sentence_number = i + 1
            parts.append(textitem_template.render(item=ti))
        html = "".join(parts)
        result[i] = html
        if cached is not None:
            cached["html"][i] = html
            for ti in textitems:
                if ti.wo_id is not None:
                    cached["statuses"][ti.wo_id] = ti.wo_status
    return result


def _subtitle_cache_is_fresh(entry):
    """True if the cached subtitle HTML still matches current term statuses.

    ``_yt_subtitle_words_cache`` is an in-memory per-gunicorn-worker dict.
    A status update only clears the cache of the worker that handled the
    POST, so other workers can keep serving stale ``data-status-class``
    values even after a full page reload.  Rather than relying on the
    in-memory invalidation to reach every worker, this re-reads the
    current statuses of the rendered word ids from the shared database and
    returns False (forcing a rebuild) when any of them differ from what
    was baked into the cached HTML.
    """
    statuses = entry["statuses"]
    if not statuses:
        return True
    wids = list(statuses.keys())
    rows = db.session.query(Term.id, Term.status).filter(Term.id.in_(wids)).all()
    current = dict(rows)
    return all(current.get(wid) == status for wid, status in statuses.items())


def _sync_media_page_text_to_cues(book, pagenum, original_text, new_text):
    """
    Propagate an edited page's text back into the subtitle cue texts.

    For media books (youtube / bilibili / mp3) the reading text is derived
    from the subtitle cues: each page is a contiguous run of cue lines, and
    the player's subtitles are rendered from ``book.cues`` (stored in
    ``book.srt_data``).  ``edit_page`` only updates the page's Text record,
    so without this the player would keep showing the old subtitle text.

    The page is *anchored to its own position* in the cue line stream -- the
    cumulative line count of the pages before it -- and its lines are
    written to exactly those cues.  Anchoring matters.  Locating the page by
    best content match *anywhere* in the book is ambiguous: a page whose
    text has drifted by one line (e.g. two lines were merged, so the page
    has one line fewer than the cues it covers) matches a neighbouring run
    of cues much better than its own, and writing the page there silently
    shifts/duplicates whole subtitles.  Subtitle sync for book 270 was
    destroyed exactly that way.

    Only the clean single-line-per-cue case is handled.  When anything
    doesn't line up (a line was added/removed/merged, multi-line cues, or
    the page text has drifted from the cues) the cues are left untouched
    and the caller is told, rather than guessing and corrupting them.

    Returns "updated" (srt_data written), "unchanged" (nothing to do), or
    "mismatch" (page text and cues don't line up; cues left alone).
    """
    if (book.book_type or "") not in _SUBTITLE_BOOK_TYPES:
        return "unchanged"
    cues = list(book.cues)
    if not cues:
        return "unchanged"

    def _norm(s):
        # The page text may carry CRLF/CR line endings (or stray \r) while
        # cue texts split on "\n" only, so normalize before comparing.
        return (s or "").replace("\r", "")

    orig_lines = [_norm(x) for x in (original_text or "").split("\n")]
    new_lines = [_norm(x) for x in (new_text or "").split("\n")]
    if not orig_lines or not new_lines:
        return "unchanged"

    # The full cue line stream is exactly how book.text is built
    # ("\n".join(cue text)).  Each line maps back to its owning cue, so
    # cues that themselves contain internal newlines stay aligned.
    full_lines = []
    line_to_cue = []
    for idx, cue in enumerate(cues):
        segs = _norm(cue.get("text") or "").split("\n")
        full_lines.extend(segs)
        line_to_cue.extend([idx] * len(segs))

    n = len(orig_lines)
    # A changed line count means the page no longer maps one line per cue
    # (a line was added, removed, merged or split); don't guess.
    if len(new_lines) != n:
        return "mismatch"

    # The page's first line sits at the cumulative line count of the pages
    # before it: pages are contiguous runs of "\n".join(cue text).
    anchor = 0
    for t in book.texts:
        if t.order < pagenum:
            anchor += len(_norm(t.text).split("\n"))
    if anchor + n > len(full_lines):
        return "mismatch"

    covered = line_to_cue[anchor : anchor + n]
    cue_start = covered[0]
    # Only handle the clean single-line-cue case (the norm for subtitles),
    # where the covered cues are exactly one cue per line.
    if covered != list(range(cue_start, cue_start + n)):
        return "mismatch"

    # The page text must still agree with the cues it claims to cover: a
    # couple of drifted lines are tolerated (users fix lines out of band),
    # but a wholesale mismatch means the text and the subtitles have already
    # drifted apart, and writing here would corrupt the cues.
    score = sum(1 for k in range(n) if full_lines[anchor + k] == orig_lines[k])
    if score < n - 2:
        return "mismatch"

    changed = False
    for offset, line in enumerate(new_lines):
        k = cue_start + offset
        if cues[k]["text"] != line:
            cues[k]["text"] = line
            changed = True
    if not changed:
        return "unchanged"

    book.srt_data = json.dumps(cues, ensure_ascii=False)
    invalidate_yt_subtitle_cache(book.id)
    return "updated"


def _cue_line_index(book):
    """
    Absolute cue index of each line of a media book's text.

    A media book's text is its cue texts joined by newlines (see
    lute/book/service.py parse_subtitle_content), so a multi-line cue
    contributes one entry per line.
    """
    line_to_cue = []
    for idx, cue in enumerate(book.cues):
        segs = (cue.get("text") or "").replace("\r", "").split("\n")
        line_to_cue.extend([idx] * len(segs))
    return line_to_cue


def _lines_before_page(book, pagenum):
    "Number of text lines in the pages before pagenum."
    total = 0
    for t in book.texts:
        if t.order < pagenum:
            total += len((t.text or "").replace("\r", "").split("\n"))
    return total


def _page_cue_span(book, pagenum, line_count):
    """
    Absolute cue indices covered by a media book page's lines, or None
    when the page and the cues don't line up.

    Same positional anchoring as _sync_media_page_text_to_cues: the
    page's first line sits at the cumulative line count of the pages
    before it, and only the clean one-line-per-cue case is handled (a
    page whose lines straddle a multi-line cue has no contiguous cue
    span, so the timing panel is not offered for it).
    """
    if (book.book_type or "") not in _SUBTITLE_BOOK_TYPES:
        return None
    cues = list(book.cues)
    if not cues or not line_count:
        return None

    line_to_cue = _cue_line_index(book)
    anchor = _lines_before_page(book, pagenum)
    if anchor + line_count > len(line_to_cue):
        return None
    covered = line_to_cue[anchor : anchor + line_count]
    if covered != list(range(covered[0], covered[0] + line_count)):
        return None
    return covered


def _page_cue_line_map(book, pagenum):
    """
    Cue index of each line of a media book page, or [] when the page and
    the cues don't line up.

    The reading page underlines the line the player is on, and it shows
    one line per paragraph, so this is the page's slice of the cue
    lines.  Unlike _page_cue_span, which the timing panel needs one cue
    per line for, a multi-line cue is fine here -- its lines share the
    cue's index.  Empty for books without cues, and for pages whose
    lines no longer match the cues (the page text can be hand-edited).
    """
    if (book.book_type or "") not in _SUBTITLE_BOOK_TYPES:
        return []
    cues = list(book.cues)
    text = next((t for t in book.texts if t.order == pagenum), None)
    if not cues or text is None:
        return []
    line_count = len((text.text or "").replace("\r", "").split("\n"))
    line_to_cue = _cue_line_index(book)
    anchor = _lines_before_page(book, pagenum)
    if not line_count or anchor + line_count > len(line_to_cue):
        return []
    return line_to_cue[anchor : anchor + line_count]


def _cue_page_starts(book):
    """
    First cue index of every page, in page order, or [] when the pages
    and the cues don't line up.

    The reading page follows the playhead from page to page -- when the
    player moves past the cues a page holds, the reader turns to the page
    that holds them (read/index.html LuteReaderFollow).  That needs the
    inverse of _page_cue_line_map: one number per page instead of one per
    line.  Same positional anchoring: pages are contiguous runs of the
    cues' texts joined by newlines, so page p's first line is the
    cumulative line count of the pages before it.

    Page numbers must run 1..N with no hole (a deleted page leaves one),
    and the cue lines must still cover them; otherwise this returns [] and
    the reader simply doesn't follow.  Not following beats turning to the
    wrong page, and the page text can be edited out of step with the cues.
    """
    if (book.book_type or "") not in _SUBTITLE_BOOK_TYPES:
        return []
    if not list(book.cues):
        return []
    line_to_cue = _cue_line_index(book)
    if not line_to_cue:
        return []

    lines_by_page = {}
    for t in book.texts:
        lines_by_page[t.order] = len((t.text or "").replace("\r", "").split("\n"))
    page_count = len(lines_by_page)
    if page_count == 0 or set(lines_by_page) != set(range(1, page_count + 1)):
        return []

    starts = []
    line = 0
    for pagenum in range(1, page_count + 1):
        # Same rule as _page_cue_line_map, applied to every page: a page
        # whose lines run past the cues means the text and the cues have
        # drifted, which shifts every later page's start.  No map at all
        # is safer than a map that lands the reader a page off.
        if line + lines_by_page[pagenum] > len(line_to_cue):
            return []
        starts.append(line_to_cue[line])
        line += lines_by_page[pagenum]
    return starts


def _parse_cue_data(raw):
    """
    Parse the timing panel's submitted cue JSON (a list of
    {i, start, end, text} objects); None when absent or invalid, which
    falls back to the legacy plain-text sync.
    """
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    items = [d for d in data if isinstance(d, dict)]
    return items or None


def _apply_media_page_cue_data(book, pagenum, new_text, cue_data):
    """
    Write the timing panel's structured cue edits (text + start/end) back
    into book.cues, keyed by absolute cue index.

    Same anchoring rules as _sync_media_page_text_to_cues: the page must
    still be a contiguous one-line-per-cue run, or nothing is written and
    the caller flashes the mismatch warning.  The text-drift tolerance
    check is deliberately not applied: the panel is populated from the
    cues themselves, so its values stay authoritative even when the page
    text has drifted from them.

    Returns "updated", "unchanged", or "mismatch" (same meanings as
    _sync_media_page_text_to_cues).
    """
    new_lines = (new_text or "").replace("\r", "").split("\n")
    span = _page_cue_span(book, pagenum, len(new_lines))
    if span is None:
        return "mismatch"
    allowed = set(span)
    cues = list(book.cues)
    changed = False
    for item in cue_data:
        try:
            i = int(item["i"])
            if i not in allowed:
                continue
            start = float(item["start"])
            end = float(item["end"])
            txt = str(item.get("text") or "")
        except (KeyError, TypeError, ValueError):
            continue
        if not (
            math.isfinite(start) and math.isfinite(end) and start >= 0 and end >= 0
        ):
            continue
        cue = cues[i]
        if cue.get("start") != start:
            cue["start"] = start
            changed = True
        if cue.get("end") != end:
            cue["end"] = end
            changed = True
        if cue.get("text") != txt:
            cue["text"] = txt
            changed = True
    if not changed:
        return "unchanged"
    book.srt_data = json.dumps(cues, ensure_ascii=False)
    invalidate_yt_subtitle_cache(book.id)
    return "updated"


def _term_dicts_for(lang):
    """
    The reading page's dictionary tabs: the language's own dictionaries
    in their sort order.  'localdict' rows come out of
    Language.active_dict_uris already converted -- a URL on this server,
    the dictionary's own name for the tab, skipped when the pool file is
    no longer installed (see lute/models/language.py).
    """
    return list(LanguageRepository(db.session).all_dictionaries()[lang.id]["term"])


def _reading_for(langid, text):
    """
    The stored reading for a term, or None.

    The dictionary strip hands over the term's text, and the reading is
    only needed so that a kanji spelling can find a kana-keyed entry.
    Repository.find tokenizes and lowercases the text exactly the way the
    reader does, and -- unlike find_or_new -- never creates a term.
    """
    term = Repository(db.session).find(langid, text)
    return term.romanization if term is not None else None


def _sentence_dicts_for(lang):
    """
    Sentence-mode tabs for one language, in the language's own
    dictionary order.  The AI tab is an ordinary 'AI' dictionary row
    (see Language.active_dict_uris): it only appears when the row exists
    and the language's "AI sentence translation" switch is on, and its
    position in the list is the tab's position.
    """
    return list(lang.sentence_dict_uris)


def _render_book_page(book, pagenum, track_page_open=True):
    """
    Render a particular book page.
    """
    if not book.texts:
        flash(
            f"Book {book.title} has no pages (possibly the parser failed "
            f"to split text at creation time)."
        )
        return redirect("/", 302)

    lang = book.language
    show_highlights = current_settings()["show_highlights"]
    term_dicts = _term_dicts_for(lang)

    book_type = book.book_type or ""
    yt_video_id = None
    if book_type == "youtube":
        yt_video_id = youtube_video_id(book.source_uri)
    bilibili_url = None
    bvid = None
    bilibili_page_num = 1
    if book_type == "bilibili":
        bilibili_url = bilibili_embed_url(book.source_uri)
        bvid, _aid = bilibili_video_id(book.source_uri)
        bilibili_page_num = bilibili_page(book.source_uri)
    srt_cues = []
    if book_type in _SUBTITLE_BOOK_TYPES:
        srt_cues = list(book.cues)
        for c in srt_cues:
            c["start_str"] = _fmt_seconds(c.get("start", 0))
            c["end_str"] = _fmt_seconds(c.get("end", 0))
        # Subtitle word HTML is loaded lazily via AJAX
        # (/read/youtube_subtitle_words/<id>) to avoid blocking the
        # initial page render — tokenizing all cues can take 10-20s
        # for long videos.

    # Books with a media file -- mp3-type books, legacy text books with
    # an audio file, and online "video" books -- play through the unified
    # media player.  Locally-stored files stream via /useraudio/stream;
    # a "video" book whose media was not downloaded (< 20 MB rule) plays
    # directly from its remote media_url.
    #
    # The stream URL is versioned with the file's mtime so the browser
    # can cache the audio (private, max-age) without ever serving a
    # stale file: replacing the audio changes its mtime, which changes
    # the URL, which bypasses the old cache entry.
    def _versioned_audio_url():
        fname = os.path.join(current_app.env_config.useraudiopath, book.audio_filename)
        try:
            version = int(os.stat(fname).st_mtime)
        except OSError:
            version = 0
        return f"/useraudio/stream/{book.id}?v={version}"

    mp3_audio_url = None
    if book_type == "video":
        if book.audio_filename:
            mp3_audio_url = _versioned_audio_url()
        elif book.media_url:
            mp3_audio_url = book.media_url
    elif book.audio_filename and book_type in ("mp3", "netease", ""):
        mp3_audio_url = _versioned_audio_url()

    # The unified player backend: youtube = iframe, video = HTML5 video,
    # audio = HTML5 audio.  Bilibili books use their own template.
    media_backend = (
        "youtube"
        if book_type == "youtube"
        else ("video" if book_type == "video" else "audio")
    )

    # The reading pane's font picker is per language: what counts as a
    # serif face differs by script (see read/reader_fonts.py).
    lang_code = get_lang_code_for(lang)

    # The volumes on either side of this one in its book set: the reader's
    # arrows run on into them at either end of the book (read/index.html,
    # navigateNext / navigatePrev).
    series = series_neighbours(db.session, book)

    return render_template(
        "read/index.html",
        hide_top_menu=True,
        is_rtl=lang.right_to_left,
        html_title=book.title,
        book=book,
        series_tag=series_tag_for_book(db.session, book),
        series_prev=series["prev"],
        series_next=series["next"],
        sentence_dict_uris=_sentence_dicts_for(lang),
        ai_grammar_enabled=(getattr(lang, "ai_grammar_analysis", True) is not False),
        page_num=pagenum,
        page_count=book.page_count,
        show_highlights=show_highlights,
        lang_id=lang.id,
        lang_code=lang_code,
        reader_fonts=reader_font_choices(lang_code),
        show_furigana=bool(lang.show_furigana) and shadowing.supports_readings(lang),
        furigana_script=_furigana_script(lang),
        translate_target_lang=(lang.translate_target_lang or ""),
        term_translation_source=(lang.term_translation_source or "online"),
        track_page_open=track_page_open,
        term_dicts=term_dicts,
        book_type=book_type,
        youtube_video_id=yt_video_id,
        bilibili_url=bilibili_url,
        bilibili_bvid=bvid,
        bilibili_page_num=bilibili_page_num,
        mp3_audio_url=mp3_audio_url,
        media_backend=media_backend,
        srt_cues=srt_cues,
        srt_cues_json=book.srt_data or "[]",
        srt_words_json="[]",
        # First cue index of every page -- the reader follows the playhead
        # across pages with it (LuteReaderFollow).  Empty when the pages
        # and the cues don't line up, which switches the follow off.
        cue_page_starts=_cue_page_starts(book),
        # For books that previously used the removed legacy audio player
        # the position was stored in audio_current_pos; fall back to it so
        # the unified player resumes from the same place.
        video_current_pos=book.video_current_pos or book.audio_current_pos or 0,
    )


def _find_book(bookid):
    "Find book from db."
    br = BookRepository(db.session)
    return br.find(bookid)


@bp.route("/<int:bookid>", methods=["GET"])
def read(bookid):
    """
    Read a book, opening to its current page.

    This is called from the book listing, on Lute index.
    """
    book = _find_book(bookid)
    if book is None:
        flash(t("No book matching id") + f" {bookid}")
        return redirect("/", 302)

    page_num = 1
    if not book.texts:
        flash(
            f"Book {book.title} has no pages (possibly the parser failed to split text)."
        )
        return redirect("/", 302)

    text = book.texts[0]
    if book.current_tx_id:
        text = db.session.get(Text, book.current_tx_id)
        if text is None or text.bk_id != book.id:
            # Stored current_tx_id points to a non-existent / wrong Text
            # (e.g. pages were regenerated with a different parser).
            # Fall back to the first page.
            text = book.texts[0]
        page_num = text.order

    return _render_book_page(book, page_num)


@bp.route("/<int:bookid>/page/<int:pagenum>", methods=["GET"])
def read_page(bookid, pagenum):
    """
    Read a particular page of a book.
    """
    book = _find_book(bookid)
    if book is None:
        flash(t("No book matching id") + f" {bookid}")
        return redirect("/", 302)

    pagenum = book.page_in_range(pagenum)
    return _render_book_page(book, pagenum)


@bp.route("/<int:bookid>/peek/<int:pagenum>", methods=["GET"])
def peek_page(bookid, pagenum):
    """
    Peek at a page; i.e. render it, but don't set the current text or start date.
    """
    book = _find_book(bookid)
    if book is None:
        flash(t("No book matching id") + f" {bookid}")
        return redirect("/", 302)

    pagenum = book.page_in_range(pagenum)
    return _render_book_page(book, pagenum, track_page_open=False)


@bp.route("/page_done", methods=["post"])
def page_done():
    "Handle POST when page is done."
    data = request.json
    bookid = int(data.get("bookid"))
    pagenum = int(data.get("pagenum"))
    restknown = data.get("restknown")
    allpages = bool(data.get("allpages", False))

    service = Service(db.session)
    service.mark_page_read(bookid, pagenum, restknown, allpages)
    return jsonify("ok")


@bp.route("/screen_done", methods=["post"])
def screen_done():
    "Handle POST when a reading sub-screen is finished."
    data = request.json
    bookid = int(data.get("bookid"))
    wordids = data.get("wordids") or []

    br = BookRepository(db.session)
    book = br.find(bookid)

    service = Service(db.session)
    count = service.set_terms_to_known(wordids, book)
    return jsonify({"updated": count})


@bp.route("/delete_page/<int:bookid>/<int:pagenum>", methods=["GET"])
def delete_page(bookid, pagenum):
    """
    Delete page.
    """
    book = _find_book(bookid)
    if book is None:
        flash(t("No book matching id") + f" {bookid}")
        return redirect("/", 302)

    if len(book.texts) == 1:
        flash(t("Cannot delete only page in book."))
    else:
        book.remove_page(pagenum)
        db.session.add(book)
        db.session.commit()

    url = f"/read/{bookid}/page/{pagenum}"
    return redirect(url, 302)


@bp.route("/new_page/<int:bookid>/<position>/<int:pagenum>", methods=["GET", "POST"])
def new_page(bookid, position, pagenum):
    "Create a new page."
    form = TextForm()
    book = _find_book(bookid)

    if form.validate_on_submit():
        t = None
        if position == "before":
            t = book.add_page_before(pagenum)
        else:
            t = book.add_page_after(pagenum)
        t.book = book
        t.text = form.text.data
        db.session.add(book)
        db.session.commit()

        book.current_tx_id = t.id
        db.session.add(book)
        db.session.commit()

        return redirect(f"/read/{book.id}", 302)

    text_dir = "rtl" if book.language.right_to_left else "ltr"
    # page_edit_form.html renders the lyrics-timing panel state, and
    # `{{ page_cues | tojson }}` raises on an undefined variable -- passing
    # nothing here made every "add page" 500.  A page that is being created is
    # empty, so it has no cues and no timing panel.
    return render_template(
        "read/page_edit_form.html",
        hide_top_menu=True,
        form=form,
        text_dir=text_dir,
        page_cues=[],
        cue_audio_url=None,
    )


@bp.route("/save_player_data", methods=["post"])
def save_player_data():
    """Save current player position, bookmarks.  Called on a loop by the player.

    A player can outlive its book -- the reader deletes it, or a stale tab
    keeps posting -- and the position is then not ours to keep.  Answer 404
    rather than raising: the save is fire-and-forget on the client, so the
    status only matters to the log.
    """
    data = request.json
    book = _find_book(int(data.get("bookid")))
    if book is None:
        return jsonify("no such book"), 404
    book.audio_current_pos = float(data.get("position"))
    book.audio_bookmarks = data.get("bookmarks")
    db.session.add(book)
    db.session.commit()
    return jsonify("ok")


@bp.route("/save_youtube_player_data", methods=["post"])
def save_youtube_player_data():
    """Save current YouTube video position.  Called on a loop by the player.

    The shared media engine posts here for every backend it drives, audio
    included, so a deleted book reached this with `book` None and raised
    AttributeError on every save the open player made.  See save_player_data.
    """
    data = request.json
    book = _find_book(int(data.get("bookid")))
    if book is None:
        return jsonify("no such book"), 404
    book.video_current_pos = float(data.get("position", 0))
    db.session.add(book)
    db.session.commit()
    return jsonify("ok")


@bp.route("/bilibili/stream/mpd/<bvid>", methods=["GET"])
def bilibili_mpd(bvid):
    """Return the on-demand DASH manifest for a Bilibili video.

    The manifest's BaseURLs point at our own proxy endpoints so the
    browser never talks to Bilibili directly (which would be blocked by
    CORS / anti-leeching).  ``page`` selects a multi-part video page.

    Every video rendition Bilibili offers gets a Representation, each
    with its own proxy URL carrying a ``q`` index.  The player therefore
    holds all the qualities at once and can switch between them from its
    settings menu; the cheapest one is listed first and is what the
    player starts on, since the stream is relayed over a narrow egress.
    """
    page = request.args.get("page", 1, type=int)
    try:
        info = bilibili_stream.stream_info(bvid, page)
    except bilibili_stream.BilibiliStreamError as e:
        # 502: the upstream (Bilibili) is the one failing here, not this
        # app.  Returning JSON matters -- the DASH player parses the body,
        # and an unhandled exception used to surface as an HTML 500 page.
        return jsonify({"error": str(e)}), 502
    video_proxies = [
        url_for("read.bilibili_proxy", bvid=bvid, stream_type="video", page=page, q=i)
        for i in range(len(info.get("videos") or [info["video"]]))
    ]
    audio_proxy = url_for(
        "read.bilibili_proxy", bvid=bvid, stream_type="audio", page=page
    )
    mpd = bilibili_stream.build_mpd(info, video_proxies, audio_proxy)
    return Response(mpd, mimetype="application/dash+xml")


@bp.route("/bilibili/stream/proxy/<bvid>/<stream_type>", methods=["GET"])
def bilibili_proxy(bvid, stream_type):
    """Proxy a range request for a Bilibili DASH segment to the CDN.

    ``stream_type`` is "video" or "audio"; for video, ``q`` picks which
    rendition to relay (0 is the cheapest, matching the manifest order).
    Adds the Referer / UA headers the CDN requires and relays the byte
    range the player asked for.
    """
    if stream_type not in ("video", "audio"):
        return jsonify({"error": "invalid stream type"}), 400
    page = request.args.get("page", 1, type=int)
    quality = request.args.get("q", 0, type=int)
    range_header = request.headers.get("Range")
    try:
        info = bilibili_stream.stream_info(bvid, page)
    except bilibili_stream.BilibiliStreamError as e:
        return jsonify({"error": str(e)}), 502
    if stream_type == "video":
        # ``videos`` is the full rendition list; info built before that
        # existed (or by a caller that only ever picks one) carries just
        # ``video``, and then there is nothing to index into.
        renditions = info.get("videos")
        if renditions:
            if quality < 0 or quality >= len(renditions):
                return jsonify({"error": "invalid video quality"}), 400
            stream = renditions[quality]
        else:
            stream = info["video"]
    else:
        stream = info["audio"]
    try:
        status, headers, content = bilibili_stream.proxy_stream(
            stream["baseUrl"], range_header
        )
    except bilibili_stream.BilibiliStreamError as e:
        return jsonify({"error": str(e)}), 502
    return Response(content, status=status, headers=headers)


def _gzip_if_accepted(resp):
    """
    gzip the response body when the client advertises support.

    The full-book subtitle word JSON can run to several MB of highly
    repetitive HTML; gzipping it cuts the transfer to a fraction, which
    matters when the server's uplink also carries the audio stream.
    Only applied to this JSON endpoint -- never to the audio/video
    streams, which are already-compressed media.
    """
    accept = request.headers.get("Accept-Encoding", "")
    encodings = [e.strip().split(";")[0].lower() for e in accept.split(",")]
    if "gzip" not in encodings or resp.headers.get("Content-Encoding"):
        return resp
    body = gzip.compress(resp.get_data(), compresslevel=5)
    resp.set_data(body)
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Content-Length"] = str(len(body))
    resp.headers["Vary"] = "Accept-Encoding"
    return resp


@bp.route("/youtube_subtitle_words/<int:bookid>", methods=["GET"])
def youtube_subtitle_words(bookid):
    """Return tokenized word HTML for every subtitle cue as JSON.

    Called lazily by the YouTube player after the page loads, so the
    expensive tokenization doesn't block the initial render.
    Results are cached per book (see _yt_subtitle_words_cache).

    With ``?term=<text>`` (or ``?cue=<index>``) only the affected cues
    are re-rendered and the cached entry is patched in place; the
    response is then {"cues": {cue_index: html}, "patched": bool}
    instead of a full list.

    With ``?from=<i>&to=<j>`` only that inclusive cue range is returned,
    as {"total": n, "cues": {index: html}}: the full-book payload is
    several MB of HTML, which is far too much to parse up front on a
    slow device, so the player fetches a window around the play position
    and fills the rest in as playback moves.  This keeps term saves cheap: no full-book
    re-tokenization and no multi-megabyte payload while the audio is
    playing.  ``patched`` is false when no cached entry existed, telling
    the player its WORDS copy may be wholly out of sync (e.g. after the
    invalidation from a multiword-term save) and it should do a full
    refresh once the media is paused.
    """
    book = _find_book(bookid)
    term_text = request.args.get("term")
    cue_arg = request.args.get("cue")
    from_arg = request.args.get("from")
    to_arg = request.args.get("to")
    if book is not None and (from_arg is not None or to_arg is not None):
        # Windowed fetch: the player asks only for the cues around the
        # play position and fills the rest in as playback moves.  When no
        # full-book render is cached, only this range is tokenized --
        # doing the whole book up front can take tens of seconds.
        start = int(from_arg) if (from_arg or "").isdigit() else 0
        end = int(to_arg) if (to_arg or "").isdigit() else 0
        total, cues_html = _subtitle_words_window(book, start, end)
        resp = jsonify({"total": total, "cues": cues_html})
    elif book is not None and (term_text is not None or cue_arg is not None):
        cues = list(book.cues)
        if term_text is not None:
            indices = _cue_indices_matching_term(cues, term_text)
        elif cue_arg.isdigit():
            indices = [int(cue_arg)]
        else:
            indices = []
        patched = (
            _subtitle_cache_key(book.id, book.srt_data) in _yt_subtitle_words_cache
        )
        result = _rerender_subtitle_cues(book, indices)
        resp = jsonify(
            {
                "cues": {str(i): h for i, h in result.items()},
                "patched": patched,
            }
        )
    elif book is None:
        resp = jsonify([])
    else:
        words = _subtitle_words_html(book)
        resp = jsonify(words)

    # This JSON carries per-user term statuses that change on every status
    # update.  It is not text/html, so the app-wide no-store hook skips it,
    # and an origin/Cloudflare default (max-age) would otherwise cache it
    # for hours -- causing stale subtitle colors that a soft refresh can't
    # clear.  Force no-store so browser + CDN always re-fetch fresh data.
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return _gzip_if_accepted(resp)


def _render_page_content(paragraphs, page_cue_map):
    """
    Render the reading-text fragment with only what it needs.

    render_template() runs the app-wide context processor, which queries
    the backup settings, scans the Language table, and reads + hashes the
    theme css.  page_content.html (and the textitem.html it includes) uses
    none of those, and the reader renders one fragment per page turn, so
    render the template from the Jinja environment directly and skip those
    queries and the disk read.
    """
    template = current_app.jinja_env.get_template("read/page_content.html")
    return template.render(paragraphs=paragraphs, page_cue_map=page_cue_map)


@bp.route("/start_reading/<int:bookid>/<int:pagenum>", methods=["GET"])
def start_reading(bookid, pagenum):
    "Called by ajax.  Update the text.start_date, and render page."
    book = _find_book(bookid)
    if book is None:
        flash(t("No book matching id") + f" {bookid}")
        return redirect("/", 302)
    service = Service(db.session)
    if (book.book_type or "") == "manga":
        ctx = service.manga_page_context(book, pagenum, True)
        if ctx is None:
            return _render_page_content([], [])
        return render_template("read/manga_page.html", **ctx)
    if (book.book_type or "") == "pdf":
        ctx = service.pdf_page_context(book, pagenum, True)
        if ctx is None:
            return _render_page_content([], [])
        return render_template("read/pdf_page.html", **ctx)
    if (book.book_type or "") == "epub":
        ctx = service.epub_page_context(book, pagenum, True)
        if ctx is None:
            return _render_page_content([], [])
        return render_template("read/epub_page.html", **ctx)
    paragraphs = service.start_reading(book, pagenum)
    _queue_ai_prefetch(book, paragraphs)
    return _render_page_content(paragraphs, _page_cue_line_map(book, pagenum))


def _queue_ai_prefetch(book, paragraphs):
    """
    Warm the first few sentences of the page for the AI panel.

    Best-effort and fire-and-forget: any failure (no provider, disabled
    in Settings, a busy rate limit) is silent and the reader is never
    delayed.  Only the first paragraph's sentences are used, so the
    prefetch is one batched request.
    """
    try:
        from lute.ai import prefetch as ai_prefetch
        from lute.ai import service as ai_service

        lang = book.language
        if lang is None or not ai_service.prefetch_enabled():
            return
        wanted = ai_service.prefetch_count()
        texts = []
        for para in paragraphs:
            for sentence in para:
                text = "".join(item.text for item in sentence).strip()
                if text:
                    texts.append(text)
                if len(texts) >= wanted:
                    break
            if len(texts) >= wanted:
                break
        ai_prefetch.schedule(
            current_scope_key(),
            book.id,
            lang.id,
            texts,
            (lang.name or ""),
            ai_service.target_language_name(lang, current_language()),
        )
    except Exception:  # pylint: disable=broad-exception-caught
        # A prefetch must never break the reading page.
        pass


@bp.route("/update_start_date/<int:bookid>/<int:pagenum>", methods=["GET", "POST"])
def update_start_date(bookid, pagenum):
    "Lightweight update of text.start_date, called by sendBeacon/beforeunload."
    book = _find_book(bookid)
    if book is None:
        return ""
    service = Service(db.session)
    service.update_start_date(book, pagenum)
    return ""


@bp.route("/refresh_page/<int:bookid>/<int:pagenum>", methods=["GET"])
def refresh_page(bookid, pagenum):
    "Refreshes the page content, but doesn't set the text's start_date."
    book = _find_book(bookid)
    if book is None:
        flash(t("No book matching id") + f" {bookid}")
        return redirect("/", 302)
    return render_page_fragment(book, pagenum, track_page_open=False)


def render_page_fragment(book, pagenum, track_page_open=False):
    """
    Render the reading-text fragment for a book page.

    Used by the /read/refresh_page route and by the HTMX status-update
    flow (term bulk_update_status returns this fragment for HX-Request
    calls) so the reading screen updates in a single round-trip.
    """
    service = Service(db.session)
    if (book.book_type or "") == "manga":
        ctx = service.manga_page_context(book, pagenum, track_page_open)
        if ctx is None:
            return _render_page_content([], [])
        return render_template("read/manga_page.html", **ctx)
    if (book.book_type or "") == "pdf":
        ctx = service.pdf_page_context(book, pagenum, track_page_open)
        if ctx is None:
            return _render_page_content([], [])
        return render_template("read/pdf_page.html", **ctx)
    if (book.book_type or "") == "epub":
        ctx = service.epub_page_context(book, pagenum, track_page_open)
        if ctx is None:
            return _render_page_content([], [])
        return render_template("read/epub_page.html", **ctx)
    paragraphs = service.get_paragraphs(book, pagenum)
    return _render_page_content(paragraphs, _page_cue_line_map(book, pagenum))


_EPUB_LOOKS = ("original", "night", "theme")


@bp.route("/epub_render/<int:bookid>/<int:pagenum>", methods=["GET"])
def epub_render(bookid, pagenum):
    """
    Standalone reader-mode EPUB chapter page for embedded WebViews
    (LuteForMobile).

    A lean full HTML document: the chapter markup, its scoped
    stylesheets, EpubReader.mount and a small bridge script -- no
    reading-page chrome.  The web reader keeps using the
    /read/start_reading fragments; this page exists so a WebView gets
    the same original-look rendering plus a JS bridge for native
    interactions (word taps, status updates, look mode, zoom, scroll).

    track_page_open is False: reading-session bookkeeping stays with
    the caller's /read/start_reading request.
    """
    book = _find_book(bookid)
    if book is None or (book.book_type or "") != "epub":
        return f"No epub book matching id {bookid}.", 404
    ctx = Service(db.session).epub_page_context(book, pagenum, False)
    if ctx is None:
        return f"Book {bookid} has no extracted chapter at page {pagenum}.", 404

    look = request.args.get("look", "original")
    if look not in _EPUB_LOOKS:
        look = "original"
    lang = book.language
    furigana_arg = request.args.get("furigana")
    if furigana_arg is None:
        show_furigana = bool(lang.show_furigana) and shadowing.supports_readings(lang)
    else:
        show_furigana = furigana_arg == "1"
    return render_template(
        "read/epub_render.html",
        look=look,
        is_rtl=lang.right_to_left,
        html_title=book.title,
        lang_id=lang.id,
        show_furigana=show_furigana,
        furigana_script=_furigana_script(lang),
        triple=request.args.get("triple") == "1",
        **ctx,
    )


@bp.route("/empty", methods=["GET"])
def empty():
    """
    Show an empty/blank page.

    This is the word form's and the dictionary frames' "nothing selected"
    document.  Returning an empty body left the frame's canvas at the
    browser default, which paints white: in the dark theme the top of the
    right pane became a plain white block after a second click closed the
    term form.  The page loads the current theme so the frame paints the
    themed background (dark or light) and never a white block, while
    staying empty enough for the form populate to write into it.
    """
    return render_template("read/empty.html")


@bp.route("/grammar_analysis/<int:bookid>/<int:pagenum>", methods=["GET", "POST"])
def grammar_analysis(bookid, pagenum):
    """
    Analyze the grammar points on the current reading page -- or the book.

    Reads the page's original text and returns JSON:
      [{ "name", "level", "desc", "examples": [{"sentence", "matches"}] }]

    "matches" lists the exact substrings matched inside each example
    sentence, so the reader can highlight the grammar words.

    ``?scope=book`` analyses every page of the book instead of the one
    screen, which is how the panel's "whole book" control answers "what
    grammar does this book actually use".  It is the same analysis over a
    longer text, so the engine choice and the hidden-level filtering below
    apply unchanged.

    Japanese books use the Sudachi-based POS-aware engine; other
    languages fall back to the regex-based rule library.
    """
    book = _find_book(bookid)
    if book is None:
        return jsonify({"error": "book not found"}), 404
    lang = book.language
    # The reader splits one Lute page into sub-screens; analyse only the
    # current sub-screen when the client supplies its text, falling back to
    # the whole page otherwise.
    #
    # The text comes in the query string from the web reader and in the POST
    # body from the app: an EPUB chapter is thousands of characters, and a
    # URL that size is rejected with 414 by the proxy in front of the app's
    # host (the app used to send it as a query parameter and the Grammar
    # screen failed on every chapter-long page).
    snippet = request.args.get("text", "")
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        body_text = payload.get("text") if isinstance(payload, dict) else None
        if not body_text:
            body_text = request.form.get("text")
        if body_text:
            snippet = body_text
    scope = (request.args.get("scope", "") or "").strip().lower()
    # Levels / groups this language hides in the panel -- an advanced
    # reader drops N5, or just the two frequent aggregate rows ("Basic
    # forms", "Particles").  Applied to whatever the engine returns, so
    # every engine honours it without knowing about the setting.  It is
    # applied at read time only: the cached whole-book analysis is stored
    # unfiltered, so hiding a level never costs a recompute.
    hidden = set(getattr(lang, "hidden_grammar_levels", []) or [])

    if scope == "book":
        # A whole-book pass is seconds of work, so it is precomputed in the
        # background at import time and stored per text identity.  A fresh
        # row answers instantly; an unanalysed book is handed to the worker
        # instead of blocking this request, and the panel polls until it is
        # ready (see static/js/lute-commands.js).
        page_text = book_grammar_text(book)
        display = display_lang_for(lang)
        digest = text_hash(page_text)
        # Scoped per user like the subtitle cache: book ids are per-user db.
        cache_key = (current_scope_key(), bookid, digest, display)
        cached = _book_grammar_cache.get(cache_key)
        if cached is not None:
            return jsonify(filter_hidden_grammar(cached, hidden))
        stored = grammar_precompute.cached_results(bookid, digest, display)
        if stored is not None:
            _remember_book_grammar(cache_key, stored)
            return jsonify(filter_hidden_grammar(stored, hidden))
        state = grammar_precompute.schedule(get_current_user(), bookid, urgent=True)
        if state in ("queued", "running"):
            return jsonify({"state": "computing", "status": state}), 202
        if state == "error":
            return jsonify({"state": "error"}), 202
        # Precompute is switched off, or this book is too long to precompute:
        # pay for the analysis here, exactly as before, and keep the result
        # so the next request is fast.
        results = analyze_text(page_text, lang)
        grammar_precompute.store_now(bookid, digest, display, results)
        _remember_book_grammar(cache_key, results)
        return jsonify(filter_hidden_grammar(results, hidden))

    if snippet.strip():
        page_text = snippet
    else:
        # Manga pages store no page text -- the words live in the .mokuro
        # OCR data, so rebuild the page text from the OCR blocks.
        manga_text = _manga_page_text(book, pagenum)
        page_text = (
            manga_text if manga_text is not None else book.text_at_page(pagenum).text
        )
    page_text = clean_grammar_text(page_text)
    return jsonify(filter_hidden_grammar(analyze_text(page_text, lang), hidden))


@bp.route("/shadowing/transcribe", methods=["POST"])
def shadowing_transcribe():
    """
    Start scoring one shadowing recording as a background task.

    Multipart fields: audio (the recording blob), language_id, tokens
    (JSON array of the sentence's word spans' data-text, in DOM order),
    model (optional whisper size), full_text (optional sentence the
    tokens belong to; Japanese scores its keys against the contextual
    readings the panel displays), source (optional "read"/"review"),
    book_id (optional, reading-page takes only).

    Async on purpose: the first transcription loads the speech model
    (hundreds of MB, possibly downloaded on the spot) and CPU inference
    takes seconds more -- far beyond a reverse proxy's timeout, which
    used to surface as a 502.  Returns {"task_id"}; poll
    /read/shadowing/status/<task_id> until finished/error.
    """
    try:
        lang = LanguageRepository(db.session).find(
            request.form.get("language_id", type=int) or 0
        )
    except ValueError:
        lang = None
    if lang is None:
        return jsonify({"error": "language not found"}), 400

    # SenseVoice first, whisper as the fallback -- the same order the
    # task itself uses, so a take is only accepted when it can score.
    if not shadowing.transcription_available(lang):
        return (
            jsonify(
                {
                    "error": t(
                        "No transcription engine available "
                        "(install SenseVoice or whisper in Settings)."
                    )
                }
            ),
            400,
        )

    audio = request.files.get("audio")
    if audio is None or not (audio.filename or "").strip():
        return jsonify({"error": "no audio uploaded"}), 400

    try:
        tokens = json.loads(request.form.get("tokens", "[]"))
    except ValueError:
        return jsonify({"error": "invalid tokens payload"}), 400
    if not isinstance(tokens, list) or not all(isinstance(t, str) for t in tokens):
        return jsonify({"error": "invalid tokens payload"}), 400

    full_text = (request.form.get("full_text") or "").strip() or None

    model_size = (request.form.get("model") or "").strip()
    if model_size not in shadowing.ALLOWED_MODEL_SIZES:
        model_size = shadowing.DEFAULT_MODEL_SIZE

    source = (request.form.get("source") or "").strip() or "read"
    book_id = request.form.get("book_id", type=int)
    # A clip that is one word by itself (a picture-deck speaking card),
    # not a sentence of one word: the diff grades it on whole-string
    # similarity, since there is no neighbouring word to disambiguate
    # the engine's spelling.  See shadowing.compare_tokens.
    isolated_word = (request.form.get("isolated") or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )

    temppath = current_app.env_config.temppath
    os.makedirs(temppath, exist_ok=True)
    ext = os.path.splitext((audio.filename or "").lower())[1].lstrip(".")
    if ext not in ("webm", "mp4", "m4a", "ogg", "oga", "wav", "mp3", "aiff"):
        ext = "bin"
    audio_path = os.path.join(temppath, f"shadowing_{uuid.uuid4().hex}.{ext}")
    audio.save(audio_path)

    task_id = shadowing.start_task(
        current_app._get_current_object(),  # pylint: disable=protected-access
        audio_path,
        lang.id,
        tokens,
        model_size,
        username=get_current_user(),
        full_text=full_text,
        source=source,
        book_id=book_id,
        isolated_word=isolated_word,
    )
    return jsonify({"task_id": task_id})


@bp.route("/shadowing/status/<task_id>", methods=["GET"])
def shadowing_task_status(task_id):
    "Poller payload for a shadowing scoring task."
    return jsonify(shadowing.task_status(task_id))


@bp.route("/shadowing/mark_unknown", methods=["POST"])
def shadowing_mark_unknown():
    """
    One click on a misread word: put it into the learning pile so the
    review queue picks it up (this closes the read-aloud loop -- a word
    you stumbled over becomes tomorrow's review card).

    JSON body: {language_id, text}.  New and unknown terms become
    learning (status 1); words already learning are left alone (they
    are queued already); ignored and well-known words are never
    demoted silently.  Returns {outcome, term_id, term_status}.
    """
    payload = request.get_json(silent=True) or {}
    text = payload.get("text")
    if not isinstance(text, str):
        return jsonify({"error": "invalid payload"}), 400
    lang = LanguageRepository(db.session).find(payload.get("language_id") or 0)
    if lang is None:
        return jsonify({"error": "language not found"}), 400
    return jsonify(shadowing.mark_word_for_review(db.session, lang, text))


@bp.route("/shadowing/readings", methods=["POST"])
def shadowing_readings():
    """
    Pair the shadowing panel's sentence tokens with kana readings.

    JSON body, batch form: {language_id, paragraphs: [{"tokens": [...],
    "full_text": ...}, ...]}.  Returns {"paragraphs": [{"tokens": [{"text",
    "reading"}, ...]}, ...]} parallel to the input paragraphs.  The reading
    page has one paragraph per block, so batching costs one round trip for
    the whole page instead of one per paragraph.

    The old single-paragraph body {language_id, tokens, full_text} is
    still accepted, and answered in its old {"tokens": [...]} shape, so
    an already-loaded page (or another client) keeps working.

    full_text is the sentence the tokens belong to; parsing it whole lets
    Japanese readings follow context (一つ reads ひとつ, not いち + つ).
    Synchronous and cheap -- no audio, no model.
    """
    payload = request.get_json(silent=True) or {}

    def _bad():
        return jsonify({"error": "invalid tokens payload"}), 400

    batch = payload.get("paragraphs")
    if batch is None:
        columns = [payload]
    else:
        if not isinstance(batch, list) or not batch:
            return _bad()
        columns = batch

    cleaned = []
    for column in columns:
        if not isinstance(column, dict):
            return _bad()
        tokens = column.get("tokens") or []
        if not isinstance(tokens, list) or not all(isinstance(t, str) for t in tokens):
            return _bad()
        full_text = column.get("full_text")
        if full_text is not None and not isinstance(full_text, str):
            return _bad()
        cleaned.append({"tokens": tokens, "full_text": full_text})

    lang = LanguageRepository(db.session).find(payload.get("language_id") or 0)
    if lang is None:
        return jsonify({"error": "language not found"}), 400

    if batch is None:
        return jsonify(
            {
                "tokens": shadowing.annotate_tokens(
                    cleaned[0]["tokens"], lang, full_text=cleaned[0]["full_text"]
                )
            }
        )
    annotated = shadowing.annotate_paragraphs(cleaned, lang)
    return jsonify({"paragraphs": [{"tokens": words} for words in annotated]})


def _manga_page_text(book, pagenum):
    """
    Rebuild the natural text of one manga page from its .mokuro OCR data.

    Manga books store no text in their page Text objects (the words only
    exist in the OCR blocks), so grammar analysis must reconstruct the
    text from the block lines.  Returns None when the book has no manga
    data or the page is out of range.
    """
    manga = getattr(book, "manga", None) or {}
    pages = manga.get("pages") or []
    if not 1 <= pagenum <= len(pages):
        return None
    chunks = []
    for block in pages[pagenum - 1].get("blocks") or []:
        for line in block.get("lines") or []:
            # A mokuro "line" can hold several physical rows joined by
            # newlines or the "¶" paragraph marker; treat each as its own
            # sentence chunk.
            for phys in line.replace("¶", "\n").split("\n"):
                if phys.strip():
                    chunks.append(phys.strip())
    if not chunks:
        return None
    return "。".join(chunks) + "。"


def _term_form_action(term):
    "The URL a term form POST goes back to, for the given term."
    if term.id:
        return f"/read/edit_term/{term.id}"
    # "/" would break the path segment, so it keeps the old LUTESLASH
    # placeholder.  Everything else is percent-encoded: a raw % in a path
    # is rejected by nginx (400 Bad Request) before Flask sees it.
    sendtext = quote(
        (term.original_text or term.text or "").replace("/", "LUTESLASH"), safe=""
    )
    return f"/read/termform/{term.language_id}/{sendtext}"


def _term_form_json_or_form(term, repo, form_template_name, embedded=True):
    "GET ?format=json returns the form's data; otherwise render the form page."
    if request.args.get("format") == "json":
        data = serialize_term_form_data(term, repo, db.session, _term_form_action(term))
        return jsonify(data)
    return handle_term_form(
        term,
        repo,
        db.session,
        form_template_name,
        lambda: _term_form_saved_response(term),
        embedded_in_reading_frame=embedded,
    )


def _term_form_saved_response(term):
    "Response after a term form post succeeds, AJAX or regular."
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"status": "ok", "term_id": term.id, "term_text": term.text})
    return render_template("/read/updated.html", term_text=term.text)


@bp.route("/termform/<int:langid>/<text>", methods=["GET", "POST"])
def term_form(langid, text):
    """
    Create a multiword term for the given text, replacing the LUTESLASH hack.
    """
    usetext = text.replace("LUTESLASH", "/")
    repo = Repository(db.session)
    term = repo.find_or_new(langid, usetext)
    if term.status == 0:
        term.status = 1
    return _term_form_json_or_form(term, repo, "/read/term_edit_form.html")


@bp.route("/edit_term/<int:term_id>", methods=["GET", "POST"])
def edit_term_form(term_id):
    """
    Edit a term.
    """
    repo = Repository(db.session)
    term = repo.load(term_id)
    # print(f"editing term {term_id}", flush=True)
    if term.status == 0:
        term.status = 1
    return _term_form_json_or_form(term, repo, "/read/term_edit_form.html")


@bp.route("/term_bulk_edit_form", methods=["GET"])
def term_bulk_edit_form():
    """
    show_bulk_form
    """
    repo = Repository(db.session)
    return render_template(
        "read/term_bulk_edit_form.html",
        tags=repo.get_term_tags(),
    )


@bp.route("/termpopup/<int:termid>", methods=["GET"])
def term_popup(termid):
    """
    Get popup html for DBTerm, or None if nothing should be shown.
    """
    service = Service(db.session)
    d = service.get_popup_data(termid)
    if d is None:
        return ""
    return render_template(
        "read/termpopup.html",
        data=d,
    )


def _local_gloss(lang, langid, text, reading=None):
    """
    The first gloss for ``text`` across the language's local
    dictionaries, in tab order -- or None when the language has none or
    none of them has an entry.

    ``reading`` is an explicit xref reading: it outranks the term's
    stored reading and makes the lookup prefer reading-qualified keys
    (a homograph's See-also list must not win over its target).
    """
    if lang is None:
        return None
    use_reading = reading or _reading_for(langid, text)
    for filename in lang.local_dict_files():
        gloss = dict_service.lookup(
            text, use_reading, filename, prefer_reading=bool(reading)
        )
        if gloss:
            return gloss
    return None


def _local_shown_gloss(lang, langid, text, reading=None):
    """
    The entry a card *shows* for ``text``: _local_gloss's entry with a
    homograph stub followed to the meaning it points at (see
    dict_service.resolved_gloss), across the language's dictionaries in
    the same tab order.

    The Local tab itself keeps using _local_gloss: there the "See also"
    list is the way to the word's other readings, which is exactly what
    a reading pane is for.
    """
    if lang is None:
        return None
    use_reading = reading or _reading_for(langid, text)
    for filename in lang.local_dict_files():
        shown = dict_service.resolved_gloss(
            text, use_reading, filename, prefer_reading=bool(reading)
        )
        if shown:
            return shown
    return None


@bp.route("/localdict/<int:langid>/<filename>/<text>", methods=["GET"])
def local_dict_file(langid, filename, text):
    """
    One local dictionary's entry for a term, for the reading page's
    dictionary strip.

    A language can carry several local dictionaries now, so the tab's
    URL names the pool file (see _term_dicts_for / active_dict_uris).
    Same rules as ever: the strip hands over the term's text, the term
    is resolved back to its reading only so that a kanji spelling can
    find a kana-keyed entry, and nothing is created.  The file name is
    validated before it is joined onto the pool folder.
    """
    lang = db.session.get(Language, langid)
    xref_reading = request.args.get("reading")
    gloss = None
    if lang is not None and dict_service.is_pool_name(filename):
        gloss = dict_service.lookup(
            text,
            xref_reading or _reading_for(langid, text),
            filename,
            prefer_reading=bool(xref_reading),
        )
    stripped = dict_service.strip_duplicate_headword(gloss, text)
    return render_template(
        "read/localdict.html",
        text=text,
        # The card's head is the term; the definition need not open
        # by repeating it (an entry reached through its reading keeps
        # its own headword -- see strip_duplicate_headword).
        gloss=stripped,
        # English phonetic runs are data, not meaning: the card only
        # draws them when the language asks (default off, see
        # Language.show_dict_phonetics / gloss_format.display_blocks).
        blocks=gloss_format.display_blocks(
            gloss_format.parse_gloss(stripped),
            show_phonetics=bool(lang.show_dict_phonetics) if lang else False,
        ),
        langid=langid,
    )


@bp.route("/localdict/<int:langid>/<text>", methods=["GET"])
def local_dict(langid, text):
    """
    The language's local dictionary entry for a term -- the pre-multi-
    dictionary URL, kept working: it answers from the language's local
    dictionaries in tab order, like _local_gloss.  The xref links in
    the rendered card come back here with ?reading= set.
    """
    lang = db.session.get(Language, langid)
    gloss = _local_gloss(lang, langid, text, reading=request.args.get("reading"))
    stripped = dict_service.strip_duplicate_headword(gloss, text)
    return render_template(
        "read/localdict.html",
        text=text,
        gloss=stripped,
        blocks=gloss_format.display_blocks(
            gloss_format.parse_gloss(stripped),
            show_phonetics=bool(lang.show_dict_phonetics) if lang else False,
        ),
        langid=langid,
    )


@bp.route("/localdict_lookup/<int:langid>/<text>", methods=["GET"])
def local_dict_lookup(langid, text):
    """
    The local dictionaries' entry for a term, as JSON.

    The term form's auto-fill uses this when the language's
    ``term_translation_source`` is 'local_dict': the dictionaries' own
    definitions are often the better answer than machine translation.
    The language's local dictionaries are tried in tab order; ``gloss``
    is null when none has an entry -- the caller falls back to online
    translation.  Nothing is created.

    ``compact`` is the same entry reduced to its definitions (see
    gloss_format.compact_gloss): the auto-fill saves that, not the
    whole card -- a translation holding the entry's tail of example
    sentences makes every popup and flashcard that shows it enormous.
    It is the *shown* entry's definitions, so a homograph stub
    ("See also: 空く【あく】") saves that reading's meaning rather than
    a list of the readings (see dict_service.resolved_gloss).
    """
    lang = db.session.get(Language, langid)
    gloss = _local_gloss(lang, langid, text)
    shown = _local_shown_gloss(lang, langid, text) if gloss else None
    return jsonify({"gloss": gloss, "compact": gloss_format.compact_gloss(shown)})


@bp.route("/flashcopied", methods=["GET"])
def flashcopied():
    return render_template("read/flashcopied.html")


@bp.route("/editpage/<int:bookid>/<int:pagenum>", methods=["GET", "POST"])
def edit_page(bookid, pagenum):
    "Edit the text on a page."
    book = _find_book(bookid)
    text = book.text_at_page(pagenum)
    if text is None:
        return redirect("/", 302)
    original_text = text.text
    form = TextForm(obj=text)

    if form.validate_on_submit():
        form.populate_obj(text)
        db.session.add(text)
        # For media books the reading text is driven by the subtitle cues.
        # The page's timing panel (when shown) submits structured cue
        # edits (text + start/end times) by absolute cue index; without
        # it, fall back to propagating the plain text edits into the cue
        # texts so the player subtitles reflect the change.
        cue_data = _parse_cue_data(request.form.get("cue_data"))
        if cue_data is not None:
            status = _apply_media_page_cue_data(book, pagenum, text.text, cue_data)
        else:
            status = _sync_media_page_text_to_cues(
                book, pagenum, original_text, text.text
            )
        db.session.commit()
        if status == "mismatch":
            flash(
                t(
                    "Saved, but the subtitles were not updated: this page no "
                    "longer has the same number of lines as the subtitle cues "
                    "it covers (a line was added, removed, merged or split), or "
                    "its text has drifted from the subtitles.  Keep one line "
                    "per subtitle line, or re-import the subtitle file."
                ),
                "notice",
            )
        return redirect(f"/read/{book.id}", 302)

    text_dir = "rtl" if book.language.right_to_left else "ltr"
    # Lyrics timing panel: the page's cues (with absolute indices) and the
    # book's audio stream, so the panel can offer per-line timing edits.
    page_cues = []
    cue_audio_url = None
    page_lines = (original_text or "").replace("\r", "").split("\n")
    span = _page_cue_span(book, pagenum, len(page_lines))
    if span is not None:
        page_cues = [
            {
                "i": i,
                "start": book.cues[i].get("start", 0),
                "end": book.cues[i].get("end", 0),
                "text": book.cues[i].get("text") or "",
            }
            for i in span
        ]
        cue_audio_url = media_audio_url(book)
    return render_template(
        "read/page_edit_form.html",
        hide_top_menu=True,
        form=form,
        text_dir=text_dir,
        page_cues=page_cues,
        cue_audio_url=cue_audio_url,
    )

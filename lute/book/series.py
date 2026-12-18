"""
Data for the series overview page (/book/series/<tag>).

A "series" is simply all books carrying a given book tag, listed in
title order with a continue-reading shortcut.
"""

import json
import re

from lute.book.sentence_stats import (
    AI_EXPLAIN_PERCENT_SQL,
    get_sentence_stats,
    sentence_stats_join_sql,
)
from lute.book.stats import get_difficulty_label
from lute.db import db
from lute.models.repositories import MissingUserSettingKeyException
from lute.models.repositories import UserSettingRepository


def configured_series_tags(session):
    """
    Book tags configured as series / book sets (UserSetting
    'book_series_tags', comma-separated tag texts).  Returns the raw
    tag texts, unescaped.
    """
    try:
        raw = UserSettingRepository(session).get_value("book_series_tags") or ""
    except MissingUserSettingKeyException:
        raw = ""
    return [t.strip() for t in raw.split(",") if t.strip()]


def series_tag_for_book(session, book):
    """
    The first of the book's tags that is configured as a series, or
    None when the book doesn't belong to a book set.
    """
    tag_texts = [t.text for t in book.book_tags]
    return next((st for st in configured_series_tags(session) if st in tag_texts), None)


_SERIES_OVERVIEW_TEMPLATE = """
SELECT
    b.BkID AS BkID,
    b.BkTitle AS BkTitle,
    b.BkArchived AS BkArchived,
    LgName,
    tags.taglist AS TagList,
    COALESCE(textcounts.pagecount, 1) AS PageCount,
    currtext.TxOrder AS PageNum,
    COALESCE(readpages.readpagecount, 0) AS ReadPageCount,
    textcounts.wc AS WordCount,
    booklastopened.lastopeneddate AS LastOpenedDate,
    c.new_word_percent AS NewWordPercent,
    c.unknownpercent AS UnknownPercent,
    c.status_distribution AS StatusDistribution,
    COALESCE(sentstats.sentencecount, 0) AS SentenceCount,
    COALESCE(sentstats.explainedcount, 0) AS AiExplainedCount,
    {ai_explain_percent} AS AiExplainPercent,
    CASE WHEN completed_books.BkID IS NULL THEN 0 ELSE 1 END AS IsCompleted,
    b.BkBookType AS BookType
FROM books b
INNER JOIN languages ON LgID = b.BkLgID
LEFT OUTER JOIN texts currtext ON currtext.TxID = BkCurrentTxID
LEFT OUTER JOIN (
    select TxBkID, max(TxStartDate) as lastopeneddate from texts group by TxBkID
) booklastopened on booklastopened.TxBkID = b.BkID
LEFT OUTER JOIN (
    SELECT TxBkID, SUM(TxWordCount) as wc, COUNT(TxID) AS pagecount
    FROM texts
    GROUP BY TxBkID
) textcounts on textcounts.TxBkID = b.BkID
LEFT OUTER JOIN (
    select TxBkID as BkID,
           sum(case when TxReadDate is null then 0 else 1 end) as readpagecount
    from texts
    group by TxBkID
) readpages on readpages.BkID = b.BkID
LEFT OUTER JOIN bookstats c on c.BkID = b.BkID
{sentstats_sql}
LEFT OUTER JOIN (
    SELECT BtBkID as BkID, GROUP_CONCAT(T2Text, ', ') AS taglist
    FROM
    (
        SELECT BtBkID, T2Text
        FROM booktags bt
        INNER JOIN tags2 t2 ON t2.T2ID = bt.BtT2ID
        ORDER BY T2Text
    ) tagssrc
    GROUP BY BtBkID
) AS tags ON tags.BkID = b.BkID
LEFT OUTER JOIN (
    select texts.TxBkID as BkID
    from texts
    inner join (
        select TxBkID, max(TxOrder) as maxTxOrder from texts group by TxBkID
    ) last_page on last_page.TxBkID = texts.TxBkID and last_page.maxTxOrder = texts.TxOrder
    where TxReadDate is not null
) completed_books on completed_books.BkID = b.BkID
WHERE b.BkID in (
    select bt.BtBkID from booktags bt
    inner join tags2 t2 on t2.T2ID = bt.BtT2ID
    where t2.T2Text = :tagtext
)
/* Optional language scope: a series row on the home table is already
   per-language (see datatables._series_union_base_sql), so its overview
   must not mix languages sharing the same tag text. */
AND (:lgid IS NULL OR b.BkLgID = :lgid)
ORDER BY b.BkArchived, b.BkTitle COLLATE NOCASE
"""


def _series_books_sql(sentstats_sql):
    """
    Build the overview query with the precomputed sentence/AI-explain
    stats fragment (same JOIN shape/alias as the old inline stats join,
    so the selected columns stay identical; see lute/book/sentence_stats.py).
    """
    return _SERIES_OVERVIEW_TEMPLATE.format(
        ai_explain_percent=AI_EXPLAIN_PERCENT_SQL,
        sentstats_sql=sentstats_sql,
    )


def _natural_title_key(title):
    """
    Sort key treating embedded numbers as numbers, so episode titles
    order "1.", "2.", "10." instead of lexicographic "1.", "10.", "2.".
    re.split with a capture group alternates text/digit chunks, so key
    positions are type-consistent across titles.
    """
    return [
        int(p) if p.isdigit() else p.casefold() for p in re.split(r"(\d+)", title or "")
    ]


def progress_percent(page_num, page_count, read_page_count, is_completed):
    """
    Percentage of a book that has been read, 0-100.

    Mirrors the SQL expression the home book table uses
    (lute/book/datatables.py): a book is 100% as soon as its last page
    carries a read date, otherwise it's the greater of "pages marked
    read" and "pages before the current one" — navigating with the
    arrows marks pages read, but jumping straight to a page only moves
    the current page.
    """
    pages = max(1, page_count or 1)
    if is_completed:
        return 100
    done = max(read_page_count or 0, (page_num or 1) - 1)
    return min(100, max(0, int(done * 100 / pages)))


_SERIES_ROWS_SQL = """
SELECT b.BkID AS BkID, b.BkTitle AS BkTitle, b.BkArchived AS BkArchived
FROM books b
INNER JOIN booktags bt ON bt.BtBkID = b.BkID
INNER JOIN tags2 t2 ON t2.T2ID = bt.BtT2ID
WHERE t2.T2Text = :tagtext
/* Reader navigation stays inside the book's own language. */
AND (:lgid IS NULL OR b.BkLgID = :lgid)
"""


def _ordered_series_rows(session, tagtext, lgid=None):
    "Every book carrying the tag, in the overview page's display order."
    rows = session.execute(
        db.text(_SERIES_ROWS_SQL), {"tagtext": tagtext, "lgid": lgid}
    ).fetchall()
    # Same natural re-sort the overview does: the SQL ORDER BY would put
    # "Ep 10" before "Ep 2".
    return sorted(rows, key=lambda r: (r.BkArchived, _natural_title_key(r.BkTitle)))


def series_neighbours(session, book):
    """
    The books on either side of `book` in its book set:
    {"prev": {"id", "title"} | None, "next": ...}.

    Ordering is the overview page's (non-archived first, then natural
    title order), so the neighbours are the rows above and below this
    one there.  Both are None when the book isn't part of a set -- the
    reader then simply stops at either end of the book.
    """
    tagtext = series_tag_for_book(session, book)
    if tagtext is None:
        return {"prev": None, "next": None}
    # Same language only: a shared tag (e.g. "MiniStories" imported for
    # several languages) must not walk the reader into another language.
    rows = _ordered_series_rows(session, tagtext, book.language_id)
    idx = next((i for i, r in enumerate(rows) if r.BkID == book.id), None)
    if idx is None:
        return {"prev": None, "next": None}

    def _entry(row):
        return {"id": row.BkID, "title": row.BkTitle} if row is not None else None

    return {
        "prev": _entry(rows[idx - 1] if idx > 0 else None),
        "next": _entry(rows[idx + 1] if idx + 1 < len(rows) else None),
    }


def get_series_overview(session, tagtext, lgid=None):
    """
    View model for the series page, or None if no books carry the tag.

    `lgid` optionally scopes the series to one language: the home table
    renders one series row per (tag, language), and the tag alone can be
    shared by several languages (e.g. Mini Stories imported in Arabic
    and German), so the row's link must carry its language through.

    Each entry in `books` doubles as a row for the client-side
    DataTable on the overview page (BkID/BkTitle/... keys, mirroring
    the home book table's row shape), plus a few display-only fields.
    """
    connection = session.connection()
    sentstats_sql = sentence_stats_join_sql(get_sentence_stats(connection))
    rows = session.execute(
        db.text(_series_books_sql(sentstats_sql)),
        {"tagtext": tagtext, "lgid": lgid},
    ).fetchall()
    # The SQL ORDER BY is lexicographic ("10." < "2."); re-sort naturally
    # so the continue target and no-JS fallback follow episode order.
    rows = sorted(rows, key=lambda r: (r.BkArchived, _natural_title_key(r.BkTitle)))
    if len(rows) == 0:
        return None

    books = []
    total_words = 0
    new_word_pcts = []
    read_count = 0
    active_count = 0
    continue_book = None

    for r in rows:
        wordcount = r.WordCount or 0
        pagenum = r.PageNum or 1
        pagecount = r.PageCount or 1
        is_completed = bool(r.IsCompleted)
        progress = progress_percent(pagenum, pagecount, r.ReadPageCount, is_completed)
        label, color_class, description = get_difficulty_label(r.NewWordPercent)

        if not r.BkArchived:
            active_count += 1
        if is_completed:
            read_count += 1
        else:
            # Prefer non-archived books when picking the continue target.
            if continue_book is None or (
                # Short-circuit guards the subscript: continue_book is a
                # dict by the time "archived" is read.  (pylint cannot
                # narrow None -> dict across the or.)
                continue_book["archived"]  # pylint: disable=unsubscriptable-object
                and not r.BkArchived
            ):
                continue_book = {
                    "id": r.BkID,
                    "title": r.BkTitle,
                    "archived": bool(r.BkArchived),
                }

        total_words += wordcount
        if r.NewWordPercent is not None:
            new_word_pcts.append(r.NewWordPercent)

        books.append(
            {
                # Keys used by the client-side DataTable (same shape as
                # the home book listing rows).
                "BkID": r.BkID,
                "BkTitle": r.BkTitle,
                "LgName": r.LgName,
                "TagList": r.TagList or "",
                "WordCount": wordcount,
                "UnknownPercent": r.UnknownPercent,
                "NewWordPercent": r.NewWordPercent,
                "LastOpenedDate": r.LastOpenedDate,
                "SentenceCount": r.SentenceCount,
                "AiExplainedCount": r.AiExplainedCount,
                "AiExplainPercent": r.AiExplainPercent,
                "StatusDistribution": r.StatusDistribution,
                "DifficultyLabel": label,
                "DifficultyColor": color_class,
                "DifficultyDescription": description,
                "IsCompleted": 1 if is_completed else 0,
                "ProgressPercent": progress,
                "BookType": r.BookType or "",
                "BkArchived": 1 if r.BkArchived else 0,
                "PageNum": pagenum,
                "PageCount": pagecount,
                # Display-only fields for the template fallback rows.
                "archived": bool(r.BkArchived),
                "is_completed": is_completed,
            }
        )

    # The continue target falls back to the first book when every
    # episode has been read.
    if continue_book is None:
        continue_book = {"id": books[0]["BkID"], "title": books[0]["BkTitle"]}

    avg_new_word = (
        int(round(sum(new_word_pcts) / len(new_word_pcts))) if new_word_pcts else None
    )
    label, color_class, description = get_difficulty_label(avg_new_word)

    return {
        "tag": tagtext,
        "lgid": lgid,
        "book_count": active_count,
        "total_count": len(books),
        "read_count": read_count,
        "total_words": total_words,
        "avg_new_word_percent": avg_new_word,
        "difficulty_label": label,
        "difficulty_color": color_class,
        "difficulty_description": description,
        "continue_id": continue_book["id"],
        "continue_title": continue_book["title"],
        "books": books,
    }

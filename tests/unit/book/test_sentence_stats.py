"""
Tests for the precomputed sentence/explained counts used by the home
book listing (lute.book.sentence_stats).
"""

import sqlite3
from uuid import uuid4

from lute.ai.service import clean_sentence
from lute.book.sentence_stats import (
    get_sentence_stats,
    sentence_stats_join_sql,
)
from lute.db import db
from lute.models.ai_result import AiResult
from tests.utils import make_book


def _add_ai_result(sentence_text):
    db.session.add(
        AiResult(
            key=f"test-{uuid4()}",
            result_type="sentence",
            sentence=clean_sentence(sentence_text),
            result_json="{}",
        )
    )
    db.session.commit()


def test_sentence_stats_counts_and_explained(app_context, english):
    b = make_book("stats-book", "First sentence.\n\nSecond sentence.", english)
    db.session.add(b)
    db.session.commit()
    b.texts[0].load_sentences()
    db.session.commit()
    sentences = b.texts[0].sentences
    total = len(sentences)
    assert total >= 2

    conn = db.session.connection()
    stats = {bk: (sc, ec) for bk, sc, ec in get_sentence_stats(conn)}
    assert stats[b.id] == (total, 0)

    _add_ai_result(sentences[0].text_content)
    # Commit ends the session transaction; take a fresh connection.
    stats = {bk: (sc, ec) for bk, sc, ec in get_sentence_stats(db.session.connection())}
    assert stats[b.id] == (total, 1)


def test_sentence_stats_normalizes_fullwidth_spaces(app_context, japanese):
    b = make_book("fullwidth", "どうぞ　よろしく　お願いします。", japanese)
    db.session.add(b)
    db.session.commit()
    b.texts[0].load_sentences()
    db.session.commit()
    sentences = b.texts[0].sentences
    found = False
    for s in sentences:
        if "\u3000" in s.text_content:
            _add_ai_result(s.text_content)
            found = True
    assert found, "the premise: sentence text carries U+3000"
    stats = {bk: (sc, ec) for bk, sc, ec in get_sentence_stats(db.session.connection())}
    assert stats[b.id][1] == 1


def test_join_fragment_with_empty_and_nonempty_rows():
    frag = sentence_stats_join_sql([(7, 10, 3), (9, 4, 0)])
    assert "VALUES (7, 10, 3), (9, 4, 0)" in frag

    con = sqlite3.connect(":memory:")
    con.execute("create table b (BkID integer)")
    con.executemany("insert into b values (?)", [(7,), (8,), (9,)])
    rows = con.execute(
        "select b.BkID, coalesce(sentstats.sentencecount, 0),"
        " coalesce(sentstats.explainedcount, 0)"
        f" from b {frag} order by b.BkID"
    ).fetchall()
    assert rows == [(7, 10, 3), (8, 0, 0), (9, 4, 0)]

    empty = sentence_stats_join_sql([])
    rows = con.execute(
        "select b.BkID, coalesce(sentstats.sentencecount, 0)"
        f" from b {empty} order by b.BkID"
    ).fetchall()
    assert rows == [(7, 0), (8, 0), (9, 0)]

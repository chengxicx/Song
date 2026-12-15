"""
SQL fragments counting each book's AI-explained sentences.

Shared by the home book listing (lute.book.datatables) and the series
overview (lute.book.series).  They live in a module of their own
because datatables imports series (configured_series_tags), so series
cannot import datatables back.
"""

import os
import threading

# Sentences per book and how many of them already have an AI sentence
# explanation, aggregated in one grouped subquery so the listing never
# runs a query per row.
#
# The numerator matches airesults rows by sentence text, not book_id:
# live panel lookups store the sentence without a book id (the panel is
# opened from a dictionary URI that carries no book), while imports and
# prefetch do set it.  airesults.sentence is the cleaned form (no
# zero-width spaces, whitespace collapsed and trimmed, see
# ai.service.clean_sentence), whereas sentences.SeText is the
# zero-width-space-joined token form, hence the normalization on the
# join: like clean_sentence, every whitespace character -- the fullwidth
# U+3000 space CJK texts keep between words, tabs, newlines -- maps to a
# plain space before the trim, and two collapse passes fold pairs of
# spaces into one.  That covers whitespace runs up to four characters,
# which is every run in practice; clean_sentence collapses runs of any
# length, so a longer run would still stay unmatched.
SENTENCE_KEY_SQL = """
    TRIM(
        REPLACE(REPLACE(
            REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(
                s.SeText, char(8203), ''),
                char(12288), ' '),
                char(9), ' '),
                char(10), ' '),
                char(13), ' '),
            '  ', ' '),
        '  ', ' ')
    )
"""

SENTENCE_STATS_SQL = f"""
    LEFT OUTER JOIN (
        SELECT t.TxBkID AS BkID,
               COUNT(s.SeID) AS sentencecount,
               COUNT(DISTINCT CASE WHEN ar.sentence IS NULL
                                   THEN NULL ELSE s.SeID END) AS explainedcount
        FROM texts t
        INNER JOIN sentences s ON s.SeTxID = t.TxID
        LEFT OUTER JOIN (
            SELECT DISTINCT TRIM(sentence) AS sentence
            FROM airesults
            WHERE result_type = 'sentence'
        ) ar ON ar.sentence = {SENTENCE_KEY_SQL}
        GROUP BY t.TxBkID
    ) sentstats ON sentstats.BkID = b.BkID
"""

# Share of the book's sentences that have an AI explanation, 0-100.
AI_EXPLAIN_PERCENT_SQL = """
    case
      when COALESCE(sentstats.sentencecount, 0) <= 0 then 0
      else min(
        100,
        cast(
          COALESCE(sentstats.explainedcount, 0) * 100.0
            / sentstats.sentencecount as integer
        )
      )
    end
"""

# ----------------------------------------------------------------------
# Home book listing: precomputed stats instead of the per-row LEFT JOIN.
#
# SENTENCE_STATS_SQL above recomputes the normalized sentence key for
# every row of `sentences` (190k+ on a real library) on every request,
# and the listing query runs in two UNION branches for series
# aggregation.  That made POST /book/datatables/active take ~6s.
#
# The split queries below only normalize the candidate sentence texts
# that actually need matching (via airesults) and use the expression
# index ix_sentences_key (see the 20261216 migration).  They are
# evaluated once per book set and cached while the database is
# unchanged, so the listing SQL only joins a small VALUES table.
# ----------------------------------------------------------------------

_SENTENCE_COUNT_SQL = """
    SELECT t.TxBkID AS BkID, COUNT(s.SeID) AS sentencecount
    FROM texts t
    INNER JOIN sentences s ON s.SeTxID = t.TxID
    GROUP BY t.TxBkID
"""

_EXPLAINED_COUNT_SQL = f"""
    SELECT t.TxBkID AS BkID, COUNT(DISTINCT s.SeID) AS explainedcount
    FROM (
        SELECT DISTINCT TRIM(sentence) AS sentence
        FROM airesults
        WHERE result_type = 'sentence'
    ) ar
    INNER JOIN sentences s ON {SENTENCE_KEY_SQL} = ar.sentence
    INNER JOIN texts t ON t.TxID = s.SeTxID
    GROUP BY t.TxBkID
"""

_STATS_CACHE = {}
_STATS_CACHE_LOCK = threading.Lock()
_STATS_CACHE_MAX = 32


def _run_sql(conn, sql):
    "Execute plain SQL on a SQLAlchemy Connection or a raw sqlite3 one."
    if hasattr(conn, "exec_driver_sql"):
        return conn.exec_driver_sql(sql)
    return conn.execute(sql)


def _database_fingerprint(conn):
    """
    Cheap change marker for the connection's database file.

    Stats only change when sentences or airesults change, and any write
    changes the database file (or its WAL/journal companion) plus the
    PRAGMA data_version of other connections.  A stat() of those files
    costs microseconds, unlike counting 190k rows just to detect
    invalidation.  Returns None when the path cannot be determined, in
    which case callers skip the cache.
    """
    try:
        rows = _run_sql(conn, "PRAGMA database_list").fetchall()
        path = ""
        for row in rows:
            if row[1] == "main":
                path = row[2] or ""
                break
        if not path:
            return None
        version = _run_sql(conn, "PRAGMA data_version").fetchall()[0][0]
        file_stats = []
        for suffix in ("", "-wal", "-journal"):
            try:
                st = os.stat(path + suffix)
                file_stats.append((st.st_mtime_ns, st.st_size))
            except OSError:
                file_stats.append(None)
        return (path, version, tuple(file_stats))
    except Exception:  # pylint: disable=broad-exception-caught
        return None


def _compute_sentence_stats(conn):
    "Compute [(BkID, sentencecount, explainedcount)] from scratch."
    counts = {
        int(row[0]): int(row[1])
        for row in _run_sql(conn, _SENTENCE_COUNT_SQL).fetchall()
    }
    explained = {
        int(row[0]): int(row[1])
        for row in _run_sql(conn, _EXPLAINED_COUNT_SQL).fetchall()
    }
    book_ids = sorted(set(counts) | set(explained))
    return [(bk, counts.get(bk, 0), explained.get(bk, 0)) for bk in book_ids]


def get_sentence_stats(conn):
    """
    Per-book (sentencecount, explainedcount), cached until the db changes.

    Returns a list of (BkID, sentencecount, explainedcount) tuples;
    books without sentences are absent (COALESCE handles them as 0).
    """
    fingerprint = _database_fingerprint(conn)
    path = fingerprint[0] if fingerprint else None
    if path:
        with _STATS_CACHE_LOCK:
            entry = _STATS_CACHE.get(path)
            if entry is not None and entry[0] == fingerprint:
                return entry[1]
    stats = _compute_sentence_stats(conn)
    if path:
        with _STATS_CACHE_LOCK:
            _STATS_CACHE[path] = (fingerprint, stats)
            while len(_STATS_CACHE) > _STATS_CACHE_MAX:
                _STATS_CACHE.pop(next(iter(_STATS_CACHE)))
    return stats


def sentence_stats_join_sql(stats_rows):
    """
    LEFT JOIN fragment exposing the same `sentstats` columns as
    SENTENCE_STATS_SQL, backed by the precomputed rows (no table scan).
    """
    if stats_rows:
        values = ", ".join(
            f"({int(bk)}, {int(sc)}, {int(ec)})" for bk, sc, ec in stats_rows
        )
        source = f"VALUES {values}"
    else:
        source = "SELECT NULL AS column1, 0 AS column2, 0 AS column3 WHERE 0"
    return f"""
    LEFT OUTER JOIN (
        SELECT column1 AS BkID,
               column2 AS sentencecount,
               column3 AS explainedcount
        FROM ({source})
    ) sentstats ON sentstats.BkID = b.BkID
"""

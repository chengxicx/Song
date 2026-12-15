-- Indexes used by the home book listing (lute/book/datatables.py) and
-- sentence stats (lute/book/sentence_stats.py).
--
-- ix_texts_bk_order
--   texts had no index on TxBkID at all (only the TxID primary key), so
--   every per-book aggregation (page counts, last-opened, read pages)
--   and page listing did a full scan of the texts table per book.
--
-- ix_sentences_key
--   The "AI Explain" column joins sentences to airesults by matching the
--   normalized sentence text (zero-width spaces dropped, fullwidth and
--   other whitespace collapsed -- same expression as SENTENCE_KEY_SQL in
--   lute/book/sentence_stats.py).  Without an index the join had to
--   evaluate that expression for all ~190k sentence rows on every
--   listing request.  The expression index lets the join look matching
--   sentences up directly; SeTxID/SeID are included so the lookup is
--   covering.
CREATE INDEX IF NOT EXISTS "ix_texts_bk_order"
  ON "texts" ("TxBkID", "TxOrder");

CREATE INDEX IF NOT EXISTS "ix_sentences_key"
  ON "sentences" (
    TRIM(
        REPLACE(REPLACE(
            REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(
                SeText, char(8203), ''),
                char(12288), ' '),
                char(9), ' '),
                char(10), ' '),
                char(13), ' '),
            '  ', ' '),
        '  ', ' ')
    ),
    "SeTxID", "SeID"
  );

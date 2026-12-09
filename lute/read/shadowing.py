"""
Shadowing (read-aloud) scoring: transcribe a short recording of the
user reading a sentence aloud, and diff the transcription against the
sentence's own word tokens to flag missed / misread words.

Reuses the faster-whisper integration from lute.book.whisper_transcribe
(shared lazy install, model cache and language-code mapping); the diff
side runs the language's own parser over the transcription, so Japanese
morphemes and space-delimited words land in the same token space as the
rendered sentence spans the client sends back.
"""

import difflib
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone

import jaconv
from sqlalchemy import func

from lute.book import sensevoice
from lute.book.whisper_transcribe import (
    ALLOWED_MODEL_SIZES,
    DEFAULT_MODEL_SIZE,
    _load_model,
    model_in_use,
    whisper_lang_code,
    whisper_language_note,
    whisper_status,
)
from lute.db import db
from lute.models.repositories import LanguageRepository
from lute.models.shadowing import ShadowAttempt
from lute.models.term import Term
from lute.multiuser import context as mu_context
from lute.read.render.grammar_analysis import (
    is_cantonese_language,
    is_japanese_language,
    is_mandarin_chinese_language,
    is_thai_language,
)

# Per-word verdicts, parallel to the sentence's word spans.
STATUS_MISS = 0  # never spoken (漏读)
STATUS_FUZZY = 1  # probably misread: near-match token (错读)
STATUS_MATCH = 2  # spoken as-is
STATUS_SKIP = 3  # punctuation etc.: never scored, never marked

# In a replace block, a near-match pair still counts as an attempt
# (misread) instead of a skip.  Pairs are compared on the diff keys,
# i.e. readings for Japanese.
FUZZY_MATCH_RATIO = 0.6

# Japanese diff keys are hiragana strings a few morae long, where
# SequenceMatcher ratios quantize coarsely: half the morae of a word
# matching lands at exactly 0.5, which the 0.6 threshold would call a
# flat miss.  A learner judged against what the panel heard should get
# the half-credit "misread" verdict (with the heard word shown) rather
# than a silent miss, so Japanese pairs near-match from 0.45 up.
FUZZY_MATCH_RATIO_JA = 0.45

# A one-word take (the picture deck's "say this word" cards) is graded
# against the whole heard string instead of per-token pairs: there is no
# surrounding sentence to disambiguate, and the engine's orthographic
# noise -- a small kana it inserts (ジーンズ heard as ジゅーンズ), a ー it
# drops (ギター as ギタ), a symbol for a loanword (パーセント written as
# %セ) -- lands one mora away from the truth.  One edit on a word of
# three morae and up is engine noise, not a different word; two is a
# different word (つよい misheard as あつい is two edits away).  Shorter
# keys are left alone: two morae carry too little evidence.
SINGLE_WORD_MAX_EDITS = 1
SINGLE_WORD_MIN_MORAE = 3

# Peak sample value below which a recording holds no speech at all
# (-54 dBFS).  A working microphone at any usable input volume clears it
# even in a quiet room; under it there is only digital silence, so the
# engine's answer to the clip is pure invention.
SILENT_CLIP_PEAK = 0.002

# Peak below which a *failing* take is blamed on the input level rather
# than on the reading (-34 dBFS).  Speech this quiet still decodes, but
# it comes back as a fragment -- a spoken コップ answering "こ。" -- and
# the card reads that as a wrong answer instead of the capture problem it
# is.  Only consulted when the take already failed, so a quiet
# microphone never rejects a take the engine actually scored.
QUIET_CLIP_PEAK = 0.02

# Ratio of the 1.2-8 kHz band to the 200-1200 Hz band below which a
# *failing* take is blamed on the microphone rather than on the reading
# (-30 dB).  Speech keeps its consonant bursts and upper formants up
# there; an occluded or wrong input device keeps only the low buzz, so
# the engine answers a whole word with one mora ("とけい" -> "オッケ。").
# The loud click that opens the take can still clear the peak check --
# body-conducted vibration is broadband even when the voice is muffled --
# which is why level alone does not catch this.  Only consulted when the
# take already failed.
MUFFLED_CLIP_RATIO = 0.001


def tokenize_for_diff(text, language):
    """
    The diff-side token list for a sentence the client has not rendered
    itself: the review session has no reading page to collect data-text
    word spans from, so the card's sentence is tokenized here, into the
    same word-token space _spoken_tokens produces from transcriptions
    (same parser, same cleaning, same punctuation guards).
    """
    return _spoken_tokens(text or "", language)


def transcribe_clip(audio_path, lang_code, model_size=DEFAULT_MODEL_SIZE):
    """
    Transcribe one short recording.

    Returns (text, duration_secs).  The caller loads the model first
    (see _run_task) so it can report a cold start separately; this call
    then finds it in the cache.
    """
    model = _load_model(model_size)
    with model_in_use():
        segments_iter, info = model.transcribe(
            audio_path,
            language=lang_code,
            # Greedy decoding: on a few seconds of speech the accuracy loss
            # vs beam search is negligible and CPU inference is ~2x faster.
            beam_size=1,
            # No word timestamps: the diff only needs the text, and the
            # alignment pass costs ~15% extra inference on a CPU that is
            # already the bottleneck.
            word_timestamps=False,
            # Same guards as the audiobook transcription (see there).
            vad_filter=True,
            condition_on_previous_text=False,
            # No initial_prompt: hinting the expected sentence would let the
            # model echo it back, inflating the score.
        )

        texts = []
        for seg in segments_iter:
            if seg.text:
                texts.append(seg.text)
        # Logged so a wrong-language transcription can be told apart:
        # a forced language here means the code mapping was wrong, a
        # low probability means whisper drifted despite the hint.
        logging.getLogger(__name__).info(
            "shadowing transcribe: requested language=%r, detected=%r "
            "(p=%.2f), duration=%.1fs",
            lang_code,
            getattr(info, "language", None),
            getattr(info, "language_probability", None) or 0.0,
            getattr(info, "duration", None) or 0.0,
        )
    return "".join(texts).strip(), (info.duration or 0.0)


# Punctuation parsers glue onto the edges of tokens: a page's 100% is
# one non-word token reading ' 100%," ', and transcriptions come back
# with their own trailing punctuation.  Stripped from both sides so the
# two spellings of the same spoken thing compare equal.  Symbols that
# are part of what was said (%, $, +) are kept.
_EDGE_JUNK = (
    " \t\n\r\u00a0.,!?;:\"'`“”‘’«»„()[]{}/\\…·•*|~^\u2013\u2014-" "，。、！？：；（）【】「」『』"
)


def _clean_token(token):
    "Strip display artifacts and glued-on edge punctuation from a token."
    return (
        (token or "").replace("\u200B", "").replace("🔊", "").strip().strip(_EDGE_JUNK)
    )


def _has_word_chars(token):
    """
    True if the token contains any letter or digit (Unicode-aware).

    Punctuation-only tokens are never scored: some parsers can attach
    punctuation to a word token or mark it as a word, and whisper's
    transcription is full of punctuation -- neither side may let it
    affect the verdicts or the score.
    """
    return any(ch.isalnum() for ch in token)


# A Japanese textbook's dialogue speaker label (Ａ：/Ｂ：) is a word span
# on the page, so it reaches the diff as a token nobody ever says.  The
# engine does not transcribe it, the learner does not read it, and the
# take is charged a full word for it -- 10 points on a ten-word
# sentence, on every single attempt (measured on book 967: Ｂ was a
# miss in four takes out of four).  Fullwidth Latin letters are the
# convention for these labels, and a lone ASCII capital is the same
# label typed by hand.  No Japanese word is a single Latin letter, so
# both are skipped; other languages keep them (English "A" is a word).
_SPEAKER_LABEL_RE = re.compile(r"^(?:[Ａ-Ｚａ-ｚ]{1,2}|[A-Z])$")


def _is_speaker_label(token, language):
    "True for a dialogue label (Ａ/Ｂ) that is never read aloud."
    if not is_japanese_language(language):
        return False
    return _SPEAKER_LABEL_RE.match(token or "") is not None


def _spoken_tokens(spoken_text, language):
    """
    The word tokens of a transcription, in spoken order.

    Shared by the diff (which aligns them against the sentence's own
    tokens) and by the furigana annotation of the "heard" sentence, so
    both see exactly the same token space.

    Non-word parsed tokens that still contain letters or digits are
    kept: many languages' word characters exclude digits, so a spoken
    "100%" is one non-word token -- dropping it would make a word the
    user actually said unscoreable.
    """
    return [
        s
        for s in (
            _clean_token(pt.token)
            for pt in language.get_parsed_tokens(spoken_text or "")
            if pt.is_word or _has_word_chars(pt.token)
        )
        if s and _has_word_chars(s)
    ]


def _align_context_readings(tokens, morphs):
    """
    Spread a contextual parse's morpheme readings across the panel's tokens.

    morphs is the parser's get_context_readings answer for the sentence:
    [(surface, reading-or-None)] in morpheme order.  The panel's tokens
    are the reading page's spans, cut by the same parser, so each token
    is the join of one or more morphemes; its reading is the join of
    those morphemes' readings (一 + つ -> ひとつ).  Punctuation-only
    spans are never sent as tokens, so pure-punctuation morphemes are
    skipped between tokens.

    Returns [{"text", "reading"}] parallel to the input tokens, or None
    when the two sides drift apart (a token the morphemes can't rebuild
    exactly) -- the caller then falls back to per-token readings rather
    than show a misaligned furigana.
    """
    out = []
    mi = 0
    for raw in tokens:
        text = _clean_token(raw)
        if not text:
            out.append({"text": text, "reading": None})
            continue
        while mi < len(morphs) and not _has_word_chars(morphs[mi][0]):
            mi += 1  # punctuation/whitespace between spans, unsent
        acc = ""
        readings = []
        covered = True
        j = mi
        while j < len(morphs) and len(acc) < len(text):
            surface, reading = morphs[j]
            j += 1
            if not surface.strip():
                continue
            acc += surface
            if reading:
                readings.append(reading)
            else:
                # Symbols, or kanji the dictionary has no kana for: a
                # partial reading would hang wrong furigana.
                covered = False
        if acc != text:
            return None
        # A kana token's own kana is no furigana.
        joined = "".join(readings) if covered else None
        out.append({"text": text, "reading": joined if joined != text else None})
        mi = j
    return out


def supports_readings(language):
    """
    True when the language's parser can supply pronunciation readings,
    i.e. drawing furigana above words is meaningful: Japanese (kana via
    Sudachi/MeCab), Mandarin (pinyin), Cantonese (jyutping) and Thai
    (RTGS romanization) via the plugin parsers.  Other languages'
    scripts already show their own pronunciation, so a reading above
    the word adds nothing.
    """
    return (
        is_japanese_language(language)
        or is_mandarin_chinese_language(language)
        or is_cantonese_language(language)
        or is_thai_language(language)
    )


_JAPANESE_KANA = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")


def _reading_key(reading, japanese):
    """
    Normalized form used to tell an edited term reading from the
    parser's own reading, so hiragana/katakana/romaji settings don't
    count as edits.
    """
    text = (reading or "").strip().lower()
    if not text or not japanese:
        return text
    try:
        if _JAPANESE_KANA.search(text):
            return jaconv.kata2hira(text)
        return jaconv.kata2hira(jaconv.alphabet2kana(text))
    except Exception:  # pylint: disable=broad-exception-caught
        return text


def _stored_term_readings(language, tokens):
    """
    {token text: stored term romanization} for the tokens that have a
    dictionary term.  Empty when the language isn't db-backed (unit
    tests with duck-typed languages).

    Term.text is built by _parse_string_add_zws, so a multi-morpheme
    term's text_lc contains zero-width spaces between the parser's
    tokens (MeCab stores 天津駅 as 天津<zws>駅; Sudachi keeps it as one
    token).  The reading pane sends cleaned tokens, so both sides must
    be compared with ZWS removed -- otherwise the saved pronunciation
    of any multi-morpheme word is invisible and the parser's guess
    silently wins.
    """
    lang_id = getattr(language, "id", None)
    get_lowercase = getattr(language, "get_lowercase", None)
    if lang_id is None or get_lowercase is None:
        return {}
    texts = [t for t in {_clean_token(t) for t in tokens} if t]
    if not texts:
        return {}
    keys = [get_lowercase(t) for t in texts]
    normalized_lc = func.replace(Term.text_lc, "\u200B", "")
    rows = (
        db.session.query(normalized_lc, Term.romanization)
        .filter(Term.language_id == lang_id, normalized_lc.in_(keys))
        .all()
    )
    by_lc = {lc: romanization for lc, romanization in rows}
    return {
        text: by_lc.get(get_lowercase(text))
        for text in texts
        if by_lc.get(get_lowercase(text)) is not None
    }


def _apply_stored_readings(annotated, language, stored=None):
    """
    Let a term's saved pronunciation win over the parser's guess.

    Terms are created with an auto-filled romanization (the parser's
    reading of the bare word) and that value is editable in the term
    form.  When the saved value differs from the parser's reading for
    the token, someone edited it -- e.g. 天津駅 saved as てんしんえき
    while the dictionary parse says あまつえき -- and the body's
    furigana must follow the save, not the parser.

    Unedited terms (saved == parser, whatever the hiragana/katakana/
    romaji setting) keep the contextual reading, so 一つ still reads
    ひとつ rather than the isolated いち + つ.

    ``stored`` is the precomputed {token: saved reading} map; a batch
    caller looks every paragraph's terms up in one query and passes it
    here (see annotate_paragraphs).  None means look it up now.
    """
    if stored is None:
        stored = _stored_term_readings(language, [e["text"] for e in annotated])
    if not stored:
        return annotated
    japanese = is_japanese_language(language)
    parser = language.parser
    for entry in annotated:
        text = entry["text"]
        saved = (stored.get(text) or "").strip()
        if not text or not saved:
            continue
        # Already showing the saved reading: parsing the bare word again
        # can only confirm there is nothing to override, so skip it.
        # This is the common case (unedited terms), and get_reading is
        # the expensive part of this loop.
        current = (entry.get("reading") or "").strip()
        if current and _reading_key(saved, japanese) == _reading_key(current, japanese):
            continue
        try:
            isolated = (parser.get_reading(text) or "").strip()
        except Exception:  # pylint: disable=broad-exception-caught
            isolated = ""
        # No reading under the current setting: nothing to override.
        if not isolated:
            continue
        if _reading_key(saved, japanese) != _reading_key(isolated, japanese):
            entry["reading"] = saved
    return annotated


def annotate_tokens(tokens, language, full_text=None, stored_readings=None):
    """
    Pair each token with its pronunciation reading for the shadowing
    panel.

    Returns [{"text": surface, "reading": reading-or-None}, ...], parallel to
    the input.  The panel draws the reading above the word (furigana) and
    speaks it when the word is tapped.

    When full_text (the whole sentence the tokens belong to) is given,
    the Japanese parser reads it as one piece and the per-morpheme
    readings are aligned onto the tokens, so readings follow the
    sentence's context (一つ -> 一=ひと, not the isolated 一=いち).
    Tokens that can't be covered that way fall back to the per-token
    reading -- the same source term lookups use.  Chinese parsers
    (pinyin / jyutping) have no contextual parse, so they always answer
    per token -- word-level input already resolves most polyphones
    (银行 -> háng).  Languages without reading support yield
    reading=None, so the panel simply shows the plain word.

    ``stored_readings`` lets a batch caller share one term lookup across
    paragraphs (see annotate_paragraphs); None looks it up here.
    """
    cleaned = [{"text": _clean_token(t), "reading": None} for t in tokens]
    if not supports_readings(language):
        return cleaned

    parser = language.parser
    if full_text and is_japanese_language(language):
        try:
            morphs = parser.get_context_readings(full_text)
        except Exception:  # pylint: disable=broad-exception-caught
            morphs = None
        if morphs:
            aligned = _align_context_readings(tokens, morphs)
            if aligned is not None:
                return _apply_stored_readings(aligned, language, stored_readings)

    out = []
    for entry in cleaned:
        text = entry["text"]
        reading = None
        if text:
            try:
                reading = parser.get_reading(text)
            except Exception:  # pylint: disable=broad-exception-caught
                reading = None
        out.append({"text": text, "reading": (reading or "").strip() or None})
    return _apply_stored_readings(out, language, stored_readings)


def annotate_paragraphs(paragraphs, language):
    """
    Annotate several paragraphs in one call.

    ``paragraphs`` is a list of {"tokens": [...], "full_text": str-or-None},
    one entry per paragraph on the page.  Every paragraph's terms are
    looked up in a single query (instead of one query per paragraph), and
    each paragraph still gets its own contextual parse, so readings stay
    sentence-aware.  Returns a list of token lists parallel to the input.
    """
    all_tokens = []
    for para in paragraphs:
        all_tokens.extend(para.get("tokens") or [])
    stored = _stored_term_readings(language, all_tokens)
    return [
        annotate_tokens(
            para.get("tokens") or [],
            language,
            full_text=para.get("full_text"),
            stored_readings=stored,
        )
        for para in paragraphs
    ]


def _is_chinese_language(language):
    "Mandarin, Cantonese, Classical Chinese -- anything whisper codes zh."
    return whisper_lang_code(language) == "zh"


_OPENCC_T2S = None
_OPENCC_CHECKED = False


def _simplified_converter():
    """
    A Traditional->Simplified Han converter, or None when opencc is not
    installed.  SenseVoice emits simplified Chinese even for Cantonese,
    while book text is often traditional; both diff sides are folded to
    simplified so 天氣/天气, 係/系 etc. compare equal.
    """
    global _OPENCC_T2S, _OPENCC_CHECKED  # pylint: disable=global-statement
    if not _OPENCC_CHECKED:
        _OPENCC_CHECKED = True
        try:
            from opencc import (
                OpenCC,
            )  # pylint: disable=import-error,import-outside-toplevel

            _OPENCC_T2S = OpenCC("t2s")
        except Exception:  # pylint: disable=broad-exception-caught
            # Logged once: without the fold, a traditional sentence is
            # scored against a simplified transcription character by
            # character, and correctly-read words come back as misses.
            _OPENCC_T2S = None
            logging.getLogger(__name__).warning(
                "opencc is not installed: Traditional Chinese text will "
                "not match the Simplified transcriptions when scoring "
                "shadowing takes (pip install opencc-python-reimplemented)"
            )
    return _OPENCC_T2S


_OPENCC_S2T = None
_OPENCC_S2T_CHECKED = False


def _traditional_converter():
    """
    A Simplified->Traditional Han converter, or None when opencc is not
    installed.  Used only for display: the engines emit simplified Han,
    but a traditional book sentence should not come back in the "heard"
    panel looking like a different sentence.
    """
    global _OPENCC_S2T, _OPENCC_S2T_CHECKED  # pylint: disable=global-statement
    if not _OPENCC_S2T_CHECKED:
        _OPENCC_S2T_CHECKED = True
        try:
            from opencc import (
                OpenCC,
            )  # pylint: disable=import-error,import-outside-toplevel

            _OPENCC_S2T = OpenCC("s2t")
        except Exception:  # pylint: disable=broad-exception-caught
            _OPENCC_S2T = None
    return _OPENCC_S2T


def _match_book_script(text, original_tokens, language):
    """
    Convert a Chinese transcription to the book's Han script for display.

    SenseVoice (and whisper zh) answer in simplified Han even when the
    book text is traditional -- Cantonese courses usually are.  Scoring
    folds both sides to simplified (see _make_key_fn), but the "heard"
    panel shows the transcription verbatim, and 个个 都 唔 一样 next to
    a 個個 都 唔 一樣 sentence reads as wrong even at 100%.  When the
    sentence itself is traditional, convert the transcription back;
    a simplified book sentence needs no conversion (the engines already
    emit simplified).  No-op when opencc is missing or the language is
    not Chinese.
    """
    if not _is_chinese_language(language):
        return text
    t2s = _simplified_converter()
    s2t = _traditional_converter()
    if t2s is None or s2t is None:
        return text
    sample = "".join(t or "" for t in (original_tokens or []))
    if t2s.convert(sample) == sample:
        # The sentence is already simplified -- nothing to restore.
        return text
    return s2t.convert(text or "")


# A token written entirely in kana, the prolonged sound mark and the kana
# iteration marks included.  The kana script restore below only ever
# rewrites tokens that match this: hira2kata would turn a kanji word's
# okurigana into katakana too (冬休み -> 冬休ミ).
_KANA_ONLY_RE = re.compile(r"^[\u3041-\u309F\u30A1-\u30FA\u30FC-\u30FE]+$")


def _is_kana_only(token):
    "True for a token written entirely in hiragana/katakana."
    return bool(token) and _KANA_ONLY_RE.match(token) is not None


# Any kanji, including the 々 iteration mark: the side that carries one
# is the side the parser had to look up a reading for.
_KANJI_RE = re.compile(r"[\u4E00-\u9FFF\u3005]")


def _has_kanji(token):
    "True if the token contains a kanji character."
    return _KANJI_RE.search(token or "") is not None


def _same_word_across_script(original_token, spoken_token, language):
    """
    True when the engine spelled a kana word as its usual kanji.

    Japanese is scored on readings, and a kanji's reading is a fixed
    dictionary field: SenseVoice answering the book's わたし with 私
    hands the diff ワタクシ, which sits 0.857 away from わたし -- above
    the near-miss threshold, so a flawless reading of the printed kana
    still scores half.  The two tokens are the same word, so compare
    the dictionary's normalized spelling instead of the sound (see
    parser.get_normalized_form: わたし/あたし/わたくし all file under 私,
    while 箸/橋/端 keep their own spellings).

    Only a kana sentence token against a kanji transcription qualifies.
    The kana side proves what the learner was told to say, so the kanji
    is the engine's own spelling choice for that sound.  Two kanji
    tokens stay judged on their readings (一日 as ついたち is a real
    misread), and a kana transcription is a transcript of the sound,
    which is exactly what the reading comparison already measures.
    """
    if not is_japanese_language(language):
        return False
    raw_original = _clean_token(original_token)
    raw_spoken = _clean_token(spoken_token)
    if not (_is_kana_only(raw_original) and _has_kanji(raw_spoken)):
        return False
    normalized = getattr(language.parser, "get_normalized_form", None)
    if normalized is None:
        return False
    try:
        original_form = normalized(raw_original) or raw_original
        spoken_form = normalized(raw_spoken) or raw_spoken
    except Exception:  # pylint: disable=broad-exception-caught
        return False
    return bool(original_form) and original_form == spoken_form


def _kana_script_restorer(original_tokens, language):
    """
    Return token -> token, re-rendering the transcription's kana in the
    script the book wrote the same word in.

    Scoring folds kana on both sides (see _make_key_fn), so a book's
    わくわく and an engine's ワクワク are the same word; the difference
    shows up only in the panel, where a "heard" line spelling a word
    differently from the sentence right above it reads as a
    mis-transcription.  SenseVoice is especially prone to it: it answers
    hiragana onomatopoeia (わくわく) in katakana.

    The sentence's own tokens decide, word by word, keyed on the same
    hiragana-folded form scoring compares on.  A kana token with no
    counterpart in the sentence (something the engine invented) keeps
    whatever script it came back in, and a mixed kanji/kana token never
    sets a script.  Non-Japanese languages are a no-op.
    """
    scripts = {}
    if is_japanese_language(language):
        for raw in original_tokens or []:
            token = _clean_token(raw)
            if not _is_kana_only(token):
                continue
            folded = jaconv.kata2hira(token)
            scripts.setdefault(folded, "katakana" if folded != token else "hiragana")

    def restore(token):
        cleaned = _clean_token(token)
        script = (
            scripts.get(jaconv.kata2hira(cleaned)) if _is_kana_only(cleaned) else None
        )
        if script == "katakana":
            return jaconv.hira2kata(token)
        if script == "hiragana":
            return jaconv.kata2hira(token)
        return token

    return restore


def _reading_in_the_lines_script(reading, kana):
    """
    The sentence's kana, rendered the way the panel's other readings are.

    The reading a token already carried decides: a katakana reading means
    the japanese_reading setting asks for katakana, a latin one for
    romaji.  Without this the one corrected word would sit in a script of
    its own, in the middle of a line of furigana drawn in another.
    """
    kana = (kana or "").strip()
    if not kana:
        return None
    current = (reading or "").strip()
    if current and _is_kana_only(current):
        if current == jaconv.hira2kata(current):
            return jaconv.hira2kata(kana)
        return jaconv.kata2hira(kana)
    if current and current.isascii():
        return jaconv.kata2alphabet(jaconv.hira2kata(kana))
    return jaconv.kata2hira(kana)


# Unvoiced base of each voiced kana.  ASR very commonly swaps voicing
# on weak syllables (そうですか heard as そうです が); a key pair that
# matches once the dakuten/handakuten marks are stripped is a near-miss
# (fuzzy), not a complete mismatch (miss).
_DAKUTEN_BASE = {
    "が": "か",
    "ぎ": "き",
    "ぐ": "く",
    "げ": "け",
    "ご": "こ",
    "ざ": "さ",
    "じ": "し",
    "ず": "す",
    "ぜ": "せ",
    "ぞ": "そ",
    "だ": "た",
    "ぢ": "ち",
    "づ": "つ",
    "で": "て",
    "ど": "と",
    "ば": "は",
    "び": "ひ",
    "ぶ": "ふ",
    "べ": "へ",
    "ぼ": "ほ",
    "ぱ": "は",
    "ぴ": "ひ",
    "ぷ": "ふ",
    "ぺ": "へ",
    "ぽ": "ほ",
    "ゔ": "う",
}


def _strip_dakuten(key):
    return "".join(_DAKUTEN_BASE.get(ch, ch) for ch in key)


# Hangul leakage: SenseVoice trains Japanese and Korean on one model, and
# a Japanese word whose sound has a Korean cognate can come back written
# in hangul (先輩 せんぱい -> 선배).  Unicode composes every syllable from
# its (initial, medial, final) jamo indices, so the Revised Romanization
# needs no dictionary -- and the romaja can be matched against the romaji
# of the kana reading in the fuzzy rescue.
_HANGUL_RE = re.compile(r"[\uAC00-\uD7A3]")

_HANGUL_INITIALS = (
    "g",
    "kk",
    "n",
    "d",
    "tt",
    "r",
    "m",
    "b",
    "pp",
    "s",
    "ss",
    "",
    "j",
    "jj",
    "ch",
    "k",
    "t",
    "p",
    "h",
)
_HANGUL_MEDIALS = (
    "a",
    "ae",
    "ya",
    "yae",
    "eo",
    "e",
    "yeo",
    "ye",
    "o",
    "wa",
    "wae",
    "oe",
    "yo",
    "u",
    "wo",
    "we",
    "wi",
    "yu",
    "eu",
    "ui",
    "i",
)
_HANGUL_FINALS = (
    "",
    "k",
    "k",
    "k",
    "n",
    "n",
    "n",
    "t",
    "l",
    "k",
    "m",
    "p",
    "l",
    "l",
    "p",
    "l",
    "m",
    "p",
    "p",
    "t",
    "t",
    "ng",
    "t",
    "t",
    "k",
    "t",
    "p",
    "t",
)


def _hangul_to_romaja(text):
    "Hangul syllables -> Revised Romanization; other characters pass through."
    if not _HANGUL_RE.search(text or ""):
        return text or ""
    out = []
    for ch in text:
        offset = ord(ch) - 0xAC00
        if not 0 <= offset <= 11171:
            out.append(ch)
            continue
        out.append(
            _HANGUL_INITIALS[offset // 588]
            + _HANGUL_MEDIALS[(offset % 588) // 28]
            + _HANGUL_FINALS[offset % 28]
        )
    return "".join(out)


# Simplified-text variants opencc's t2s table misses.  馀 is the standard
# simplified variant of 餘 (余) -- the 鲁迅 sentence runs 二千馀里 -- while
# the engines emit 余, and 妳 likewise for 你.  Same word, same sound:
# without the fold a correctly-read character scores a near-miss at best
# (same pinyin, different glyph).
_ZH_VARIANT_FOLD = {"馀": "余", "妳": "你"}

# Han numerals fold to their numeric VALUE on the Chinese diff keys:
# SenseVoice's ITN answers 二千/二十 as 2000/20, and a correctly-read
# number must not miss just because the glyphs differ.  Folding on value
# rather than spelling also unifies the digit-by-digit year reading
# (二〇二五) with the cardinal one (两千零二十五) -- both are 2025.  Runs
# convert mechanically, not semantically: the 一 in 一直 becomes 1 on
# both sides alike, so the keys still compare equal.
_ZH_NUMERAL_RE = re.compile(r"[零〇一二三四五六七八九兩两十百千万萬亿億]+")
_ZH_NUMERAL_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "兩": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_ZH_NUMERAL_UNITS = {
    "十": 10,
    "百": 100,
    "千": 1000,
    "万": 10000,
    "萬": 10000,
    "亿": 10**8,
    "億": 10**8,
}


def _han_numeral_run_value(run):
    """
    The integer a run of Han numeral characters stands for.

    Digits concatenate (二〇二五 -> 2025); units multiply the digits
    before them and add into the running total (二千 -> 2000, 一千万 ->
    10000000); a unit with no digits before it counts as one (十九 -> 19).
    """
    total, section, num = 0, 0, 0
    for ch in run:
        if ch in _ZH_NUMERAL_DIGITS:
            num = num * 10 + _ZH_NUMERAL_DIGITS[ch]
        else:
            unit = _ZH_NUMERAL_UNITS[ch]
            if unit >= 10000:
                total = (total + section + num) * unit
                section, num = 0, 0
            else:
                section += (num or 1) * unit
                num = 0
    return total + section + num


def _zh_numeral_key(text):
    "Replace every Han numeral run with its Arabic value."
    return _ZH_NUMERAL_RE.sub(lambda m: str(_han_numeral_run_value(m.group())), text)


# Symbols an ASR engine drops into Japanese output where the book prints
# a loanword in katakana.  Folded on BOTH sides of the diff, so a mapping
# can only ever join two spellings of one word.
_JA_SYMBOL_READINGS = {
    "%": "パーセント",
    "％": "パーセント",
    "℃": "ど",
    "￥": "えん",
    "¥": "えん",
    "＄": "どる",
    "$": "どる",
    "×": "かける",
    "＋": "ぷらす",
}


def _ja_sound_key(text):
    """
    A Japanese token -> hiragana sound key, with symbols spelled out.

    kata2hira folds a katakana surface to its sound (ワクワク -> わくわく)
    and leaves kanji alone; the alias pass then spells out the symbols an
    engine emits in place of a spoken loanword, which is how the book's
    パーセント and an engine's %セ reach one comparable key.
    """
    folded = "".join(_JA_SYMBOL_READINGS.get(ch, ch) for ch in (text or "").strip())
    return jaconv.kata2hira(folded)


def _edit_distance(a, b):
    """
    Levenshtein distance between two sound keys.

    Keys are a handful of characters, so the plain two-row DP is plenty;
    it exists because a ratio hides the fact that one mora of noise on a
    three-mora word (コップ heard as コッピ) lands at 0.67 while the same
    one mora on a long word lands above 0.85 -- the edit count is what
    says "one mora", whatever the length.
    """
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (ca != cb),
                )
            )
        previous = current
    return previous[-1]


def _make_key_fn(language):
    """
    Return token -> comparable diff key, with the parser resolved once.

    Japanese compares kana readings, so 良い read as いい still matches;
    Chinese languages fold both sides to simplified Han (see
    _simplified_converter), then to the opencc-missing variants and the
    values of Han numeral runs (see _ZH_VARIANT_FOLD and
    _zh_numeral_key); everything else compares lowercased surface forms.
    When no reading is available (e.g. the japanese_reading setting is
    unset) the surface form is used as-is -- folded to hiragana, since a
    kana word is its own reading (see below).
    """
    parser = language.parser
    t2s = _simplified_converter() if _is_chinese_language(language) else None

    def key(token):
        token = _clean_token(token)
        if not token:
            return ""
        if is_japanese_language(language):
            try:
                reading = parser.get_reading(token)
            except Exception:  # pylint: disable=broad-exception-caught
                reading = None
            # The parser answers None for a token that is already kana
            # (Sudachi reports a reading only when it differs from the
            # surface), so the surface is the reading and must be folded
            # too: without that, a book's わくわく never matches the
            # ワクワク an ASR engine returns for the same word, and the
            # two keys share no characters at all (ratio 0.0, a flat
            # miss).  kata2hira leaves kanji alone, so the reading path
            # is unaffected.
            return _ja_sound_key(reading or token)
        try:
            out = parser.get_lowercase(token)
        except Exception:  # pylint: disable=broad-exception-caught
            out = token.lower()
        if t2s is not None:
            out = t2s.convert(out)
            out = "".join(_ZH_VARIANT_FOLD.get(ch, ch) for ch in out)
            out = _zh_numeral_key(out)
        return out

    return key


def _context_keys(tokens, full_text, language, base_key_of):
    """
    Token keys from one contextual parse of the sentence, falling back to
    the per-token base keys.

    The panel's furigana is drawn from a contextual parse of the whole
    sentence (annotate_tokens), and scoring must judge the user against
    the SAME readings: the isolated per-token lookup can pick a different
    morpheme split than the sentence does (香山 is かやま alone but
    こうやま in its sentence), which would grade a correctly-read word
    against a reading the user was never shown.  The transcription side
    runs the same machinery with the heard text as its context, so the
    "heard" furigana and the spoken keys agree as well.

    A token the morphemes cannot rebuild (or a sentence that fails to
    parse) falls back to the base key, per token.
    """
    if not is_japanese_language(language) or not (full_text or "").strip():
        return [base_key_of(t) for t in tokens]
    try:
        morphs = language.parser.get_context_readings(full_text)
    except Exception:  # pylint: disable=broad-exception-caught
        morphs = None
    if not morphs:
        return [base_key_of(t) for t in tokens]
    aligned = _align_context_readings(tokens, morphs)
    if aligned is None:
        return [base_key_of(t) for t in tokens]
    keys = []
    for entry, raw in zip(aligned, tokens):
        reading = (entry.get("reading") or "").strip()
        keys.append(_ja_sound_key(reading) if reading else base_key_of(raw))
    return keys


# Pinyin tone marks -> plain vowel + tone digit.  pypinyin emits marked
# vowels (mā) while pycantonese emits digits (maa1); folding both to
# syllable+digit gives the fuzzy rescue one comparable shape, and keeps
# a tone slip (妈 mā read as 骂 mà) eligible as a near-miss.
_TONE_MARKS = {
    "ā": "a1",
    "á": "a2",
    "ǎ": "a3",
    "à": "a4",
    "ē": "e1",
    "é": "e2",
    "ě": "e3",
    "è": "e4",
    "ī": "i1",
    "í": "i2",
    "ǐ": "i3",
    "ì": "i4",
    "ō": "o1",
    "ó": "o2",
    "ǒ": "o3",
    "ò": "o4",
    "ū": "u1",
    "ú": "u2",
    "ǔ": "u3",
    "ù": "u4",
    "ǖ": "v1",
    "ǘ": "v2",
    "ǚ": "v3",
    "ǜ": "v4",
}


def _normalize_reading(reading):
    "A parser reading -> compact sound key (lowercase, digit tones, no spaces)."
    return (
        "".join(_TONE_MARKS.get(ch, ch) for ch in (reading or "").lower()).replace(
            " ", ""
        )
        or None
    )


def _reading_syllables(reading):
    """
    A normalized sound key -> its syllables.

    Jyutping and digit-toned pinyin syllables both end in a tone digit,
    the only digit in a key, so the split needs no dictionary
    (si2jing1waa4 -> [si2, jing1, waa4]).  Raw characters that leaked
    into the key (unromanizable pieces) contribute nothing, which just
    keeps those pairs out of the syllable checks.
    """
    return re.findall(r"[a-z]+\d", reading or "")


def _syllables_contained(needle, haystack):
    """
    True if the needle's syllables all match a contiguous run of the
    haystack's syllables, each pair at least FUZZY_MATCH_RATIO similar.
    """
    if not needle or len(needle) > len(haystack):
        return False
    for start in range(len(haystack) - len(needle) + 1):
        run = haystack[start : start + len(needle)]
        if all(
            difflib.SequenceMatcher(None, a, b).ratio() >= FUZZY_MATCH_RATIO
            for a, b in zip(needle, run)
        ):
            return True
    return False


def _make_sound_fn(language):
    """
    Return token -> normalized reading candidates for the fuzzy rescue,
    or None.

    The diff keys for Chinese are Han surface forms, so a misread
    character is graphically unrelated to the target and scores a flat
    miss.  The rescue re-judges such a pair through the parser's own
    readings -- jyutping for Cantonese, pinyin for Mandarin -- so 你 read
    as 李 (nei5/lei5) is the misread it sounds like, not a skipped word.

    Thai groups with them: its keys are surface Thai too, and a
    differently spelled misread of the same word shares nothing.  The
    rescue goes through the parser's get_reading_key, the digit-toned
    RTGS form (ครับ -> khrap4), which compares byte for byte with the
    toned keys _normalize_reading already produces.

    The parser may offer several readings per token (get_readings): a
    dictionary's single pick can be the wrong sense of a polyphone (阿
    filed under o1, while the name prefix is aa3), which would score a
    correctly pronounced word a flat miss.  Pairs are judged on their
    most similar candidate; with no get_readings, the plain
    get_reading answer is the only candidate.
    """
    if not _is_chinese_language(language) and not is_thai_language(language):
        return None
    parser = language.parser
    readings_of = getattr(parser, "get_readings", None)
    # Only Thai answers a key today; an old Thai plugin without the
    # method keeps its former (no-rescue) behaviour because the key
    # path answers [] and the surface diff is unchanged.
    reading_key_of = (
        getattr(parser, "get_reading_key", None) if is_thai_language(language) else None
    )

    def sound(token):
        token = _clean_token(token)
        if not token:
            return []
        if reading_key_of is not None:
            try:
                raw = reading_key_of(token)
            except Exception:  # pylint: disable=broad-exception-caught
                raw = None
            if raw:
                key = _normalize_reading(raw)
                return [key] if key else []
            return []
        if readings_of is not None:
            try:
                raw = readings_of(token)
            except Exception:  # pylint: disable=broad-exception-caught
                raw = None
            if raw:
                out = []
                for r in raw:
                    key = _normalize_reading(r)
                    if key and key not in out:
                        out.append(key)
                if out:
                    return out
        try:
            reading = parser.get_reading(token)
        except Exception:  # pylint: disable=broad-exception-caught
            reading = None
        key = _normalize_reading(reading)
        return [key] if key else []

    return sound


def compare_tokens(
    original_tokens,
    spoken_text,
    language,
    spoken_tokens=None,
    original_full_text=None,
    isolated_word=False,
):
    """
    Diff the user's transcription against the sentence's word tokens.

    original_tokens: the sentence's word spans' data-text, in DOM order
      (the ground truth the verdict indexes are aligned against).
    spoken_text: raw whisper transcription of the user's recording.
    spoken_tokens: optional pre-parsed transcription tokens (from
      _spoken_tokens); the caller may already have them for the furigana
      annotation and re-parsing would only repeat the parser work.
    original_full_text: the sentence the tokens belong to, when the
      client sent it.  Japanese keys are then read in sentence context
      (see _context_keys), judging the user against the readings the
      panel actually displays; without it the isolated per-token
      readings are used, as before.
    isolated_word: the caller declares this take IS one word, not a
      sentence of one word (the picture deck's "say this word" cards).
      The per-pair thresholds below assume neighbouring words
      disambiguate the engine's spelling, which an isolated clip has
      none of, so such a take is graded on whole-string similarity
      instead -- see the single-word pass before the score.

    Returns {
      "statuses": [STATUS_* per original token],
      "spoken_for_fuzzy": {original index: spoken token},
      "spoken_for_miss": {original index: spoken token}, for pairs that
        were too far apart to count as a near-miss: the word was
        attempted, so the panel can still show what was heard.  A word
        that was never spoken at all has no counterpart and no entry.
      "spoken_kana": {spoken index: sentence's kana token}, for a spoken
        word that scored as a match because the sentence prints it in
        kana and the engine wrote it in kanji (see
        _same_word_across_script).  The kanji's own dictionary reading is
        a different one -- 私 is filed at わたくし -- so the panel must
        show the kana the learner actually said instead of annotating
        the word with a reading nobody produced.
      "extras": [spoken tokens that aren't part of the sentence],
      "matched": int, "fuzzy": int, "total": int,
      "spoken_count": int, "score": 0-100,
    }

    Tokens without any letter/digit (punctuation, on either side) are
    never scored and get STATUS_SKIP, so parser quirks that attach or
    tag punctuation cannot skew the verdicts.  A Japanese dialogue
    label (Ａ/Ｂ) is skipped the same way: nobody reads it aloud, and
    charging the take for it docks every attempt at the same sentence
    (see _is_speaker_label).
    """
    statuses = [STATUS_MISS] * len(original_tokens)
    result = {
        "statuses": statuses,
        "spoken_for_fuzzy": {},
        "spoken_for_miss": {},
        "spoken_kana": {},
        "extras": [],
        "matched": 0,
        "fuzzy": 0,
        "total": 0,
        "spoken_count": 0,
        "score": 100,
    }

    base_key_of = _make_key_fn(language)
    sound_of = _make_sound_fn(language)
    is_japanese = is_japanese_language(language)
    is_zh = _is_chinese_language(language)
    spoken = (
        spoken_tokens
        if spoken_tokens is not None
        else _spoken_tokens(spoken_text, language)
    )
    result["spoken_count"] = len(spoken)

    if not original_tokens:
        return result

    orig_keys = _context_keys(
        original_tokens, original_full_text, language, base_key_of
    )
    # The transcription is a sentence too: its keys follow the same
    # contextual parse the "heard" furigana is drawn from, so a word the
    # engine kanji-ized is judged by the reading the panel shows the
    # user, not by an isolated dictionary lookup.
    spoken_keys = _context_keys(spoken, spoken_text, language, base_key_of)

    # Punctuation-only or empty original tokens (parser quirks,
    # rendering artifacts) can never be spoken; skip them entirely --
    # no mark, and out of the score.
    scored = []
    for i, k in enumerate(orig_keys):
        raw = _clean_token(original_tokens[i])
        if k and _has_word_chars(raw) and not _is_speaker_label(raw, language):
            scored.append(i)
        else:
            statuses[i] = STATUS_SKIP
    keyed = [orig_keys[i] for i in scored]
    result["total"] = len(keyed)

    def align_replace(i1, i2, j1, j2):
        """
        Pair a replace block positionally; near-matches become misreads.

        Before the positional pairing, absorb tokenization drift: a word
        spoken correctly can come back split or merged (the page's term
        見たい vs the parser's 見 + たい), which positional pairing alone
        scores as a miss plus a bogus extra.  When one side of the block
        is a single token and exactly the join of the other side's keys,
        the word was said right.

        The same drift can re-cut several words at once: SenseVoice may
        answer the sentence's 呢 + 個 + 係 + 阿樂 with the parser's 呢个
        + 系阿乐.  Scan for points where the joined keys from both sides
        meet; each such run was spoken correctly and is a match, and
        only the genuinely different remainder is paired positionally.

        The pairing is 1:1, so a word inside a spoken chunk that covered
        several words at once (侍應話 heard as the name 史英華) has no
        counterpart of its own; those left behind get a final
        containment pass before being called misses.
        """
        if i2 - i1 == 1 and j2 - j1 > 1 and keyed[i1] == "".join(spoken_keys[j1:j2]):
            statuses[scored[i1]] = STATUS_MATCH
            return
        if j2 - j1 == 1 and i2 - i1 > 1 and spoken_keys[j1] == "".join(keyed[i1:i2]):
            for k in range(i1, i2):
                statuses[scored[k]] = STATUS_MATCH
            return

        oi, si = i1, j1
        while oi < i2 and si < j2:
            no, ns = oi, si
            ojoin, sjoin = "", ""
            while (no < i2 or ns < j2) and not (ojoin and ojoin == sjoin):
                if len(ojoin) <= len(sjoin) and no < i2:
                    ojoin += keyed[no]
                    no += 1
                elif ns < j2:
                    sjoin += spoken_keys[ns]
                    ns += 1
                else:
                    ojoin += keyed[no]
                    no += 1
            if not (ojoin and ojoin == sjoin):
                # The joins never meet: a real difference.  Pair the
                # rest positionally, as if the block had no drift.
                break
            for k in range(oi, no):
                statuses[scored[k]] = STATUS_MATCH
            oi, si = no, ns

        n = min(i2 - oi, j2 - si)
        for k in range(n):
            okey, skey = keyed[oi + k], spoken_keys[si + k]
            # The heard chunk contains the word's key verbatim: the word
            # was said, with the engine gluing extra material around it
            # (Japanese こうやま transcribed as the non-word 紅う山, whose
            # reading wraps the kana; Chinese 馀里 answered as the
            # parser's single token 余里, which wraps the single-char
            # words).  A Han character is a whole word, so containment
            # counts for it alone; a single Japanese mora is not, and a
            # latin letter even less.
            if okey in skey and ((is_japanese and len(okey) > 1) or (is_zh and okey)):
                statuses[scored[oi + k]] = STATUS_MATCH
                continue
            # The engine kanji-ized a word the book prints in kana, so
            # the two keys hold different valid readings of one word
            # (わたし vs 私's わたくし); the word itself was said right.
            if _same_word_across_script(
                original_tokens[scored[oi + k]], spoken[si + k], language
            ):
                statuses[scored[oi + k]] = STATUS_MATCH
                result["spoken_kana"][si + k] = _clean_token(
                    original_tokens[scored[oi + k]]
                )
                continue
            threshold = FUZZY_MATCH_RATIO_JA if is_japanese else FUZZY_MATCH_RATIO
            # A rescue can prove the sound was said exactly (a homophone
            # transcription, or the cognate written in the wrong script);
            # such a pair is a match, not the near-miss the rescues
            # otherwise cap at.
            exact_sound = False
            ratio = difflib.SequenceMatcher(None, okey, skey).ratio()
            if ratio < threshold and is_japanese:
                # Voicing is the one difference a ratio of 0 hides:
                # か heard as が is a near-miss, not a different word.
                voiced = difflib.SequenceMatcher(
                    None, _strip_dakuten(okey), _strip_dakuten(skey)
                ).ratio()
                if voiced >= threshold:
                    ratio = voiced
                if ratio < threshold and _HANGUL_RE.search(skey):
                    # Korean leakage (see _hangul_to_romaja): the heard
                    # form's romaja against the reading's romaji judges
                    # 先輩 せんぱい heard as 선배 the near-miss it sounds
                    # like (senpai vs seonbae), not a flat miss.
                    romaji = jaconv.kana2alphabet(okey)
                    if romaji:
                        ratio = difflib.SequenceMatcher(
                            None, romaji, _hangul_to_romaja(skey)
                        ).ratio()
                        exact_sound = ratio >= 1.0
            elif ratio < threshold and sound_of is not None:
                # A Chinese misread is a different character and a Thai
                # one a differently spelled homophone, so the surface
                # forms share nothing; re-judge the pair on the parser's
                # romanization before calling it a skip.  Pairs are
                # judged on their most similar readings: the dictionary
                # pick can be the wrong polyphone sense (阿 o1 vs the
                # name-prefix aa3).  An IDENTICAL reading is no
                # near-miss at all: the engine cannot tell homophones
                # apart (观潮 guan1chao2 answered as 官潮), so the sound
                # was right.
                best = 0.0
                for oread in sound_of(original_tokens[scored[oi + k]]):
                    for sread in sound_of(spoken[si + k]):
                        voiced = difflib.SequenceMatcher(None, oread, sread).ratio()
                        if voiced > best:
                            best = voiced
                if best >= threshold:
                    ratio = best
                    exact_sound = best >= 1.0
            if (
                ratio < threshold
                and okey.isdigit()
                and skey.isdigit()
                and (okey.startswith(skey) or skey.startswith(okey))
            ):
                # Partial numeric capture: the engine wrote 二 0 for a
                # spoken 二千 -- some digits landed, some did not.  An
                # attempt on the number, not a different word.
                ratio = FUZZY_MATCH_RATIO
            if ratio >= threshold:
                orig_index = scored[oi + k]
                if exact_sound:
                    statuses[orig_index] = STATUS_MATCH
                else:
                    statuses[orig_index] = STATUS_FUZZY
                    result["spoken_for_fuzzy"][orig_index] = spoken[si + k]
            else:
                # Too far apart to be a near-miss, but the pair still has a
                # counterpart: showing it tells the learner what they
                # actually said, which is the point of the readout (the
                # panel draws it as "-> heard" on the word).
                result["spoken_for_miss"][scored[oi + k]] = spoken[si + k]

        # A last pass for the words the 1:1 pairing left behind.  The
        # spoken side can cover several sentence words with one chunk
        # that is not the exact join of their keys -- the drift runs
        # above need every piece to agree -- because SenseVoice glues
        # adjacent words into one token: 侍應話 heard as the name 史英華,
        # or 拍手 + 大聲笑 as the non-word 拍笑大聲笑.  A left-behind word
        # whose key occurs verbatim inside one of the block's spoken
        # tokens was said as-is; one whose syllables occur there was at
        # least attempted.  Verbatim claims are tracked per spoken token
        # so two left-behind words cannot share the same characters.
        claimed = {j: [] for j in range(j1, j2)}
        # Spoken tokens a left-behind word was re-cut out of: they are
        # part of a word now, so they are not "also heard" material.
        recut_from = set()
        for k in range(i1, i2):
            orig_index = scored[k]
            if statuses[orig_index] != STATUS_MISS:
                continue
            okey = keyed[k]
            oreads = sound_of(original_tokens[orig_index]) if sound_of else []
            for j in range(j1, j2):
                skey = spoken_keys[j]
                if not skey:
                    continue
                if _same_word_across_script(
                    original_tokens[orig_index], spoken[j], language
                ):
                    statuses[orig_index] = STATUS_MATCH
                    result["spoken_for_miss"].pop(orig_index, None)
                    result["spoken_kana"][j] = _clean_token(original_tokens[orig_index])
                    break
                hit = False
                if len(okey) > 1 or (is_zh and okey):
                    # A multi-char key, or any Chinese one: a Han
                    # character is a whole word, so its verbatim
                    # occurrence inside a glued chunk is the word said.
                    pos = skey.find(okey)
                    while pos != -1:
                        span = (pos, pos + len(okey))
                        if all(
                            pos >= end or pos + len(okey) <= start
                            for start, end in claimed[j]
                        ):
                            claimed[j].append(span)
                            hit = True
                            break
                        pos = skey.find(okey, pos + 1)
                if hit:
                    statuses[orig_index] = STATUS_MATCH
                    # This pass can rescue a word the positional pairing
                    # had recorded as a miss: drop the miss readout, or
                    # the payload would claim a green word was misheard.
                    result["spoken_for_miss"].pop(orig_index, None)
                    break
                sreads = sound_of(spoken[j]) if sound_of else []
                for oread in oreads:
                    osyls = _reading_syllables(oread)
                    if not osyls:
                        continue
                    if any(
                        _syllables_contained(osyls, _reading_syllables(sread))
                        for sread in sreads
                    ):
                        statuses[orig_index] = STATUS_FUZZY
                        result["spoken_for_fuzzy"][orig_index] = spoken[j]
                        result["spoken_for_miss"].pop(orig_index, None)
                        hit = True
                        break
                if hit:
                    break
            if statuses[orig_index] != STATUS_MISS:
                continue
            # The engine can also re-cut one sentence word into several
            # morphemes of its own: the page's term としました comes back
            # as と + し + まし + た.  A run of still-unpaired spoken
            # tokens whose keys join to exactly this word's key is the
            # word, spoken as-is.  Only the unpaired tail is considered:
            # a token the positional pairing already gave to another
            # word belongs to that word.  Exact join only -- a run that
            # merely sounds close is the near-miss pass's business.
            for start in range(si + n, j2):
                if start in recut_from:
                    continue
                joined = ""
                for end in range(start, j2):
                    joined += spoken_keys[end]
                    if len(joined) > len(okey):
                        break
                    if end <= start or joined != okey:
                        continue
                    if any(j in recut_from for j in range(start, end + 1)):
                        break
                    statuses[orig_index] = STATUS_MATCH
                    recut_from.update(range(start, end + 1))
                    # The positional pairing handed this word a
                    # counterpart; that token is material the engine
                    # added, not the word itself, so it joins the
                    # "also heard" list instead of the word's readout.
                    dropped = result["spoken_for_miss"].pop(orig_index, None)
                    if dropped is not None:
                        result["extras"].append(dropped)
                    break
                if statuses[orig_index] != STATUS_MISS:
                    break

        # Spoken tokens without an original counterpart are extras.
        result["extras"].extend(
            spoken[j] for j in range(si + n, j2) if j not in recut_from
        )

    matcher = difflib.SequenceMatcher(a=keyed, b=spoken_keys, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(i1, i2):
                statuses[scored[k]] = STATUS_MATCH
        elif tag == "replace":
            align_replace(i1, i2, j1, j2)
        elif tag == "insert":
            result["extras"].extend(spoken[j1:j2])
        # "delete": original tokens never spoken -- stay misses.

    # A one-word take (the picture deck's "say this word" cards) is
    # graded against the whole heard string: with no neighbouring words
    # to disambiguate, the per-pair thresholds above are tuned for
    # words inside a sentence and call one mora of engine noise a
    # different word.  An edit count separates the two cleanly -- the
    # same word with an inserted small kana, a dropped ー or a voiced
    # ending is one edit away at any word length.
    #
    # Only on the caller's say-so: わたし heard as わたくし is one edit
    # apart too, and inside a sentence that stays the near-miss it is --
    # a different word form the learner really needs to see flagged.
    if isolated_word and result["total"] == 1:
        wanted = keyed[0]
        heard_forms = [k for k in ["".join(spoken_keys)] + spoken_keys if k]
        best = max(
            (
                difflib.SequenceMatcher(None, wanted, form).ratio()
                for form in heard_forms
            ),
            default=0.0,
        )
        result["word_ratio"] = round(best, 3)
        for form in heard_forms:
            if len(wanted) < SINGLE_WORD_MIN_MORAE:
                break
            edits = _edit_distance(wanted, form)
            if edits == 0 or edits > SINGLE_WORD_MAX_EDITS:
                continue
            # Voicing alone is the one difference the pair rescues above
            # already refuse to call exact (クラス heard as グラス): the
            # learner may well have said the other word, and a one-word
            # card has nothing else to judge it by.
            if _strip_dakuten(wanted) == _strip_dakuten(form):
                continue
            statuses[scored[0]] = STATUS_MATCH
            # The near-miss / miss readouts sat beside the old verdict;
            # the word is green now, so they must not ship.
            result["spoken_for_fuzzy"].pop(scored[0], None)
            result["spoken_for_miss"].pop(scored[0], None)
            break

    result["matched"] = sum(1 for s in statuses if s == STATUS_MATCH)
    result["fuzzy"] = sum(1 for s in statuses if s == STATUS_FUZZY)
    # Near-misses get half credit: the word was recognisably attempted.
    if result["total"] > 0:
        result["score"] = round(
            100 * (result["matched"] + 0.5 * result["fuzzy"]) / result["total"]
        )
    return result


# ---------------------------------------------------------------------------
# Background task machinery.
#
# Scoring runs on a daemon thread instead of in the request: the first
# transcription loads the whisper model (hundreds of MB, possibly
# downloaded on the spot), which is far beyond any reverse proxy's
# timeout.  The POST returns a task_id immediately and the reading page
# polls task_status.
# ---------------------------------------------------------------------------

_TASKS = {}
_TASKS_LOCK = threading.Lock()
_TASK_TTL_SECONDS = 10 * 60  # terminal tasks stay queryable for 10 minutes


def _set_task(task_id, state, result=None, error=None):
    with _TASKS_LOCK:
        _TASKS[task_id] = {
            "state": state,
            "result": result,
            "error": error,
            "ts": time.time(),
        }


def purge_finished_tasks():
    "Drop terminal tasks past the TTL so the registry stays small."
    cutoff = time.time() - _TASK_TTL_SECONDS
    with _TASKS_LOCK:
        stale = [
            tid
            for tid, t in _TASKS.items()
            if t["state"] in ("finished", "error") and t["ts"] < cutoff
        ]
        for tid in stale:
            del _TASKS[tid]


def transcription_available(language):
    """
    True when some engine can transcribe this language: SenseVoice for
    its trained languages (zh/yue/en/ja/ko, installed AND model on
    disk), faster-whisper otherwise and as the fallback.  The same
    order _run_task uses, so a True here means a take will actually
    score; the review queue gates its shadowing cards on it.
    """
    if sensevoice.lang_code_for(language) is not None and sensevoice.available():
        return True
    return whisper_status()["installed"]


def persist_attempt(
    language_id,
    score,
    source="read",
    book_id=None,
    sentence=None,
    duration=None,
    tokens_per_min=None,
    engine=None,
    tokens_statuses=None,
):
    """
    Store one finished take.  Runs inside the caller's app context and
    commits: the background task is the only writer and a failed write
    must not lose the score it just computed -- the task result is
    already stored when this runs.
    """
    attempt = ShadowAttempt(
        language_id=language_id,
        book_id=book_id,
        source=source if source in ("read", "review") else "read",
        sentence=sentence,
        score=int(score or 0),
        duration=duration,
        tokens_per_min=tokens_per_min,
        engine=engine,
        tokens=json.dumps(tokens_statuses or [], ensure_ascii=False),
        created=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.session.add(attempt)
    db.session.commit()


def mark_word_for_review(session, language, text):
    """
    One click on a misread word: put it into the learning pile so the
    review queue picks it up on the next sync.

    A new or unknown (0) term becomes status 1 (learning -> auto-admitted
    by lute.review.enqueue).  A word already in learning statuses 1-5 is
    already queued material, so it is left alone; ignored (98) and
    well-known (99) words are never demoted silently -- a misclick on a
    name or a truly known word should not rewrite the user's text
    highlighting -- and are reported as such.

    Returns {"outcome": created|promoted|learning|known|invalid,
    "term_id", "term_status"}.
    """
    from lute.term.model import (  # pylint: disable=import-outside-toplevel
        Repository,
    )

    text = _clean_token(text)
    if not text or not _has_word_chars(text):
        return {"outcome": "invalid", "term_id": None, "term_status": None}

    repo = Repository(session)
    term = repo.find_or_new(language.id, text)
    if term.id is None:
        term.status = 1
        outcome = "created"
    elif term.status == 0:
        term.status = 1
        outcome = "promoted"
    elif 1 <= term.status <= 5:
        outcome = "learning"
    else:
        return {
            "outcome": "known",
            "term_id": term.id,
            "term_status": term.status,
        }
    repo.add(term)
    repo.commit()
    return {"outcome": outcome, "term_id": term.id, "term_status": term.status}


def start_task(
    app,
    audio_path,
    language_id,
    tokens,
    model_size,
    username=None,
    full_text=None,
    source="read",
    book_id=None,
    isolated_word=False,
):
    """
    Register and launch a background scoring task.

    audio_path is a temp file (already on disk); the task deletes it.
    username is the requesting user (multi-user mode); the task thread
    re-enters that user's scope so its db access lands on the user's
    own sqlite file.  full_text is the sentence the tokens belong to
    (Japanese reads its keys in context -- see compare_tokens).
    source/book_id describe where the take came from ("read" page or
    "review" card, and the book on the reading page) and land on the
    persisted attempt.  isolated_word marks a clip that is one word by
    itself (a picture-deck speaking card) rather than a sentence, which
    changes how the diff grades it -- see compare_tokens.  Returns the
    task_id.
    """
    purge_finished_tasks()
    task_id = uuid.uuid4().hex
    _set_task(task_id, "queued")
    thread = threading.Thread(
        target=_run_task,
        args=(
            app,
            task_id,
            audio_path,
            language_id,
            tokens,
            model_size,
            username,
            full_text,
            source,
            book_id,
            isolated_word,
        ),
        daemon=True,
    )
    thread.start()
    return task_id


def _run_task(
    app,
    task_id,
    audio_path,
    language_id,
    tokens,
    model_size,
    username,
    full_text=None,
    source="read",
    book_id=None,
    isolated_word=False,
):
    "Thread body: transcribe, diff, store the result. Cleans its temp file."
    try:
        # user_scope is a no-op in single-user mode (username=None); in
        # multi-user mode the ContextVar does not cross threads, so the
        # scope must be re-set here or the db creator raises.
        with app.app_context(), mu_context.user_scope(username):
            lang = LanguageRepository(db.session).find(language_id)
            if lang is None:
                raise RuntimeError("language not found")
            # Two states, because they mean different waits: a cold
            # model load (possibly a several-hundred-MB download) can
            # dwarf the transcription itself, and the reading page says
            # which one it is waiting on.  On a warm cache this is a
            # dictionary lookup and the state flips immediately.
            #
            # Engine choice: SenseVoice-Small is the primary engine for
            # zh/yue/en/ja/ko (faster than whisper, and the only engine
            # trained on Cantonese); whisper covers the other languages
            # and any SenseVoice outage.
            sv_lang = sensevoice.lang_code_for(lang)
            if sv_lang is not None and sensevoice.available():
                engine = "sensevoice"
                _set_task(task_id, "loading_model")
                try:
                    sensevoice.ensure_model_downloaded()
                except Exception as e:  # pylint: disable=broad-exception-caught
                    raise RuntimeError(
                        f"could not download the SenseVoice model: {e}"
                    ) from e
                _set_task(task_id, "transcribing")
                text, duration = sensevoice.transcribe_clip(audio_path, sv_lang)
            else:
                engine = "whisper"
                _set_task(task_id, "loading_model")
                try:
                    _load_model(model_size)
                except Exception as e:  # pylint: disable=broad-exception-caught
                    raise RuntimeError(
                        f"could not load the whisper model '{model_size}': {e}  "
                        "(If this was a network timeout downloading the model, set "
                        "HF_ENDPOINT=https://hf-mirror.com in the server environment "
                        "and retry.)"
                    ) from e
                _set_task(task_id, "transcribing")
                text, duration = transcribe_clip(
                    audio_path, whisper_lang_code(lang), model_size
                )
            if not (text or "").strip():
                raise RuntimeError("no speech detected in the recording")
            # A nearly silent clip still gets an answer out of the engine
            # -- a fragment -- which scores as a wrong reading.  The
            # learner said the word; the microphone is what failed, so
            # say that instead of grading the fragment.
            peak = sensevoice.peak_amplitude(audio_path)
            if peak is not None and peak < SILENT_CLIP_PEAK:
                raise RuntimeError(
                    "the recording is silent (peak "
                    f"{peak:.4f}) -- check the microphone the browser "
                    "picked and the system input volume"
                )
            # A muffled take is the other half of the same problem: the
            # clip has plenty of level (the click that starts the take is
            # broadband) but no voice above the fundamentals, so the
            # engine answers a whole word with one mora.  Same verdict --
            # it is the capture, not the reading -- and the same advice.
            band_ratio = sensevoice.voice_band_ratio(audio_path)
            if band_ratio is not None and band_ratio < MUFFLED_CLIP_RATIO:
                raise RuntimeError(
                    "the recording has almost no voice in it (high-band "
                    f"energy {band_ratio:.5f}) -- the microphone the "
                    "browser picked is probably muted, covered, or not the "
                    "one being spoken into"
                )
            # Display-side script restore: a traditional book sentence
            # gets its transcription back in traditional Han (SenseVoice
            # emits simplified even for Cantonese).  Scoring is
            # unaffected -- the diff keys fold to simplified regardless.
            text = _match_book_script(text, tokens, lang)
            spoken_tokens = _spoken_tokens(text, lang)
            comparison = compare_tokens(
                tokens,
                text,
                lang,
                spoken_tokens=spoken_tokens,
                original_full_text=full_text,
                isolated_word=isolated_word,
            )
            rate = None
            if duration and duration > 0:
                rate = round(comparison["spoken_count"] / (duration / 60.0), 1)
            # Display-side kana restore, the Japanese counterpart of the
            # Han one above: the panel shows the word in the script the
            # book used for it.  Applied to the display fields only --
            # scoring folds kana on both sides regardless, so the
            # verdicts are the same either way.
            restore_kana = _kana_script_restorer(tokens, lang)
            result = {
                "transcription": text,
                # Which engine produced the transcription ("sensevoice"
                # or "whisper") -- diagnostic, not scored.
                "engine": engine,
                # Client-displayable warning for a language the chosen
                # engine transcribes poorly (Cantonese via whisper comes
                # back as Mandarin); None most of the time.
                "language_note": (
                    whisper_language_note(lang) if engine == "whisper" else None
                ),
                # The "heard" sentence, tokenised and annotated with
                # furigana readings so the panel can render and pronounce
                # it word by word (same as the original sentence).  The
                # transcription itself is the reading context.
                "transcription_tokens": annotate_tokens(
                    [restore_kana(t) for t in spoken_tokens], lang, full_text=text
                ),
                "statuses": comparison["statuses"],
                "spoken_for_fuzzy": {
                    str(k): restore_kana(v)
                    for k, v in comparison["spoken_for_fuzzy"].items()
                },
                "spoken_for_miss": {
                    str(k): restore_kana(v)
                    for k, v in comparison["spoken_for_miss"].items()
                },
                "extras": [restore_kana(t) for t in comparison["extras"]],
                "score": comparison["score"],
                "matched": comparison["matched"],
                "fuzzy": comparison["fuzzy"],
                "total": comparison["total"],
                "duration": round(duration or 0.0, 2),
                "tokens_per_minute": rate,
                "token_kind": "morpheme" if is_japanese_language(lang) else "word",
            }
            if "word_ratio" in comparison:
                # One-word take: how close the heard string was to the
                # word.  Diagnostic, and the knob a caller can tune on.
                result["word_ratio"] = comparison["word_ratio"]
            # "Why was a correct reading graded wrong?" has no answer
            # after the fact unless the heard text is on record: the
            # take is not persisted with it, and the temp audio is
            # deleted below.  A take with a low score -- or with a word
            # the diff only called a near-miss -- gets one line naming
            # what the engine heard, so a word that is never graded
            # green can be diagnosed from the log alone (book 967's
            # 直樹 came back as ナキ four takes running, and the one
            # take above the logging threshold left no trace of it).
            if comparison["score"] < 68 or comparison["fuzzy"]:
                logging.getLogger(__name__).warning(
                    "shadowing take: source=%s engine=%s score=%s "
                    "matched=%s fuzzy=%s total=%s peak=%s hf=%s heard=%r wanted=%r",
                    source,
                    engine,
                    comparison["score"],
                    comparison["matched"],
                    comparison["fuzzy"],
                    comparison["total"],
                    "-" if peak is None else f"{peak:.4f}",
                    "-" if band_ratio is None else f"{band_ratio:.5f}",
                    text[:80],
                    "".join(_clean_token(t) for t in tokens)[:80],
                )
            if comparison["score"] < 68:
                # Speech this quiet decodes as a fragment of itself, so
                # the low score is the input level talking, not the
                # reading.  Say which, or the learner retries forever.
                if peak is not None and peak < QUIET_CLIP_PEAK:
                    raise RuntimeError(
                        "the recording is too quiet for the engine "
                        f"(peak {peak:.4f}) -- check the microphone the "
                        "browser picked and the system input volume"
                    )
            # A word the engine wrote in kanji for a kana word in the
            # sentence was scored against that kana (see
            # _same_word_across_script), so annotate it with the kana the
            # learner actually said.  The kanji's own dictionary reading
            # would label 私 as わたくし -- a reading nobody produced, and
            # the one that used to cost the word half credit.  Tokens
            # without a reading carry none on purpose (the japanese_reading
            # setting is off), so they stay unannotated.
            for index, kana in comparison["spoken_kana"].items():
                if 0 <= index < len(result["transcription_tokens"]):
                    entry = result["transcription_tokens"][index]
                    if entry["reading"]:
                        entry["reading"] = _reading_in_the_lines_script(
                            entry["reading"], kana
                        )
            _set_task(task_id, "finished", result=result)
            # The take is history: persist it (best-effort -- a failed
            # write must not turn a scored take into an error page).
            try:
                persist_attempt(
                    language_id,
                    comparison["score"],
                    source=source,
                    book_id=book_id,
                    sentence=full_text or "".join(_clean_token(t) for t in tokens),
                    duration=round(duration or 0.0, 2),
                    tokens_per_min=rate,
                    engine=engine,
                    tokens_statuses=[
                        {"text": restore_kana(t), "status": result["statuses"][i]}
                        for i, t in enumerate(tokens)
                    ],
                )
            except Exception:  # pylint: disable=broad-exception-caught
                logging.getLogger(__name__).warning(
                    "could not persist the shadowing attempt", exc_info=True
                )
                db.session.rollback()
    except Exception as e:  # pylint: disable=broad-exception-caught
        logging.getLogger(__name__).warning(
            "shadowing transcription task failed: %s", e
        )
        _set_task(task_id, "error", error=str(e))
    finally:
        try:
            os.remove(audio_path)
        except OSError:
            pass


def task_status(task_id):
    "Poller payload: {state, result, error} or state=unknown for lost ids."
    with _TASKS_LOCK:
        t = _TASKS.get(task_id)
        if t is None:
            return {"state": "unknown", "result": None, "error": None}
        return {
            "state": t["state"],
            "result": t["result"],
            "error": t["error"],
        }

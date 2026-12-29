"""
Data for the insight word galaxy.

The galaxy is the Word Atlas galaxy, driven by the same dataset the
Picture vocabulary plugin (lute-picwords) ships: every word is a star,
unlearned words are stardust, words the learner is studying are lit and
mastered words blaze.  The plugin package owns the vocabulary, topic
labels and illustration catalog; this module only joins that data with
Song's own ``words`` / ``reviewcards`` rows.

Anything unavailable (plugin not installed, language without a dataset,
empty dataset) returns a valid payload with ``supported: False`` /
``empty: True`` so the page can say what is missing instead of raising.
"""

from __future__ import annotations

from flask import current_app, has_app_context, url_for
from sqlalchemy import text

from lute.models.language import Language

# A dataset where at least this share of words carries a topic uses
# topic arms (the Word Atlas layout).  Japanese only tags part of its
# list and ko/zh/ru/es carry no topics at all; those fall back to one
# arm per level so a single "uncategorised" arm never swallows the map.
TOPIC_COVERAGE_MIN = 0.9

# Aligns with word-atlas `isMastered`: a Review-state card whose
# stability has reached 21 days.
MASTERED_STABILITY_DAYS = 21

# Song term statuses.  99 = well known, 98 = ignored.
STATUS_WELL_KNOWN = 99
STATUS_IGNORED = 98
LEARNING_STATUSES = (1, 2, 3, 4, 5)

_ATTR_DEFAULT = {
    "label": "Word Atlas contributors — CC BY 4.0",
    "url": "https://github.com/designfuchen/word-atlas",
    "license": "https://creativecommons.org/licenses/by/4.0/",
}


def language_name(session, lang_id):
    "The display name of a language, or '' if it is gone."
    lang = session.get(Language, lang_id) if lang_id else None
    return (getattr(lang, "name", "") or "") if lang else ""


def _empty_words():
    return {
        "ids": [],
        "texts": [],
        "meanings": [],
        "readings": [],
        "levels": [],
        "arms": [],
        "states": [],
        "images": [],
        "term_ids": [],
    }


def _unsupported(reason, language=""):
    return {
        "supported": False,
        "reason": reason,
        "empty": True,
        "language": language,
        "dataset_key": "",
        "levels": [],
        "arm_mode": "",
        "arms": [],
        "image_base": None,
        "picwords_url": None,
        "attribution": dict(_ATTR_DEFAULT),
        "total": 0,
        "lit": 0,
        "learning": 0,
        "mastered": 0,
        "words": _empty_words(),
    }


def _term_states(session, lang_id):
    """
    [(WoID, WoText, state)] for one language.

    State is the galaxy's 0/1/2: 0 unseen, 1 learning, 2 mastered.
    """
    cards = {}
    card_sql = (
        "select rc.RcWoID, rc.RcState, coalesce(rc.RcStability, 0), "
        "coalesce(rc.RcReps, 0) "
        "from reviewcards rc join words w on w.WoID = rc.RcWoID "
        "where w.WoLgID = :lid and rc.RcCardType = 'recognition'"
    )
    for wo_id, state, stability, reps in session.execute(
        text(card_sql), {"lid": lang_id}
    ).all():
        active = (reps or 0) > 0 or (state or 0) > 0
        mastered = (state or 0) == 2 and (stability or 0) >= MASTERED_STABILITY_DAYS
        prev = cards.get(wo_id, (False, False))
        cards[wo_id] = (prev[0] or active, prev[1] or mastered)

    term_sql = (
        "select WoID, WoText, coalesce(WoStatus, 0) from words "
        "where WoLgID = :lid order by WoID"
    )
    terms = []
    for wo_id, word_text, status in session.execute(
        text(term_sql), {"lid": lang_id}
    ).all():
        status = int(status or 0)
        active, card_mastered = cards.get(wo_id, (False, False))
        if status == STATUS_WELL_KNOWN or card_mastered:
            state = 2
        elif status in LEARNING_STATUSES or active:
            state = 1
        elif status == STATUS_IGNORED:
            state = 0
        else:
            state = 0
        terms.append((int(wo_id), str(word_text or ""), state))
    return terms


def _word_index(vocab, dataset):
    "cleaned, case-folded surface -> dataset word dict."
    index = dataset.get("_index")
    if isinstance(index, dict) and index:
        return index
    index = {}
    for word in dataset.get("words") or []:
        for surface in [word.get("text")] + list(word.get("aliases") or []):
            surface_key = vocab.key(surface)
            if surface_key:
                index.setdefault(surface_key, word)
    dataset["_index"] = index
    return index


def _arm_config(vocab, dataset):
    """
    (arm_mode, arms, word_arm_lookup, levels).

    ``arms`` is [{"key", "label"}], ``word_arm_lookup`` maps a word's
    raw topic / level value to its arm index.
    """
    words = dataset.get("words") or []
    levels = list(dataset.get("levels") or [])
    if not levels:
        seen = []
        for word in words:
            level = word.get("level")
            if level and level not in seen:
                seen.append(level)
        levels = seen

    topics = dataset.get("topics") or {}
    topic_keys = list(topics.keys()) if isinstance(topics, dict) else []
    total = len(words)
    tagged = 0
    if topic_keys and total:
        for word in words:
            if str(word.get("topic") or "") in topics:
                tagged += 1
    if topic_keys and total and tagged / total >= TOPIC_COVERAGE_MIN:
        arms = [
            {"key": key, "label": (vocab.topic_label(dataset, key) or topics[key])}
            for key in topic_keys
        ]
        lookup = {key: idx for idx, key in enumerate(topic_keys)}
        return "topic", arms, lookup, levels

    arms = [{"key": level, "label": str(level)} for level in levels]
    lookup = {level: idx for idx, level in enumerate(levels)}
    return "level", arms, lookup, levels


def _image_base(dataset_key):
    "URL prefix for the plugin's image route, or None when it is absent."
    if not dataset_key or not has_app_context():
        return None
    try:
        if "picwords" in current_app.blueprints:
            base = url_for("picwords.index").rstrip("/")
            return f"{base}/img/{dataset_key}/"
    except Exception:  # pylint: disable=broad-except
        return None
    return None


def galaxy_data(session, lang_id):
    """
    The full galaxy payload for one language.

    Words come from the Picture vocabulary dataset (all of it, so
    unseen words can be drawn as stardust); states come from Song's
    words/reviewcards rows.  Compact column arrays keep ~7k words small
    enough for one JSON response.
    """
    lang = session.get(Language, lang_id) if lang_id else None
    if lang is None:
        return _unsupported("no_language")

    try:
        from lute_picwords import vocab  # pylint: disable=import-outside-toplevel
    except Exception:  # pylint: disable=broad-except
        return _unsupported("no_picwords", getattr(lang, "name", "") or "")

    entry = vocab.catalog_entry_for(lang)
    dataset = None
    if entry is not None and entry.get("dataset"):
        try:
            dataset = vocab.load_dataset(entry["dataset"])
        except Exception:  # pylint: disable=broad-except
            dataset = None
    if not entry or not dataset:
        return _unsupported("no_dataset", getattr(lang, "name", "") or "")

    words = list(dataset.get("words") or [])
    if not words:
        payload = _unsupported("empty_dataset", getattr(lang, "name", ""))
        payload["supported"] = True
        payload["reason"] = ""
        return payload

    dataset_key = str(entry.get("key") or dataset.get("language") or "")
    arm_mode, arms, arm_lookup, levels = _arm_config(vocab, dataset)
    level_lookup = {level: idx for idx, level in enumerate(levels)}
    index = _word_index(vocab, dataset)

    best = {}
    for wo_id, word_text, state in _term_states(session, lang_id):
        surface_key = vocab.key(word_text)
        if not surface_key:
            continue
        word = index.get(surface_key)
        if word is None:
            continue
        wid = str(word.get("id") or word.get("text") or "")
        prev = best.get(wid)
        if prev is None or state > prev[0]:
            best[wid] = (state, wo_id)

    out = _empty_words()
    learning = 0
    mastered = 0
    for word in words:
        wid = str(word.get("id") or word.get("text") or "")
        state, term_id = best.get(wid, (0, 0))
        level = str(word.get("level") or "")
        raw_arm = word.get("topic") if arm_mode == "topic" else level
        arm_idx = arm_lookup.get(str(raw_arm or ""), 0)
        image_id = str(word.get("image") or "")
        if not image_id and hasattr(vocab, "image_id_for"):
            try:
                image_id = str(vocab.image_id_for(word) or "")
            except Exception:  # pylint: disable=broad-except
                image_id = ""
        out["ids"].append(wid)
        out["texts"].append(str(word.get("text") or ""))
        out["meanings"].append(str(word.get("meaning") or ""))
        out["readings"].append(str(word.get("reading") or ""))
        out["levels"].append(level_lookup.get(level, 0))
        out["arms"].append(arm_idx)
        out["states"].append(state)
        out["images"].append(image_id)
        out["term_ids"].append(int(term_id or 0))
        if state == 2:
            mastered += 1
        elif state == 1:
            learning += 1

    attr = dataset.get("attribution") or {}
    attribution = {
        "label": attr.get("images") or _ATTR_DEFAULT["label"],
        "url": attr.get("images_url") or _ATTR_DEFAULT["url"],
        "license": attr.get("license_url") or _ATTR_DEFAULT["license"],
    }
    image_base = _image_base(dataset_key)
    picwords_url = None
    if image_base:
        try:
            picwords_url = url_for("picwords.index")
        except Exception:  # pylint: disable=broad-except
            picwords_url = "/picwords/"

    return {
        "supported": True,
        "reason": "",
        "empty": False,
        "language": getattr(lang, "name", "") or "",
        "dataset_key": dataset_key,
        "levels": levels,
        "arm_mode": arm_mode,
        "arms": arms,
        "image_base": image_base,
        "picwords_url": picwords_url,
        "attribution": attribution,
        "total": len(words),
        "lit": learning + mastered,
        "learning": learning,
        "mastered": mastered,
        "words": out,
    }

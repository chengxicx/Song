"""Loader + matcher for the Italian CEFR (A1-C2) vocabulary list.

Data source: KELLY Project Italian frequency list (it_m3.xls, CC BY-NC-SA
2.0, University of Leeds / Gothenburg).  Entries the source left without a
CEFR level and multiword expressions are omitted; per-level JSON lists are
loaded at first use and cached for the process lifetime.

Italian terms are usually stored in Lute as surface forms (e.g. "libri",
"mangiato", "l'amico"), while the list is keyed on lemmas ("libro",
"mangiare", "amico").  Matching therefore expands a stored word into a
small set of candidate headwords via a lightweight rule set (elided
articles, plurals/gender, common verb forms), and a word counts if any
candidate is present in the list.

A term is "seen" if its WoStatus is one of 1,2,3,4,5,99 (anything that
is not Unknown=0 or Ignored=98).  A term is "mastered" if WoStatus == 99.
"""

import json
from pathlib import Path

# levels ordered from beginner to advanced.
LEVELS = ["A1", "A2", "B1", "B2", "C1", "C2"]

_IT_DIR = Path(__file__).parent / "italian_data"
_CACHE = None
_LEVEL_WORDS_CACHE = {}

# Elided article/preposition particles: "l'amico" -> "amico".
_ELISIONS = (
    "dell'",
    "nell'",
    "all'",
    "sull'",
    "dall'",
    "coll'",
    "un'",
    "l'",
    "d'",
    "c'",
    "s'",
    "m'",
    "t'",
    "v'",
    "n'",
)

# Verb endings that expand to an infinitive: present/imperfect/future
# persons, participles and gerunds.  Each one proposes -are/-ere/-ire;
# the dictionary lookup discards the wrong conjugations.
_VERB_ENDS = (
    "avamo",
    "avate",
    "avano",
    "evamo",
    "evate",
    "evano",
    "ivamo",
    "ivate",
    "ivano",
    "eremo",
    "erete",
    "eranno",
    "iremo",
    "irete",
    "iranno",
    "arono",
    "erono",
    "irono",
    "iamo",
    "ate",
    "ete",
    "ite",
    "ano",
    "ono",
    "avo",
    "avi",
    "ava",
    "evo",
    "evi",
    "eva",
    "ivo",
    "ivi",
    "iva",
    "asti",
    "esti",
    "isti",
    "erò",
    "erai",
    "erà",
    "irò",
    "irai",
    "irà",
    "ando",
    "endo",
    "ato",
    "ata",
    "ati",
    "uto",
    "uta",
    "uti",
    "ito",
    "ita",
    "iti",
    "i",
    "a",
    "o",
    "e",
)


def normalize(word):
    "Normalize an Italian term: lowercase, straight apostrophes."
    return (word or "").strip().lower().replace("\u2019", "'").replace("\u2018", "'")


def level_words(level):
    "Return the raw vocab entries for a level, cached."
    if level in _LEVEL_WORDS_CACHE:
        return _LEVEL_WORDS_CACHE[level]
    path = _IT_DIR / f"vocab-{level.lower()}.json"
    entries = []
    if path.exists():
        with path.open("r", encoding="utf-8") as fh:
            entries = json.load(fh)
    _LEVEL_WORDS_CACHE[level] = entries
    return entries


def _load_words():
    "Load {normalized word: lowest level} for every entry, cached."
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    word_to_level = {}
    for level in LEVELS:
        path = _IT_DIR / f"vocab-{level.lower()}.json"
        if not path.exists():
            continue
        with path.open("r", encoding="utf-8") as fh:
            entries = json.load(fh)
        for entry in entries:
            word = normalize(entry.get("word") or "")
            if not word or word in word_to_level:
                continue
            word_to_level[word] = level
    _CACHE = word_to_level
    return _CACHE


def vocab_total():
    "Total number of A1-C2 vocab entries."
    return len(_load_words())


def level_totals():
    "Return {level: total} with the number of vocab entries per level."
    ret = {level: 0 for level in LEVELS}
    for level in _load_words().values():
        ret[level] += 1
    return ret


def base_candidates(word):
    "Return a set of candidate headwords for a stored Italian word."
    w = normalize(word)
    if not w:
        return set()
    cands = {w}
    for prefix in _ELISIONS:
        if w.startswith(prefix) and len(w) > len(prefix) + 1:
            cands.add(w[len(prefix) :])
    cands |= _inflections(w)
    return cands


def _inflections(w):
    "Candidate lemmas for common plural/gender and verb surface forms."
    out = set()
    n = len(w)

    # hard/soft plurals: amiche -> amica, laghi -> lago
    for end, tails in (
        ("che", ("ca",)),
        ("ghe", ("ga",)),
        ("chi", ("co",)),
        ("ghi", ("go",)),
        ("i", ("o", "a", "e")),
        ("e", ("a",)),
        ("a", ("o",)),
        ("o", ("a",)),
    ):
        if w.endswith(end) and n > len(end) + 2:
            stem = w[: -len(end)]
            for tail in tails:
                out.add(stem + tail)

    # conjugated verbs / participles / gerunds -> infinitive
    for end in _VERB_ENDS:
        if w.endswith(end) and n > len(end) + 2:
            stem = w[: -len(end)]
            for tail in ("are", "ere", "ire"):
                out.add(stem + tail)
    return out


def italian_level(word):
    """
    Return the lowest CEFR level whose list contains a candidate headword of
    the given stored Italian word, or None.
    """
    if not word:
        return None
    w = normalize(word)
    if not w:
        return None
    word_list = _load_words()
    if w in word_list:
        return word_list[w]
    best = None
    for cand in base_candidates(w):
        if cand in word_list:
            lvl = word_list[cand]
            if best is None or LEVELS.index(lvl) < LEVELS.index(best):
                best = lvl
    return best


def base_forms_for(word):
    "Italian headwords a stored surface form expands to."
    w = normalize(word)
    if not w:
        return set()
    word_list = _load_words()
    return {cand for cand in base_candidates(w) if cand in word_list}

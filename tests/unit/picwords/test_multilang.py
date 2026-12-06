"""
Chinese / Russian / Spanish PicWords Phase 1 datasets.

These check the catalog entries, dataset levels and that a study session can
be built from each dataset without touching the Japanese/Korean decks.
"""

import re

import pytest

pytest.importorskip("lute_picwords")

from lute.db import db  # noqa: E402

from lute_picwords import service, vocab  # noqa: E402


class _LanguageStub:
    def __init__(self, name, parser_type=""):
        self.name = name
        self.parser_type = parser_type


@pytest.mark.parametrize(
    "name,parser_type",
    [
        ("Cantonese Chinese", "lute_cantonese"),
        ("Cantonese Chinese", ""),
        ("Chinese (Cantonese)", ""),
        ("Cantonese", ""),
        ("Yue Chinese", ""),
        ("Classical Chinese", "classicalchinese"),
        ("文言文", ""),
    ],
)
def test_non_mandarin_chinese_is_not_matched(name, parser_type):
    assert vocab.catalog_entry_for(_LanguageStub(name, parser_type)) is None


@pytest.mark.parametrize(
    "name,parser_type",
    [
        ("Mandarin Chinese", "lute_mandarin"),
        ("Mandarin Chinese", ""),
        ("Chinese", ""),
        ("中文", ""),
    ],
)
def test_mandarin_chinese_still_matches(name, parser_type):
    entry = vocab.catalog_entry_for(_LanguageStub(name, parser_type))
    assert entry is not None
    assert entry["key"] == "zh"


def _assert_language(lang, key, levels, min_words):
    state = service.state(db.session, lang.id)
    assert state["dataset"]["key"] == key
    assert state["dataset"]["levels"] == levels
    assert [band["level"] for band in state["bands"]] == levels
    assert state["counts"]["total"] >= min_words

    session = service.build_session(db.session, lang.id, levels[0])
    assert session["steps"]
    words = [step["word"] for step in session["steps"] if "word" in step]
    assert words
    assert all(word["level"] == levels[0] for word in words)


def test_mandarin_dataset_is_registered(empty_db, mandarin):
    _assert_language(
        mandarin,
        "zh",
        ["HSK1", "HSK2", "HSK3", "HSK4", "HSK5", "HSK6", "HSK7"],
        2200,
    )


def test_russian_dataset_is_registered(empty_db, russian):
    _assert_language(russian, "ru", ["A1", "A2", "B1", "B2", "C1", "C2"], 1300)


def test_spanish_dataset_is_registered(empty_db, spanish):
    _assert_language(spanish, "es", ["A1", "A2", "B1", "B2", "C1", "C2"], 2300)


@pytest.mark.parametrize("lang", ["ko", "ru", "es"])
def test_worker_example_translation_packs_cover_all_sentences(lang):
    dataset = vocab.load_dataset(f"{lang}.json")
    originals = {
        pair[0]
        for word in dataset["words"]
        for pair in word.get("examples") or []
        if len(pair) >= 2
    }
    packs = dataset.get("example_translations") or {}
    zh = packs.get("zh") or {}
    assert set(zh) == originals
    assert all(re.search(r"[\u4e00-\u9fff]", text) for text in zh.values())

    # English lives in the original pair and is the last-resort fallback.
    for word in dataset["words"]:
        for pair in word.get("examples") or []:
            assert len(pair) >= 2
            assert pair[1].strip()
            assert not re.search(r"[\u4e00-\u9fff]", pair[1]), pair

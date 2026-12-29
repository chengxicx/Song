"""Tests for the insight word galaxy data builder."""

from types import SimpleNamespace

import pytest

from lute.insight import service


class FakeSession:
    "Stub session: get(Language) plus the two galaxy queries."

    def __init__(self, terms=None, cards=None, lang=None):
        self.terms = list(terms or [])
        self.cards = list(cards or [])
        self.lang = (
            lang
            if lang is not None
            else SimpleNamespace(id=1, name="English", parser_type="spaced")
        )
        self.calls = []

    def get(self, _model, pk):
        return self.lang if self.lang is not None and pk == self.lang.id else None

    def execute(self, sql, params=None):
        self.calls.append(str(sql))
        rows = self.cards if "reviewcards" in str(sql) else self.terms
        return SimpleNamespace(all=lambda: list(rows))


TOPICS = {"education": "教育", "work": "工作"}
LEVELS = ["A1", "B1"]


def topic_dataset():
    return {
        "language": "en",
        "levels": LEVELS,
        "topics": TOPICS,
        "words": [
            {
                "id": "en:apple",
                "text": "apple",
                "aliases": ["apples"],
                "meaning": "苹果",
                "reading": "/ˈæp.əl/",
                "level": "A1",
                "topic": "education",
                "image": "apple",
            },
            {
                "id": "en:teacher",
                "text": "teacher",
                "meaning": "老师",
                "level": "B1",
                "topic": "work",
                "image": "teacher",
            },
            {
                "id": "en:book",
                "text": "book",
                "meaning": "书",
                "level": "A1",
                "topic": "education",
                "image": "book",
            },
        ],
    }


def level_dataset():
    "No topics at all (ko/zh/ru/es shape): arms fall back to levels."
    return {
        "language": "ja",
        "levels": ["N5", "N4", "N3"],
        "topics": {},
        "words": [
            {"id": "ja:water", "text": "水", "meaning": "水", "level": "N5"},
            {"id": "ja:fire", "text": "火", "meaning": "火", "level": "N3"},
            {"id": "ja:wind", "text": "風", "meaning": "风", "level": "N4"},
        ],
    }


@pytest.fixture(name="vocab")
def fixture_vocab(monkeypatch):
    "The real plugin vocab, with dataset lookup replaced per test."

    from lute_picwords import vocab

    def use(dataset, entry=None):
        monkeypatch.setattr(
            vocab,
            "catalog_entry_for",
            lambda _lang: entry
            if entry is not None
            else {"key": dataset["language"], "dataset": "fake"},
        )
        monkeypatch.setattr(vocab, "load_dataset", lambda _name: dataset)
        monkeypatch.setattr(vocab, "topic_label", lambda ds, topic: f"T:{topic}")

    monkeypatch.setattr(service, "_image_base", lambda _key: None)
    return use


def test_no_language_is_unsupported():
    data = service.galaxy_data(FakeSession(lang=None), 999)
    assert data["supported"] is False
    assert data["reason"] == "no_language"
    assert data["empty"] is True
    assert data["total"] == 0


def test_missing_plugin_is_unsupported(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "lute_picwords":
            raise ImportError("not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    data = service.galaxy_data(FakeSession(), 1)
    assert data["supported"] is False
    assert data["reason"] == "no_picwords"


def test_language_without_dataset_is_unsupported(monkeypatch):
    from lute_picwords import vocab

    monkeypatch.setattr(vocab, "catalog_entry_for", lambda _lang: None)
    data = service.galaxy_data(FakeSession(), 1)
    assert data["supported"] is False
    assert data["reason"] == "no_dataset"
    assert data["empty"] is True


def test_topic_dataset_maps_terms_to_three_states(vocab):
    vocab(topic_dataset())
    session = FakeSession(
        terms=[
            (1, "apple", 2),  # learning (status 1..5)
            (2, "teacher", 99),  # mastered via status 99
            (3, "book", 98),  # ignored -> dust
            (4, "not-in-atlas", 2),
        ]
    )
    data = service.galaxy_data(session, 1)

    assert data["supported"] is True
    assert data["empty"] is False
    assert data["arm_mode"] == "topic"
    assert [a["label"] for a in data["arms"]] == ["T:education", "T:work"]
    assert data["total"] == 3
    assert data["learning"] == 1
    assert data["mastered"] == 1
    assert data["lit"] == 2
    words = data["words"]
    assert words["states"] == [1, 2, 0]
    assert words["term_ids"] == [1, 2, 3]
    assert words["arms"] == [0, 1, 0]
    assert words["levels"] == [0, 1, 0]
    assert words["meanings"] == ["苹果", "老师", "书"]
    assert words["images"] == ["apple", "teacher", "book"]
    for column in words.values():
        assert len(column) == data["total"]


def test_aliases_and_case_match_the_dataset_word(vocab):
    vocab(topic_dataset())
    session = FakeSession(terms=[(7, "APPLES", 3), (8, "Teacher", 4)])
    data = service.galaxy_data(session, 1)
    assert data["words"]["states"] == [1, 1, 0]
    assert data["words"]["term_ids"] == [7, 8, 0]


def test_multiple_terms_for_one_word_take_the_highest_state(vocab):
    vocab(topic_dataset())
    session = FakeSession(terms=[(1, "apple", 1), (2, "apple", 99), (3, "apple", 2)])
    data = service.galaxy_data(session, 1)
    assert data["words"]["states"][0] == 2
    assert data["words"]["term_ids"][0] == 2


def test_review_cards_drive_learning_and_mastery(vocab):
    vocab(topic_dataset())
    session = FakeSession(
        terms=[(1, "apple", 0), (2, "teacher", 0), (3, "book", 0)],
        cards=[
            (1, 2, 30.0, 5),  # review + stability >= 21 -> mastered
            (2, 2, 10.0, 5),  # review but stability too low -> learning
            (3, 1, 3.0, 2),  # learning state with reps -> learning
        ],
    )
    data = service.galaxy_data(session, 1)
    assert data["words"]["states"] == [2, 1, 1]
    assert data["mastered"] == 1
    assert data["learning"] == 2


def test_unreviewed_new_card_is_not_lit(vocab):
    vocab(topic_dataset())
    session = FakeSession(
        terms=[(1, "apple", 0)],
        cards=[(1, 0, 0.0, 0)],
    )
    data = service.galaxy_data(session, 1)
    assert data["words"]["states"][0] == 0
    assert data["lit"] == 0


def test_review_state_counts_as_learning_even_without_reps(vocab):
    vocab(topic_dataset())
    session = FakeSession(terms=[(1, "apple", 0)], cards=[(1, 2, 5.0, 0)])
    data = service.galaxy_data(session, 1)
    assert data["words"]["states"][0] == 1


def test_dataset_without_topics_uses_level_arms(vocab):
    vocab(level_dataset(), entry={"key": "ja", "dataset": "fake"})
    session = FakeSession(
        terms=[(1, "水", 2), (2, "火", 99)],
        lang=SimpleNamespace(id=1, name="Japanese", parser_type="space_per_char"),
    )
    data = service.galaxy_data(session, 1)
    assert data["arm_mode"] == "level"
    assert [a["label"] for a in data["arms"]] == ["N5", "N4", "N3"]
    assert data["words"]["arms"] == [0, 2, 1]
    assert data["words"]["levels"] == [0, 2, 1]
    assert data["words"]["states"] == [1, 2, 0]
    assert data["words"]["images"] == ["", "", ""]


def test_partial_topic_coverage_falls_back_to_levels(vocab):
    dataset = topic_dataset()
    dataset["words"][0]["topic"] = ""
    vocab(dataset)
    data = service.galaxy_data(FakeSession(), 1)
    assert data["arm_mode"] == "level"


def test_payload_carries_image_base_and_dataset_key(vocab, monkeypatch):
    vocab(topic_dataset())
    monkeypatch.setattr(service, "_image_base", lambda _key: "/picwords/img/en/")
    data = service.galaxy_data(FakeSession(), 1)
    assert data["image_base"] == "/picwords/img/en/"
    assert data["dataset_key"] == "en"
    assert data["picwords_url"] == "/picwords/"

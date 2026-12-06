"""
Regression tests for the example-sentence filter.

The OpenJLPT example sentences were harvested by substring matching, so the
shipped dataset contained sentences like グランド → イングランド出身です。
These tests pin the filter's decisions on the exact classes of bad matches
found in the wild, plus the compound-word matches that must stay.
"""

import sys
from pathlib import Path

import pytest

pytest.importorskip("sudachipy")

TOOLS = Path(__file__).resolve().parents[3] / "plugins" / "lute-picwords" / "tools"
sys.path.insert(0, str(TOOLS))

from example_filter import filter_words, uses_word  # noqa: E402
from apply_data_fixes import apply_example_translations  # noqa: E402


@pytest.mark.parametrize(
    "text,reading,sentence,expected",
    [
        # Substring coincidences found in the shipped dataset.
        ("グランド", "グランド", "イングランド出身です。", False),
        ("グラム", "グラム", "インスタグラムやってる?", False),
        ("パン", "パン", "きみはパンダ。", False),
        ("バス", "バス", "バスケ得意?", False),
        # 小切手 is morphologically 小+切手, so the morphological filter keeps
        # it; the curated example_drops table in data_fixes.json handles it.
        ("切手", "きって", "小切手で支払う。", True),
        ("パート", "パート", "いいアパートね。", False),
        # Homophone / different-verb traps.
        ("かぎ", "かぎ", "旅は若いうちにかぎります。", False),
        ("まずい", "まずい", "私はひざまずいた。", False),
        ("話す", "はなす", "電話するよ。", False),
        ("家", "いえ", "彼は画家だ。", False),
        # Compound adjectives do not demonstrate the base adjective.
        ("寒い", "さむい", "少し肌寒い。", False),
        ("白い", "しろい", "結構面白い。", False),
        ("早い", "はやい", "彼は素早い。", False),
        ("丈夫", "じょうぶ", "大丈夫だよ。", False),
        # Semantic matches without the word at all.
        ("所", "ところ", "この場所に?", False),
        # Transparent compounds and morpheme uses stay.
        ("肉", "にく", "牛肉は高い。", True),
        ("紙", "かみ", "はい、手紙。", True),
        ("水道", "すいどう", "水道管が破裂した。", True),
        ("駅", "えき", "東京駅なう。", True),
        ("黄色", "きいろ", "花は黄色い。", True),
        ("会社", "かいしゃ", "会社員です。", True),
        ("家族", "かぞく", "大家族なの?", True),
        ("お皿", "おさら", "お皿洗って。", True),
        ("御飯", "ごはん", "夕御飯ができました。", True),
        # Curated replacement sentences.
        ("グランド", "グランド", "子供たちがグランドで走っています。", True),
        ("かぎ", "かぎ", "ドアのかぎをかけてください。", True),
        ("寒い", "さむい", "今日は寒いですね。", True),
    ],
)
def test_uses_word(text, reading, sentence, expected):
    assert uses_word(text, reading, sentence) is expected


def test_filter_words_replaces_examples_in_place():
    words = [
        {
            "id": "ja-0001",
            "text": "グランド",
            "reading": "グランド",
            "examples": [
                ["イングランド出身です。", "I'm from England."],
                ["グランドは、ドロドロよ。", "The ground is soft and muddy."],
            ],
        },
        {
            "id": "ja-0002",
            "text": "肉",
            "reading": "にく",
            "examples": [["牛肉は高い。", "Beef is expensive."]],
        },
    ]
    stats = filter_words(words)
    assert stats["dropped"] == 1
    assert words[0]["examples"] == [["グランドは、ドロドロよ。", "The ground is soft and muddy."]]
    assert words[1]["examples"] == [["牛肉は高い。", "Beef is expensive."]]


def test_apply_example_translations_preserves_original_english_pairs():
    dataset = {
        "language": "ja",
        "words": [{"examples": [["今日は寒いですね。", "It's cold today, isn't it?"]]}],
    }
    translation_data = {
        "datasets": {"ja": {"zh": {"今日は寒いですね。": "今天真冷啊。"}}},
        "attribution": {"modifications": "test"},
    }

    assert apply_example_translations(dataset, translation_data) == 1
    assert dataset["words"][0]["examples"] == [
        ["今日は寒いですね。", "It's cold today, isn't it?"]
    ]
    assert dataset["example_translations"]["zh"] == {"今日は寒いですね。": "今天真冷啊。"}
    assert dataset["example_translation_attribution"] == {"modifications": "test"}

    other_dataset = {"language": "en", "words": []}
    assert apply_example_translations(other_dataset, translation_data) == 0
    assert "example_translations" not in other_dataset

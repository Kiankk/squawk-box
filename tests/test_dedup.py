import pytest

from dedup import Deduper, combined_reliability, normalize, similarity, tokenize
from ingestion import Headline


def H(i, title, sid, rel=0.5, prio=1):
    return Headline(id=i, timestamp="00:00:00", source="WEB/RSS", category="X", sentiment="NEUTRAL",
                    title=title, source_id=sid, reliability=rel, priority=prio)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_exact_and_fuzzy_duplicates_merge():
    d = Deduper(clock=Clock())
    first = H("1", "Fed holds rates steady, signals patience on cuts", "fed_press", 0.98)
    assert d.check(first) is None
    dup = d.check(H("2", "Federal Reserve holds interest rates steady, signals patience on cuts - Reuters", "gn_fed", 0.5))
    assert dup is first
    assert d.check(H("3", "FED HOLDS RATES STEADY; SIGNALS PATIENCE ON CUTS", "finjuice", 0.8)) is first
    assert first.confirmations == 3
    assert first.confirmation_sources == ["fed_press", "gn_fed", "finjuice"]
    assert first.combined_reliability > 0.98
    assert d.last_changed is True


def test_same_source_repeat_does_not_add_confirmation():
    d = Deduper(clock=Clock())
    first = H("1", "Oil jumps 3% as OPEC+ agrees surprise output cut", "cnbc_top")
    d.check(first)
    d.check(H("2", "Oil jumps 3% as OPEC+ agrees surprise output cut", "cnbc_top"))
    assert first.confirmations == 1
    assert d.last_changed is False


def test_different_numbers_are_different_stories():
    d = Deduper(clock=Clock())
    assert d.check(H("1", "US CPI rises 0.4% in October", "a")) is None
    assert d.check(H("2", "US CPI rises 0.3% in October", "b")) is None


def test_unrelated_headlines_not_merged():
    d = Deduper(clock=Clock())
    assert d.check(H("1", "Trump announces new tariffs on Chinese chips", "a")) is None
    assert d.check(H("2", "Trump to meet Putin next week in Alaska", "b")) is None


def test_window_expiry():
    clock = Clock()
    d = Deduper(window_sec=600, clock=clock)
    d.check(H("1", "Fed holds rates steady, signals patience on cuts", "a"))
    clock.t = 601
    assert d.check(H("2", "Fed holds rates steady, signals patience on cuts", "b")) is None
    assert len(d) == 1  # old entry expired


def test_bounded_memory():
    d = Deduper(max_items=5, clock=Clock())
    for i in range(50):
        d.check(H(str(i), f"unique story number {i} alpha{i} beta{i} gamma{i}", f"s{i}"))
    assert len(d) <= 5


def test_priority_upgrade_from_later_report():
    d = Deduper(clock=Clock())
    first = H("1", "Fed holds rates steady, signals patience on cuts", "a", prio=1)
    d.check(first)
    d.check(H("2", "Fed holds rates steady, signals patience on cuts", "b", prio=3))
    assert first.priority == 3


def test_helpers():
    assert normalize("BREAKING: Stocks fall - Reuters") == "stocks fall"
    assert "the" not in tokenize("the stocks fall")
    assert combined_reliability([0.5, 0.5]) == 0.75
    assert combined_reliability([]) == 0.0
    assert similarity("", frozenset(), "a", frozenset({"a"})) == 0.0
    with pytest.raises(ValueError):
        Deduper(threshold=0)


# ═══ polarity / negation guards ════════════════════════════════════

@pytest.mark.parametrize("a,b", [
    ("Fed raises interest rates by 25 basis points", "Fed cuts interest rates by 25 basis points"),
    ("Iran agrees to ceasefire with Israel, officials say", "Iran rejects ceasefire with Israel, officials say"),
    ("China lifts tariffs on US goods, ministry says", "China raises tariffs on US goods, ministry says"),
    ("Powell says no rate cut in September", "Powell says rate cut in September"),
    ("Fed hikes rates at July meeting", "Fed cuts rates at July meeting"),
    ("Dollar index rises against yen on Fed outlook", "Dollar index falls against yen on Fed outlook"),
    ("Kremlin denies talks with Washington on Ukraine deal", "Kremlin confirms talks with Washington on Ukraine deal"),
    ("ECB does not cut rates, Lagarde says in Frankfurt", "ECB cuts rates, Lagarde says in Frankfurt"),
])
def test_opposite_meaning_headlines_are_not_merged(a, b):
    d = Deduper(clock=Clock())
    assert d.check(H("1", a, "a")) is None
    assert d.check(H("2", b, "b")) is None
    assert d.check(H("3", b.upper(), "c")) is not None        # but the same story still merges


@pytest.mark.parametrize("a,b", [
    ("Fed raises interest rates by 25 basis points", "Federal Reserve raises rates by 25 basis points - Reuters"),
    ("Fed hikes rates by 25 basis points", "Fed raises rates by 25 basis points"),
    ("Iran rejects ceasefire proposal from Israel", "Iran rejects Israeli ceasefire proposal"),
    ("Powell says no rate cut in September", "Powell: no rate cut in September, says Fed chair"),
    ("Oil jumps 3% as OPEC+ agrees surprise output cut", "Oil surges 3% as OPEC+ agrees surprise output cut"),
])
def test_true_paraphrases_still_merge(a, b):
    d = Deduper(clock=Clock())
    first = H("1", a, "a")
    assert d.check(first) is None
    assert d.check(H("2", b, "b")) is first


def test_contracted_negation_blocks_merge():
    d = Deduper(clock=Clock())
    assert d.check(H("1", "Fed doesn't plan a rate cut in September, Powell says", "a")) is None
    assert d.check(H("2", "Fed plans a rate cut in September, Powell says", "b")) is None

"""Regressions for audit findings 10-12: dictated-text corruption and loose
colour validation. Each test fails on the pre-fix code."""
from __future__ import annotations

from pathlib import Path

import pytest

from metatron.cleanup import RuleCleaner
from metatron.db import Database
from metatron.productivity import VocabularyStore
from metatron.settings import SettingsStore


class DummyDB:
    def __init__(self): self.d = {}
    def get_setting(self, key, default=None): return self.d.get(key, default)
    def set_setting(self, key, value): self.d[key] = value


# --- #10 the transcript must not lose real words -----------------------------

@pytest.mark.parametrize("text", [
    "I had had enough",
    "that that is fine",
    "what it is is fine",
    "I know that that man left",
])
def test_repeated_real_words_survive_cleanup(text):
    assert RuleCleaner().cleanup(text) == text


@pytest.mark.parametrize("text,expected", [
    ("the the cat sat", "the cat sat"),
    ("um um okay", "okay"),
])
def test_hesitation_repeats_still_collapse(text, expected):
    assert RuleCleaner().cleanup(text) == expected


# --- #11 vocabulary usage must count whole words ----------------------------

def test_vocabulary_does_not_count_substring_hits(tmp_path: Path):
    d = Database(tmp_path / "m.db"); v = VocabularyStore(d)
    try:
        v.upsert("cat"); v.upsert("art")
        assert v.observe_text("a category of startup artwork") == 0
        assert [r["usage_count"] for r in v.list()] == [0, 0]
    finally:
        d.close()


def test_vocabulary_still_counts_whole_words(tmp_path: Path):
    d = Database(tmp_path / "m.db"); v = VocabularyStore(d)
    try:
        v.upsert("cat"); v.upsert("art")
        assert v.observe_text("the cat made art") == 2
        assert all(r["usage_count"] == 1 for r in v.list())
    finally:
        d.close()


# --- #12 colours reach CSS and shader uniforms, so shape must be exact ------

@pytest.mark.parametrize("bad", ["#-12345", "#+12345", "# 12345", "#1_234", "#12345", "#1234567", "red"])
def test_loose_hex_values_are_rejected(bad):
    store = SettingsStore(DummyDB())
    with pytest.raises(ValueError, match="#RRGGBB"):
        store.set("appearance", {"accent": bad})


@pytest.mark.parametrize("good", ["#6366f1", "#22D3EE", "#0b1120"])
def test_valid_hex_values_still_accepted(good):
    store = SettingsStore(DummyDB())
    store.set("appearance", {"accent": good})
    assert store.get("appearance")["accent"] == good.lower()

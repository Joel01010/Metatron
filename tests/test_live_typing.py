import importlib.util
import random
import sys
import threading
import time
from pathlib import Path

import pytest

from metatron.cleanup import format_dictation

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("live_sidecar", ROOT / "scripts" / "ezstt_metatron_sidecar.py")
sidecar = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = sidecar
spec.loader.exec_module(sidecar)

DICTIONARY = sidecar._compile_dictionary([{"term": "open a i", "replacement": "OpenAI"}])
HOLDS = sidecar._hold_words(["open a i"])


def render(raw):
    text, send = format_dictation(raw)
    return sidecar._apply_dictionary(text, DICTIONARY)[0], send


@pytest.mark.parametrize("heard", [
    "Hello there, friend. How are you doing today?",
    "That is great. Exclamation mark. Very great.",
    "See you at five. Okay, send.",
    "Okay send me the file tomorrow.",
    "I said okay send it to Bob.",
    "Um, so, uh, the new line of code. New line. Done full stop",
    "We use open a i models comma mostly question mark",
    "First. New paragraph. second new",
])
def test_typed_pieces_only_ever_append_and_end_at_the_final_text(heard):
    for seed in range(200):
        rng = random.Random(seed)
        typed, pos, raw = "", 0, " " + heard
        while pos < len(raw):
            pos += rng.randint(1, 7)  # commits split words anywhere
            typed += sidecar._live_delta(typed, raw[:pos], render, HOLDS)
            assert render(raw)[0].startswith(typed), (seed, raw[:pos], typed)


def test_words_appear_before_release():
    assert sidecar._live_delta("", " Hello there my fri", render, HOLDS) == "Hello there my"


class Source:
    def __init__(self):
        self._lock = threading.Lock()
        self._chunks = []


class Streamer:
    """Commits each fed block (a string) as text; records what it was fed."""

    def __init__(self, on_committed):
        self.commit, self.fed = on_committed, []

    def feed(self, block):
        if len(block):
            self.fed.extend(block)
            self.commit(0, 0, "".join(block))

    def flush(self):
        pass


def session(source, typed, allowed=lambda: True, previous=None):
    made, done = [], threading.Event()

    def make(on_committed):
        made.append(Streamer(on_committed))
        return made[-1]

    live = sidecar.LiveSession(source, make, render, typed.append, allowed, HOLDS,
                               lambda _: done.set(), previous)
    live.thread.start()
    return live, made, done


def wait_until(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_session_types_while_held_and_feeds_every_sample_once():
    source, typed = Source(), []
    live, made, done = session(source, typed)
    source._chunks.append(list(" Hello there "))
    wait_until(lambda: typed)
    live.release(list(" Hello there friend. Okay send."))
    assert done.wait(3)
    assert "".join(made[0].fed) == " Hello there friend. Okay send."
    assert "".join(typed) == live.final == "Hello there friend."
    assert live.send is True


def test_session_stops_typing_for_good_when_focus_moves():
    source, typed, ok = Source(), [], [True]
    live, _, done = session(source, typed, lambda: ok[0])
    source._chunks.append(list(" Hello there "))
    wait_until(lambda: typed)
    ok[0] = False
    source._chunks.append(list("secret words "))
    time.sleep(0.3)
    ok[0] = True  # coming back must not resume half way through
    live.release(list(" Hello there secret words here"))
    assert done.wait(3)
    assert "".join(typed) == "Hello"  # "there" was still possibly half a word
    assert live.blocked and live.final == "Hello there secret words here"


@pytest.mark.parametrize("hotkey, ok", [
    ("right ctrl", True), ("f13", True), ("ctrl+alt+space", False), ("copilot", False), ("right shift", False),
])
def test_live_typing_needs_a_hotkey_that_cannot_garble_paste(hotkey, ok):
    assert sidecar._live_safe_hotkey(hotkey) is ok

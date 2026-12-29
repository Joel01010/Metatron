from types import SimpleNamespace

from metatron.db import Database
from metatron.events import EventBus
from metatron.presence import PresenceController
from metatron.speech import SpeechRuntime


def _speech(tmp_path):
    bus = EventBus(Database(tmp_path / "m.sqlite3"))
    presence = PresenceController(bus)
    return SpeechRuntime(command=[], broker=SimpleNamespace(), hardware=SimpleNamespace(),
                         bus=bus, presence=presence), bus, presence


def test_ready_engine_is_not_stuck_transcribing(tmp_path):
    speech, _, presence = _speech(tmp_path)
    speech._handle_event({"event": "state", "state": "READY"})
    assert presence.snapshot()["state"] == "idle"


def test_window_titles_are_not_written_to_the_event_log(tmp_path):
    speech, bus, _ = _speech(tmp_path)
    speech._handle_event({"event": "active_app", "app_id": "a.exe", "app_name": "Secret title"})
    assert not [e for e in bus.tail() if e["topic"] == "speech.active_app"]


def test_negative_cursor_returns_the_newest_events_oldest_first(tmp_path):
    _, bus, _ = _speech(tmp_path)
    for i in range(5):
        bus.emit(f"t.{i}", "x", {})
    assert [e["topic"] for e in bus.tail(-1, 2)] == ["t.3", "t.4"]

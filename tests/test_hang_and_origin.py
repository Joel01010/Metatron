"""Regressions for the window freeze and unattributable speech starts.

Both fail on the pre-fix baseline.
"""
from __future__ import annotations

import sys
from pathlib import Path

from test_audit_fixes import SIDECAR, _speech

ROOT = Path(__file__).resolve().parents[1]


def test_blocking_ipc_command_does_not_run_on_the_ui_thread():
    # A synchronous Tauri command runs on the main thread. backend_command
    # blocks in recv_timeout for up to 30s while speech.start cold-compiles on
    # the NPU, which made Windows report "Metatron (Not Responding)".
    rust = (ROOT / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
    assert "#[tauri::command(async)]\nfn backend_command(" in rust


def test_window_command_stays_on_the_main_thread():
    # Window APIs require the main thread; making this async would be wrong.
    rust = (ROOT / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
    assert "#[tauri::command]\nfn window_command(" in rust


def test_speech_start_event_records_who_started_it(tmp_path, monkeypatch):
    side = tmp_path / "side.py"; side.write_text(SIDECAR)
    runtime, _broker = _speech(
        tmp_path, monkeypatch, [sys.executable, "-u", str(side), str(tmp_path / "hb.txt")]
    )
    try:
        runtime.start(origin="ui")
        started = [e for e in runtime.bus.events if e[0] == "speech.runtime.started"]
        assert started, "no speech.runtime.started event"
        assert started[0][2]["origin"] == "ui"
    finally:
        runtime.stop()


def test_speech_start_without_origin_is_not_silently_blank(tmp_path, monkeypatch):
    side = tmp_path / "side.py"; side.write_text(SIDECAR)
    runtime, _broker = _speech(
        tmp_path, monkeypatch, [sys.executable, "-u", str(side), str(tmp_path / "hb.txt")]
    )
    try:
        runtime.start()
        started = [e for e in runtime.bus.events if e[0] == "speech.runtime.started"]
        assert started[0][2]["origin"] == "unspecified"
    finally:
        runtime.stop()


def test_each_start_path_declares_its_origin():
    server = (ROOT / "metatron" / "server.py").read_text(encoding="utf-8")
    core = (ROOT / "metatron" / "core.py").read_text(encoding="utf-8")
    assert "speech.start(origin='ui')" in server
    assert "speech.start(origin='settings')" in server
    assert "speech.start(origin='auto-start')" in core

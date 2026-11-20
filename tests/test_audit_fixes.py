"""Regression tests for the 2026-11-20 audit fixes (findings 1-7).

Each test fails on the pre-fix baseline and passes after the fix.
"""
from __future__ import annotations

import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

from metatron.approvals import ApprovalStore
from metatron.db import Database
from metatron.events import EventBus
from metatron.hardware import HardwareManager
from metatron.kanban import Kanban
from metatron.memory import ModelBroker, Reservation
from metatron.settings import SettingsStore
from metatron.speech import SpeechRuntime

SIDECAR = """
import json, pathlib, sys, threading, time
hb = pathlib.Path(sys.argv[1])
def beat():
    while True:
        hb.write_text(str(time.time()))
        time.sleep(0.05)
threading.Thread(target=beat, daemon=True).start()
for line in sys.stdin:
    try: o = json.loads(line)
    except Exception: continue
    c = o.get('cmd')
    if c == 'ping': r = {'pong': True}
    elif c == 'list_ov_devices': r = {'devices': ['CPU']}
    elif c == 'set_config': r = {'placement_verified': True, 'actual_device': 'CPU', 'provider': 'OpenVINO', 'device_name': 'CPU'}
    elif c == 'shutdown':
        sys.stdout.write(json.dumps({'id': o.get('id'), 'ok': True, 'result': {}}) + '\\n'); sys.stdout.flush(); sys.exit(0)
    else: r = {}
    sys.stdout.write(json.dumps({'id': o.get('id'), 'ok': True, 'result': r}) + '\\n'); sys.stdout.flush()
"""


class _DB:
    def get_setting(self, k, d=None): return d
    def set_setting(self, k, v): pass


class _Bus:
    def __init__(self): self.events = []
    def emit(self, *a, **k): self.events.append(a)
    def emit_ephemeral(self, *a, **k): self.events.append(a)


class _Presence:
    def __getattr__(self, n): return lambda *a, **k: None


def _speech(tmp_path, monkeypatch, command):
    import metatron.hardware as hw
    monkeypatch.setattr(hw, '_openvino_devices', lambda: [])
    monkeypatch.setattr(hw, '_onnxruntime_providers', lambda: [])
    monkeypatch.setattr(hw, '_windows_accelerators', lambda: [])
    broker = ModelBroker(3000)
    broker.register(Reservation('parakeet-unified-en-0.6b', 1000))
    runtime = SpeechRuntime(command, broker, HardwareManager(_DB(), None), _Bus(), _Presence())
    return runtime, broker


def test_eviction_kills_the_real_sidecar(tmp_path, monkeypatch):
    # Finding 1: broker eviction must terminate the process, not just accounting.
    side = tmp_path / 'side.py'; side.write_text(SIDECAR)
    hb = tmp_path / 'hb.txt'
    runtime, broker = _speech(tmp_path, monkeypatch, [sys.executable, '-u', str(side), str(hb)])
    runtime.start()
    assert runtime.running
    deadline = time.time() + 5
    while not hb.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert hb.exists(), 'sidecar heartbeat never started'
    broker.set_measured_mib('parakeet-unified-en-0.6b', 99999.0)
    evicted = broker.reconcile()
    assert 'parakeet-unified-en-0.6b' in evicted
    assert not runtime.running
    # OS-level proof: the heartbeat file must stop changing once evicted.
    time.sleep(0.2)
    stamp = hb.stat().st_mtime
    time.sleep(0.4)
    assert hb.stat().st_mtime == stamp, 'sidecar process still alive after eviction'
    runtime.stop()


def test_failed_start_releases_reservation(tmp_path, monkeypatch):
    # Finding 2: a sidecar that dies during handshake must not keep charging RAM.
    runtime, broker = _speech(tmp_path, monkeypatch, [sys.executable, '-c', 'import sys; sys.exit(3)'])
    with pytest.raises(RuntimeError):
        runtime.start()
    assert not runtime.running
    assert broker.used_mib == 0, 'reservation still charged after failed start'


def test_expired_approval_cannot_be_approved(tmp_path):
    # Finding 3: decide() must honour expires_at even before the sweep runs.
    db = Database(tmp_path / 'a.sqlite3')
    store = ApprovalStore(db, EventBus(db))
    a = store.request('risky_action', 'agent', {}, ttl_s=0.05)
    time.sleep(0.15)
    assert store.decide(a['id'], True, 'user')['status'] == 'expired'
    fresh = store.request('other_action', 'agent', {}, ttl_s=600)
    assert store.decide(fresh['id'], True, 'user')['status'] == 'approved'
    db.close()


def test_history_write_failure_is_reported(tmp_path):
    # Finding 4: a lost dictation must emit history.record_failed, not vanish.
    from metatron.core import Metatron
    from metatron.config import AppConfig
    app = Metatron(AppConfig(data_dir=tmp_path / 'm'))
    try:
        app.settings.set('privacy', {'save_transcripts': True})
        orig = app.db.execute
        def boom(sql, params=()):
            if 'INSERT INTO dictation_history' in sql:
                raise sqlite3.OperationalError('database is locked')
            return orig(sql, params)
        app.db.execute = boom
        topics = []
        app.bus.subscribe(lambda ev: topics.append(ev.topic))
        app.bus.emit('speech.transcript.final', 'speech', {'text': 'private words', 'status': 'completed'})
        app.db.execute = orig
        assert 'history.record_failed' in topics
        failed = [e for e in app.bus.live_tail(0, 1024) if e['topic'] == 'history.record_failed']
        assert failed and 'private words' not in str(failed[0]['payload']), 'transcript text must not leak into the error event'
    finally:
        app.db.execute = orig
        app.close()


def test_concurrent_section_saves_both_persist(tmp_path):
    # Finding 5: two simultaneous settings.set calls must not lose one write.
    db = Database(tmp_path / 's.sqlite3')
    store = SettingsStore(db)
    orig_all = store.all
    def slow_all():
        data = orig_all()
        time.sleep(0.05)  # widen the read-write window the lock must cover
        return data
    store.all = slow_all
    errors = []
    def save(section, values, delay=0.0):
        time.sleep(delay)
        try:
            store.set(section, values)
        except Exception as exc:
            errors.append(exc)
    t1 = threading.Thread(target=save, args=('appearance', {'accent': '#111111'}))
    t2 = threading.Thread(target=save, args=('voice', {'tts_speed': 1.2}, 0.02))
    t1.start(); t2.start(); t1.join(timeout=10); t2.join(timeout=10)
    store.all = orig_all
    assert not errors
    final = store.all()
    assert final['appearance']['accent'] == '#111111'
    assert final['voice']['tts_speed'] == 1.2
    db.close()


def test_second_run_on_same_card_is_refused(tmp_path):
    # Finding 6: Run twice must not submit the same task to the agent twice.
    from metatron.core import Metatron
    from metatron.config import AppConfig
    from metatron.agents.base import AgentState, AgentStatus
    app = Metatron(AppConfig(data_dir=tmp_path / 'm'))
    try:
        class Stub:
            id = 'codex'; label = 'Codex'; kind = 'codex'; transient = False
            def __init__(self): self.calls = 0
            def status(self): return AgentStatus('codex', 'Codex', 'codex', AgentState.IDLE)
            def detect(self): return {'available': True}
            def start(self): return self.status()
            def stop(self): return self.status()
            def submit(self, task):
                self.calls += 1
                return {'accepted': True, 'thread_id': f't{self.calls}'}
        stub = Stub()
        app.agents._agents['codex'] = stub
        task = app.kanban.create('ship it')
        app.kanban.assign(task['id'], 'codex')
        app.run_task(task['id'])
        with pytest.raises(RuntimeError, match='active run'):
            app.run_task(task['id'])
        assert stub.calls == 1
        assert len(app.runs.list(task['id'])) == 1
    finally:
        app.close()


def test_pragmas_apply_on_reopen_and_fk_enforced(tmp_path):
    # Finding 7: per-connection pragmas must hold on every open, not just the first.
    path = tmp_path / 'p.sqlite3'
    Database(path).close()
    db = Database(path)
    try:
        assert db._conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert db._conn.execute('PRAGMA synchronous').fetchone()[0] == 1  # NORMAL
        assert db._conn.execute('PRAGMA busy_timeout').fetchone()[0] == 3000
        db.execute("INSERT INTO agents(id,kind,label,transport,created_at,updated_at) VALUES('codex','codex','Codex','local',0,0)")
        k = Kanban(db, EventBus(db))
        t = k.create('demo')
        assert k.assign(t['id'], 'codex')['agent_id'] == 'codex'
        with pytest.raises(sqlite3.IntegrityError):
            k.assign(t['id'], 'agent-that-does-not-exist')
    finally:
        db.close()


def test_ep_device_kind_reads_installed_ort_api():
    # Finding 18: onnxruntime-windowsml 1.25.x exposes EpDevice.device, not
    # hardware_device. Reading only the old name classified every device as
    # OTHER/'' so no NPU/GPU was routable and the probe matched nothing.
    from metatron.hardware import _ep_hw, _ep_hw_name, _ort_kind

    class Type:
        def __init__(self, name): self.name = name

    class HW:
        def __init__(self, kind, vendor): self.type = Type(kind); self.vendor = vendor

    class NewDevice:                      # installed API: .device, no .name
        def __init__(self, kind, vendor): self.device = HW(kind, vendor); self.ep_name = 'OpenVINOExecutionProvider'

    class OldDevice:                      # older API must keep working
        def __init__(self, kind, name): self.hardware_device = HW(kind, name); self.ep_name = 'QNNExecutionProvider'

    new = NewDevice('NPU', 'Intel Corporation')
    assert _ort_kind(getattr(_ep_hw(new), 'type', '')) == 'NPU'
    assert _ep_hw_name(_ep_hw(new)) == 'Intel Corporation'
    old = OldDevice('GPU', 'NPU-A')
    assert _ort_kind(getattr(_ep_hw(old), 'type', '')) == 'GPU'
    assert _ep_hw_name(_ep_hw(old)) == 'NPU-A'


def test_speech_maintenance_feeds_measured_rss_to_governor(tmp_path, monkeypatch):
    # The governor charged the speech reservation by estimate forever: nothing
    # called set_measured_mib for it, unlike tts.maintenance. A 2068 MiB sidecar
    # was accounted as ~1050, so STRICT admission was fiction.
    import metatron.speech as sp
    side = tmp_path / 'side.py'; side.write_text(SIDECAR)
    hb = tmp_path / 'hb.txt'
    runtime, broker = _speech(tmp_path, monkeypatch, [sys.executable, '-u', str(side), str(hb)])
    runtime.start()
    try:
        deadline = time.time() + 5
        while not hb.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert runtime.running
        monkeypatch.setattr(sp, 'process_tree_charge_mib', lambda pid: (1234.0, 'private_commit'))
        runtime._last_state = 'READY'
        runtime.maintenance()
        item = broker._items['parakeet-unified-en-0.6b']
        assert item.measured_mib == 1234.0
        assert item.charge_mib == int(1234.0 * 1.10)
        assert item.metadata.get('measurement_kind') == 'private_commit'
        # LOADING must be skipped: a one-off NPU cold-compile peak would
        # otherwise evict the sidecar mid-load through the terminate hook.
        runtime._last_state = 'LOADING'
        monkeypatch.setattr(sp, 'process_tree_charge_mib', lambda pid: (2900.0, 'private_commit'))
        runtime.maintenance()
        assert broker._items['parakeet-unified-en-0.6b'].measured_mib == 1234.0
        assert runtime.running
    finally:
        runtime.stop()
    # Stopped runtime: maintenance is a no-op, not a crash.
    runtime.maintenance()

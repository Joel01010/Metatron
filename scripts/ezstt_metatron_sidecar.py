#!/usr/bin/env python3
"""Metatron compatibility entrypoint for the pinned EZSTT engine.

Single-process adapter around the pinned EZSTT Python engine.  It preserves
EZSTT's protocol/runtime while adding the product contracts Metatron needs:

* truthful OpenVINO placement evidence from EXECUTION_DEVICES;
* foreground-application events for per-app policy;
* pause-before-capture privacy enforcement;
* local dictionary replacement before text injection;
* context-profile/app metadata on final transcript events.

The adapter does not spawn a second STT process and does not treat a requested
accelerator name as proof of actual placement.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

PINNED_EZSTT_REVISION = "5f31cfb19e20a4a723a39be8f4e2d22d3290fb3a"
METATRON_ONLY_CONFIG_KEYS = {
    "active_app",
    "privacy_runtime_supported",
    "personalization_runtime_supported",
    "context_awareness",
    "dictionary_enabled",
    "default_context_profile",
    "cleanup_enabled",
    "live_typing",
}


def _device_class(value: Any) -> str:
    raw = str(value or "").strip().upper()
    if not raw:
        return ""
    for kind in ("NPU", "GPU", "CPU"):
        if raw == kind or raw.startswith(kind + ".") or raw.startswith(kind + ":"):
            return kind
    return raw


def _execution_devices(transcriber: Any) -> list[str]:
    """Return execution devices from compiled OpenVINO models."""
    if transcriber is None:
        return []
    values: list[str] = []
    for name in ("_enc", "compiled_model", "_compiled_model"):
        compiled = getattr(transcriber, name, None)
        getter = getattr(compiled, "get_property", None)
        if not callable(getter):
            continue
        try:
            raw = getter("EXECUTION_DEVICES")
        except Exception:
            continue
        if isinstance(raw, str):
            raw = [raw]
        try:
            for item in raw or []:
                text = str(item).strip()
                if text and text not in values:
                    values.append(text)
        except TypeError:
            pass
    return values


def _placement_payload(transcriber: Any, requested: str) -> dict[str, Any]:
    requested_class = _device_class(requested)
    reported_class = _device_class(getattr(transcriber, "device", ""))
    execution_devices = _execution_devices(transcriber)
    execution_classes = {_device_class(x) for x in execution_devices}
    verified = bool(
        requested_class in {"NPU", "GPU", "CPU"}
        and reported_class == requested_class
        and requested_class in execution_classes
    )
    return {
        "placement_verified": verified,
        "actual_device": reported_class if verified else "",
        "provider": "OpenVINO",
        "device_name": ", ".join(execution_devices) if execution_devices else reported_class,
        "execution_devices": execution_devices,
        "placement_evidence": "OpenVINO EXECUTION_DEVICES" if execution_devices else "unavailable",
    }


def _filtered_upstream_config(params: dict[str, Any], upstream_keys: set[str]) -> dict[str, Any]:
    return {k: v for k, v in params.items() if k in upstream_keys}


def _compile_dictionary(entries: list[dict[str, Any]]) -> list[tuple[re.Pattern[str], str, str]]:
    """Compile bounded, deterministic replacements.

    Entries are applied longest-term first.  Alphanumeric phrases use word
    boundaries so a term such as ``art`` never rewrites ``partial``.
    """
    clean: list[tuple[str, str]] = []
    for item in entries[:1000]:
        if not isinstance(item, dict):
            continue
        term = str(item.get("term") or "").strip()
        replacement = str(item.get("replacement") or term).strip()
        if not term or len(term) > 256 or len(replacement) > 512:
            continue
        clean.append((term, replacement))
    clean.sort(key=lambda x: len(x[0]), reverse=True)
    out: list[tuple[re.Pattern[str], str, str]] = []
    for term, replacement in clean:
        escaped = re.escape(term)
        if term[0].isalnum() and term[-1].isalnum():
            escaped = rf"(?<!\w){escaped}(?!\w)"
        out.append((re.compile(escaped, re.IGNORECASE), replacement, term))
    return out


def _load_formatter():
    """Load Metatron's cleanup rules; the engine venv has no metatron package."""
    import importlib.util
    here = Path(__file__).resolve()
    for path in (here.with_name("metatron_cleanup.py"), here.parents[1] / "metatron" / "cleanup.py"):
        if path.is_file():
            spec = importlib.util.spec_from_file_location("metatron_cleanup", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module  # dataclasses need the module registered
            spec.loader.exec_module(module)
            return module.format_dictation
    return lambda text: (text, False)


def _apply_dictionary(text: str, compiled: list[tuple[re.Pattern[str], str, str]]) -> tuple[str, list[str]]:
    result = str(text)
    matched: list[str] = []
    for pattern, replacement, term in compiled:
        result, count = pattern.subn(lambda _m, r=replacement: r, result)
        if count:
            matched.append(term)
    return result, matched


# Words that may be the first half of a spoken command: never type them early.
_COMMAND_LEADS = {"exclamation", "question", "full", "new", "okay", "ok", "send"}


def _hold_words(terms: list[str]) -> set[str]:
    """Command leads plus every non-final word of multi-word dictionary terms."""
    held = set(_COMMAND_LEADS)
    for term in terms:
        held.update(word.lower() for word in term.split()[:-1])
    return held


def _live_delta(typed: str, raw: str, render, holds: set[str]) -> str:
    """Text that is safe to append now, given what was committed so far.

    Live typing never deletes, so anything a later word could rewrite waits:
    the last (possibly half-decoded) word, command leads, trailing punctuation.
    """
    words = raw.strip().split(" ")[:-1]
    while words and words[-1].strip(",.;:!?").lower() in holds:
        words.pop()
    stable = render(" ".join(words))[0].rstrip(" \t,.;:!?")
    return stable[len(typed):] if stable.startswith(typed) else ""


def _live_safe_hotkey(spec: str) -> bool:
    """Chunks are pasted while the hotkey is held: Shift/Alt/Win would turn Ctrl+V into something else."""
    spec = spec.lower()
    return not any(key in spec for key in ("shift", "alt", "win", "copilot"))


class LiveSession:
    """One hold of the hotkey: decode while the user speaks and type what is stable."""

    def __init__(self, source, make_streamer, render, type_text, may_type, holds, on_done, previous=None):
        self.source, self.make_streamer, self.render = source, make_streamer, render
        self.type_text, self.may_type, self.holds, self.on_done = type_text, may_type, holds, on_done
        self.previous = previous
        self.released = threading.Event()
        self.samples = None
        self.raw = self.final = self.typed = self.error = ""
        self.send = self.blocked = False
        self.thread = threading.Thread(target=self._run, name="metatron-live", daemon=True)

    def release(self, samples) -> None:
        self.samples = samples
        self.released.set()

    def _commit(self, _t0, _t1, text) -> None:
        self.raw += text

    def _type(self, text: str) -> None:
        if not text or self.blocked:
            return
        if not self.may_type():  # sticky: never resume half way through a sentence
            self.blocked = True
            return
        self.type_text(text)
        self.typed += text

    def _run(self) -> None:
        try:
            if self.previous is not None:  # keep utterances in order
                self.previous.join()
                self.previous = None
            streamer = self.make_streamer(self._commit)
            seen = fed = 0
            while not self.released.wait(0.1):
                with self.source._lock:
                    if self.released.is_set():
                        break
                    chunks = self.source._chunks[seen:]
                for chunk in chunks:
                    streamer.feed(chunk)
                    fed += len(chunk)
                seen += len(chunks)
                self._type(_live_delta(self.typed, self.raw, self.render, self.holds))
            streamer.feed(self.samples[fed:])
            streamer.flush()
            self.final, self.send = self.render(self.raw.strip())
            keep = len(os.path.commonprefix([self.typed, self.final]))
            if keep < len(self.typed):
                print(f"[metatron] live text diverged after {keep} characters", file=sys.stderr)
            self._type(self.final[keep:])
        except Exception as exc:
            self.error = str(exc)
        finally:
            self.on_done(self)


def _foreground_window() -> int:
    if os.name != "nt":
        return 0
    import ctypes
    return int(ctypes.WinDLL("user32").GetForegroundWindow() or 0)


def _foreground_app() -> dict[str, str]:
    """Best-effort foreground application identity without third-party deps."""
    if os.name != "nt":
        return {}
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return {}
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        title_buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, title_buf, len(title_buf))
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        exe = ""
        if handle:
            try:
                size = wintypes.DWORD(32768)
                buf = ctypes.create_unicode_buffer(size.value)
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    exe = Path(buf.value).name
            finally:
                kernel32.CloseHandle(handle)
        app_id = exe or f"pid:{int(pid.value)}"
        return {"app_id": app_id, "app_name": title_buf.value, "process_id": str(int(pid.value))}
    except Exception:
        return {}


def _build_server(engine_root: Path):
    engine_dir = engine_root / "engine"
    if not (engine_dir / "ezstt" / "server.py").is_file():
        raise FileNotFoundError(f"EZSTT engine not found under {engine_root}")
    sys.path.insert(0, str(engine_dir))
    # Force the pinned engine to use the intended root.  Do not inherit a stale
    # EZSTT_DIR from the shell because that can silently redirect model/config.
    os.environ["EZSTT_DIR"] = str(engine_root)

    from ezstt.config import DEFAULTS
    from ezstt.server import ProtocolError, Server
    from ezstt.app import App

    # Patch activation once at class level before Server._boot constructs App.
    # HotkeyListener therefore receives the privacy-aware callback from the
    # beginning, allowing policy to block capture before audio/transcription.
    native_on_activate = App._on_activate
    native_on_deactivate = App._on_deactivate

    def metatron_on_activate(app_self):
        if bool(getattr(app_self, "_metatron_privacy_paused", False)):
            app_self._emit("PRIVACY_PAUSED", "dictation paused for the active application")
            return
        was_capturing = app_self.is_capturing
        native_on_activate(app_self)
        start_live = getattr(app_self, "_metatron_start_live", None)
        if start_live is not None and app_self.is_capturing and not was_capturing:
            start_live()

    def metatron_on_deactivate(app_self):
        live = getattr(app_self, "_metatron_live", None)
        if live is None:
            return native_on_deactivate(app_self)
        # Mirrors App._on_deactivate, but the audio goes to the live session
        # instead of the batch queue. Runs in the keyboard hook: stay fast.
        with app_self._lock:
            if not app_self._capturing:
                return
            app_self._capturing = False
            app_self._metatron_live = None
            if app_self._watchdog is not None:
                app_self._watchdog.cancel()
                app_self._watchdog = None
            live.release(app_self.source.stop())

    App._on_activate = metatron_on_activate
    App._on_deactivate = metatron_on_deactivate

    class MetatronServer(Server):
        def _cmd_list_ov_devices(self, params):
            # Pinned EZSTT supports NPU and CPU. Do not advertise GPU merely
            # because OpenVINO sees one; a truthful fallback list is better.
            try:
                import openvino
                available = [str(x) for x in openvino.Core().available_devices]
                classes = {_device_class(x) for x in available}
                devices = [kind for kind in ("NPU", "CPU") if kind in classes]
                if not devices:
                    devices = ["CPU"]
            except Exception:
                available = []
                devices = ["NPU", "CPU"]
            return {"devices": devices, "raw_devices": available}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._dictionary: list[tuple[re.Pattern[str], str, str]] = []
            self._context_awareness = True
            self._cleanup_enabled = True
            self._live_typing = True
            self._last_live: threading.Thread | None = None
            self._format_dictation = _load_formatter()
            self._default_context_profile = "general"
            self._policy = {
                "app_id": "",
                "paused": False,
                "allow_context": True,
                "context_profile": "general",
            }
            self._active_app: dict[str, str] = {}
            self._app_thread: threading.Thread | None = None

            from ezstt import inject as inject_module
            self._inject_module = inject_module
            self._native_inject_text = inject_module.inject_text

            def metatron_inject_text(text, *iargs, **ikwargs):
                raw_text = str(text)
                active = dict(self._active_app)
                policy = dict(self._policy)
                policy_matches = bool(
                    active.get("app_id")
                    and str(active.get("app_id")).casefold() == str(policy.get("app_id") or "").casefold()
                )
                # Re-check at injection to close the race where focus changes
                # after capture started but before transcription finished.
                if policy_matches and policy.get("paused"):
                    app = self.app
                    if app is not None:
                        setattr(app, "_metatron_suppress_next_injected", True)
                    self._send({
                        "event": "transcript",
                        "text": raw_text,
                        "raw_text": raw_text,
                        "final": True,
                        "status": "privacy_paused",
                        **active,
                        "context_profile": (policy.get("context_profile") if policy_matches else self._default_context_profile) or self._default_context_profile,
                    })
                    return None
                final_text, send, matched = self._render(raw_text)
                result = self._native_inject_text(final_text, *iargs, **ikwargs)
                if send:
                    self._press_enter()
                self._send_transcript(raw_text, final_text, matched, active, policy)
                return result

            inject_module.inject_text = metatron_inject_text

            native_emit = App._emit

            def metatron_emit(app_self, state, detail=""):
                if state == "INJECTED" and bool(getattr(app_self, "_metatron_suppress_next_injected", False)):
                    setattr(app_self, "_metatron_suppress_next_injected", False)
                    return native_emit(app_self, "PRIVACY_PAUSED", "text injection suppressed by active-app privacy policy")
                return native_emit(app_self, state, detail)

            self._native_app_emit = native_emit
            App._emit = metatron_emit

        def _boot(self):
            # Server.run sends protocol hello/config before _boot is started, so
            # launching active-app monitoring here preserves the upstream rule
            # that hello is always the first JSONL line.
            super()._boot()
            if self.app is not None:
                self.app._metatron_start_live = self._start_live
            if self._app_thread is None:
                self._app_thread = threading.Thread(target=self._active_app_loop, name="metatron-active-app", daemon=True)
                self._app_thread.start()

        def run(self):
            try:
                return super().run()
            finally:
                self._inject_module.inject_text = self._native_inject_text
                App._on_activate = native_on_activate
                App._on_deactivate = native_on_deactivate
                App._emit = self._native_app_emit

        def _active_app_loop(self):
            last_app_id = ""
            while not self._shutdown.wait(0.35):
                app = _foreground_app()
                if not app:
                    continue
                app_id = str(app.get("app_id") or "")
                if app_id.casefold() == last_app_id.casefold():
                    continue
                last_app_id = app_id
                self._active_app = app
                # Fail open until Metatron answers with the rule for this exact
                # app.  A pause rule from the previous app must never bleed into
                # the newly focused process during the policy round-trip.
                if self.app is not None:
                    setattr(self.app, "_metatron_privacy_paused", False)
                self._send({"event": "active_app", **app})

        def _wait_for_placement(self, requested: str, timeout_s: float = 180.0) -> dict[str, Any]:
            deadline = time.monotonic() + timeout_s
            last = "engine has not created the application yet"
            while time.monotonic() < deadline:
                app = self.app
                if app is None:
                    time.sleep(0.05)
                    continue
                if app.is_loading:
                    last = "model is still loading"
                    time.sleep(0.1)
                    continue
                transcriber = app.transcriber
                if transcriber is None:
                    raise ProtocolError("no_model", "no EZSTT model is loaded")
                proof = _placement_payload(transcriber, requested)
                if proof["placement_verified"]:
                    return proof
                reported = _device_class(getattr(transcriber, "device", ""))
                last = (
                    f"requested={requested!r}, transcriber={getattr(transcriber, 'device', '')!r}, "
                    f"execution_devices={proof['execution_devices']!r}"
                )
                if reported != _device_class(requested):
                    time.sleep(0.1)
                    continue
                if proof["execution_devices"]:
                    break
                time.sleep(0.1)
            raise ProtocolError("placement_unverified", f"could not verify STT placement: {last}")

        def _render(self, raw: str) -> tuple[str, bool, list[str]]:
            cleaned, send = self._format_dictation(raw) if self._cleanup_enabled else (raw, False)
            final, matched = _apply_dictionary(cleaned, self._dictionary)
            return final, send, matched

        def _send_transcript(self, raw, final_text, matched, active, policy, status="completed"):
            matches = bool(active.get("app_id")) and str(active.get("app_id")).casefold() == str(
                policy.get("app_id") or "").casefold()
            self._send({
                "event": "transcript",
                "text": final_text,
                "raw_text": raw if final_text != raw else "",
                "final": True,
                "status": status,
                **active,
                "context_profile": (policy.get("context_profile") if matches else "") or self._default_context_profile,
                "dictionary_matches": matched,
            })

        def _start_live(self):
            app = self.app
            app._metatron_live = None
            cfg = app.cfg
            if not (self._live_typing and cfg.injection_method == "paste" and _live_safe_hotkey(cfg.hotkey)
                    and hasattr(app.transcriber, "encode_window") and hasattr(app.source, "_chunks")):
                return  # batch dictation on release
            from ezstt.parakeet import ParakeetChunkStreamer

            window = _foreground_window()

            def may_type() -> bool:
                current = str(self._active_app.get("app_id") or "").casefold()
                paused = self._policy.get("paused") and current == str(self._policy.get("app_id") or "").casefold()
                return not paused and _foreground_window() == window

            def type_text(text):
                self._native_inject_text(text, method="paste", restore_clipboard=cfg.restore_clipboard,
                                         paste_delay_ms=cfg.paste_delay_ms)

            transcriber = app.transcriber
            live = LiveSession(
                app.source,
                lambda on_committed: ParakeetChunkStreamer(transcriber, app.infer_lock, on_committed=on_committed),
                lambda raw: self._render(raw)[:2],
                type_text, may_type,
                _hold_words([term for _, _, term in self._dictionary]),
                self._finish_live, self._last_live)
            self._last_live = live.thread
            app._metatron_live = live
            live.thread.start()

        def _finish_live(self, live):
            app = self.app
            if live.error:
                app._emit("ERROR", f"live transcription failed: {live.error}")
            elif not live.raw.strip():
                app._emit("NOSPEECH", "(no speech detected)")
            else:
                if live.send and not live.blocked and live.may_type():
                    self._press_enter()
                self._send_transcript(live.raw.strip(), live.final, self._render(live.raw.strip())[2],
                                      dict(self._active_app), dict(self._policy))
                app._emit("INJECTED", "live text typed" if not live.blocked
                          else "typing stopped: the window changed")
            app._idle_after_result()

        def _press_enter(self):
            inject = self._inject_module
            time.sleep(0.15)  # let the target app consume the paste first
            deadline = time.monotonic() + 1.0  # a still-held Ctrl would make this Ctrl+Enter
            while inject.user32.GetAsyncKeyState(inject.VK_CONTROL) & 0x8000 and time.monotonic() < deadline:
                time.sleep(0.02)
            inject._send([inject._key_event(vk=inject.VK_RETURN),
                          inject._key_event(vk=inject.VK_RETURN, flags=inject.KEYEVENTF_KEYUP)])

        def _cmd_set_config(self, params):
            if not isinstance(params, dict) or not params:
                raise ProtocolError("bad_request", "set_config needs a non-empty object")
            upstream = _filtered_upstream_config(params, set(DEFAULTS))
            unknown = sorted(set(params) - set(upstream) - METATRON_ONLY_CONFIG_KEYS)
            if unknown:
                raise ProtocolError("unknown_key", f"unknown config keys: {', '.join(unknown)}")
            self._context_awareness = bool(params.get("context_awareness", self._context_awareness))
            self._cleanup_enabled = bool(params.get("cleanup_enabled", self._cleanup_enabled))
            self._default_context_profile = str(params.get("default_context_profile") or self._default_context_profile)
            self._live_typing = bool(params.get("live_typing", self._live_typing))
            result = super()._cmd_set_config(upstream) if upstream else self._config_payload()
            requested = str(upstream.get("device") or self.cfg.device).upper()
            proof = self._wait_for_placement(requested)
            return {
                **result,
                **proof,
                "metatron_compat": 2,
                "ezstt_revision": PINNED_EZSTT_REVISION,
                "capabilities": {
                    "active_app": os.name == "nt",
                    "app_policy": True,
                    "personalization": True,
                },
            }

        def _cmd_set_personalization(self, params):
            if not isinstance(params, dict):
                raise ProtocolError("bad_request", "set_personalization needs an object")
            entries = params.get("dictionary") or []
            if not isinstance(entries, list):
                raise ProtocolError("bad_request", "dictionary must be a list")
            self._dictionary = _compile_dictionary(entries)
            self._context_awareness = bool(params.get("context_awareness", True))
            self._default_context_profile = str(params.get("default_context_profile") or "general")[:64]
            return {
                "supported": True,
                "dictionary_count": len(self._dictionary),
                "context_awareness": self._context_awareness,
                "default_context_profile": self._default_context_profile,
            }

        def _cmd_set_app_policy(self, params):
            if not isinstance(params, dict):
                raise ProtocolError("bad_request", "set_app_policy needs an object")
            app_id = str(params.get("app_id") or "").strip()
            if not app_id:
                raise ProtocolError("bad_request", "set_app_policy needs app_id")
            self._policy = {
                "app_id": app_id,
                "paused": bool(params.get("paused", False)),
                "allow_context": bool(params.get("allow_context", True)),
                "context_profile": str(params.get("context_profile") or self._default_context_profile)[:64],
            }
            current_id = str(self._active_app.get("app_id") or "")
            applied = bool(current_id and current_id.casefold() == app_id.casefold())
            if self.app is not None:
                setattr(self.app, "_metatron_privacy_paused", bool(applied and self._policy["paused"]))
            return {"supported": True, "applied": applied, **self._policy}

    return MetatronServer


def main() -> int:
    parser = argparse.ArgumentParser(description="Metatron-compatible EZSTT JSONL sidecar")
    parser.add_argument("--engine-root", required=True)
    parser.add_argument("--config", default="")
    parser.add_argument("--wav", default="", help="test-only WAV source instead of microphone")
    args = parser.parse_args()

    engine_root = Path(args.engine_root).expanduser().resolve()
    server_cls = _build_server(engine_root)

    try:
        sys.stdout.reconfigure(line_buffering=True, encoding="utf-8", errors="replace")
    except Exception:
        pass
    proto_out = sys.stdout
    sys.stdout = sys.stderr

    from ezstt import audio, paths
    from ezstt.config import load_config

    config_path = args.config or str(paths.config_path())
    cfg = load_config(config_path)
    if args.wav:
        wav = str(Path(args.wav).resolve())
        make_source = lambda: audio.WavSource(wav, cfg.sample_rate)
    else:
        make_source = lambda: audio.MicSource.from_config(cfg)

    server_cls(cfg, make_source, proto_out).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

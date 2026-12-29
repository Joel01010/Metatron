from __future__ import annotations

import threading
import time
from typing import Any

from .approvals import ApprovalStore
from .config import AppConfig, MEMORY_PROFILES
from . import __version__
from .db import Database
from .events import EventBus
from .presence import PresenceController
from .audio_focus import AudioFocusController
from .tts import TTSManager, TTSSettings, SpeechPriority
from .kanban import Kanban
from .memory import ModelBroker, Reservation
from .models import DEFAULT_MODELS, model_catalog
from .runs import RunStore
from .scheduler import Scheduler
from .telemetry import Telemetry, process_tree_charge_mib, system_memory
from .agents.registry import AgentRegistry
from .agents.hermes import HermesLocalAdapter, HermesCloudAdapter
from .agents.codex import CodexAdapter
from .agents.claude import ClaudeCodeAdapter
from .agents.opencode import OpenCodeAdapter
from .hardware import HardwareManager
from .settings import SettingsStore
from .speech import SpeechRuntime, SpeechSettings, speech_command_from_env
from .cleanup import CleanupManager, RuleCleaner, S1MiniWorkerProvider
from .workers import JsonlWorkerSupervisor
from .secret_store import DPAPISecretStore, MemorySecretStore
from .productivity import DictationHistory, VocabularyStore, AppRuleStore
from .diagnostics import DiagnosticsService


class Metatron:
    def __init__(self, config: AppConfig | None = None):
        self.config = config or AppConfig.default()
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(self.config.data_dir / "metatron.sqlite3")
        self.bus = EventBus(self.db)
        self.kanban = Kanban(self.db, self.bus)
        self.approvals = ApprovalStore(self.db, self.bus)
        self.runs = RunStore(self.db, self.bus)
        self.scheduler = Scheduler(self.db, self.bus)
        self.telemetry = Telemetry(self.db, self.config.telemetry_retention_h)
        self.settings = SettingsStore(self.db, self.bus)
        self.history = DictationHistory(self.db, self.bus)
        self.vocabulary = VocabularyStore(self.db, self.bus)
        self.app_rules = AppRuleStore(self.db, self.bus)
        try:
            self.secrets = DPAPISecretStore(self.config.data_dir / "secrets")
        except RuntimeError:
            self.secrets = MemorySecretStore()
        # Environment variables still override the secure store for deployment
        # automation, but ordinary persisted secrets never enter SQLite.
        if not self.config.eop_api_key:
            self.config.eop_api_key = self.secrets.get("eop_api_key")
        if not self.config.ezra_api_key:
            self.config.ezra_api_key = self.secrets.get("ezra_api_key")
        self.hardware = HardwareManager(self.db, self.bus, winml_python=self.config.winml_python)
        self.memory = self._build_memory_broker(self.config.memory_profile)
        self.presence = PresenceController(self.bus)
        self.presence.set_quality(self.config.presence_quality, source="config")
        self.audio_focus = AudioFocusController(
            self.bus, suppress_during_tts=self.config.tts_echo_guard,
            tail_ms=self.config.tts_capture_tail_ms, barge_in=self.config.tts_barge_in,
        )
        self.tts = self._build_tts_manager()
        self.speech = self._build_speech_manager()
        self.cleanup = self._build_cleanup_manager()
        if self.speech.settings.auto_start and self.speech.configured:
            threading.Thread(target=self._start_speech_safely, name="speech-autostart", daemon=True).start()
        self.agents = AgentRegistry()
        self._register_default_agents()
        self._bind_agent_eviction_hooks()
        self._sync_agents_to_db()
        self.diagnostics = DiagnosticsService(self)
        self._product_unsubscribe = self.bus.subscribe(self._handle_product_event)
        self._stop = threading.Event()
        self._maintenance: threading.Thread | None = None
        if self.config.enable_background_maintenance:
            self._maintenance = threading.Thread(target=self._maintenance_loop, name="metatron-maint", daemon=True)
            self._maintenance.start()

    def _build_memory_broker(self, profile_name: str) -> ModelBroker:
        profile = MEMORY_PROFILES[profile_name]
        # Backend/pet are always-resident. UI is charged only while open by the
        # future Tauri host, so it is registered as a managed optional resource.
        fixed = profile.backend_target_mib + profile.pet_target_mib
        broker = ModelBroker(profile.hard_limit_mib, fixed_mib=fixed, headroom_mib=profile.reserve_headroom_mib)
        broker.register(Reservation(
            name="dashboard-webview", estimated_mib=max(1, profile.ui_target_mib or 1),
            evictable=True, priority=72, idle_unload_s=None, exclusive_group="ui",
            metadata={"kind": "ui"},
        ))
        broker.register(Reservation(
            name="presence-orb-renderer", estimated_mib=180,
            evictable=True, priority=85, idle_unload_s=None, exclusive_group="presence",
            metadata={"kind": "presence", "quality": "balanced"},
        ))
        for spec in DEFAULT_MODELS:
            estimate = spec.estimated_ram_mib
            idle = spec.idle_unload_s
            if spec.id == "kokoro-82m-tts":
                model_name = str(self.config.kokoro_model_path or "").lower()
                if ".int8." in model_name:
                    estimate = 260
                elif ".fp16." in model_name:
                    estimate = 330
                idle = self.config.tts_idle_unload_s
            broker.register(Reservation(
                spec.id, estimate,
                evictable=True,
                priority=spec.priority,
                idle_unload_s=idle,
                exclusive_group=spec.exclusive_group,
                metadata={"role": spec.role, "runtime": spec.runtime},
            ))
        # Placement-aware provisional reservations. Until real Windows p95
        # measurements are recorded, admission uses the worst candidate so a
        # CPU fallback cannot silently blow past an NPU-sized reservation.
        broker.set_placement_estimates("parakeet-unified-en-0.6b", {"NPU": 1050, "GPU": 1250, "CPU": 1600})
        broker.set_placement_estimates("orukeet-int8", {"NPU": 900, "GPU": 1100, "CPU": 1450})
        broker.set_placement_estimates("s1-mini-by-superwhisper", {"NPU": 600, "GPU": 650, "CPU": 800})

        # E.O.P. is a local orchestration service, not a coding-agent slot.
        # It may remain connected while one coding agent executes underneath it.
        broker.register(Reservation(
            name="agent:eop", estimated_mib=384, evictable=True, priority=80,
            idle_unload_s=None, exclusive_group="local-service",
            metadata={"role": "local-service"},
        ))
        # Coding runtimes are mutually constrained by max_local_agents. Their
        # estimates are replaced by measured process-tree RSS while running.
        for name, mib in (("agent:codex", 384), ("agent:claude-code", 512),
                          ("agent:opencode", 512)):
            broker.register(Reservation(
                name=name, estimated_mib=mib, evictable=True, priority=80,
                idle_unload_s=None, exclusive_group="local-agent",
                metadata={"role": "coding-agent"},
            ))
        # Reserve the always-on floating presence. The frontend will later
        # replace the estimate with measured WebView/GPU-process RSS.
        try:
            broker.load("presence-orb-renderer")
        except Exception:
            pass
        return broker


    def _build_tts_manager(self) -> TTSManager:
        return TTSManager(
            bus=self.bus,
            broker=self.memory,
            presence=self.presence,
            telemetry=self.telemetry,
            db=self.db,
            data_dir=self.config.data_dir,
            settings=TTSSettings(
                enabled=self.config.tts_enabled,
                mode=self.config.tts_mode,
                priority_threshold=self.config.tts_priority_threshold,
                voice=self.config.tts_voice,
                speed=self.config.tts_speed,
                playback=self.config.tts_playback,
            ),
            kokoro_python=self.config.kokoro_python,
            kokoro_model_path=self.config.kokoro_model_path,
            kokoro_voices_path=self.config.kokoro_voices_path,
            piper_bin=self.config.piper_bin,
            piper_model_path=self.config.piper_model_path,
            audio_focus=self.audio_focus,
        )

    def _build_speech_manager(self) -> SpeechRuntime:
        speech_cfg = self.settings.get("speech") or {}
        speech_cmd = speech_command_from_env()
        if not speech_cmd and self.config.speech_command:
            import shlex, os
            speech_cmd = shlex.split(self.config.speech_command, posix=os.name != "nt")
        return SpeechRuntime(
            command=speech_cmd, broker=self.memory, hardware=self.hardware, bus=self.bus, presence=self.presence,
            settings=SpeechSettings(
                enabled=bool(speech_cfg.get("enabled", self.config.speech_enabled)),
                auto_start=bool(speech_cfg.get("auto_start", self.config.speech_auto_start)),
                model=str(speech_cfg.get("model", self.config.speech_model)),
                device_order=("NPU", "GPU", "CPU"),
                cleanup_enabled=bool(speech_cfg.get("cleanup_enabled", True)),
                live_typing=bool(speech_cfg.get("live_typing", True)),
                injection_method=str(speech_cfg.get("injection_method", self.config.speech_injection_method)),
                mode=str(speech_cfg.get("mode", self.config.speech_mode)),
                hotkey=str(speech_cfg.get("hotkey", self.config.speech_hotkey)),
                privacy_pause_enabled=bool((self.settings.get("dictation") or {}).get("privacy_pause_enabled", True)),
                context_awareness=bool((self.settings.get("dictation") or {}).get("context_awareness", True)),
                dictionary_enabled=bool((self.settings.get("dictation") or {}).get("dictionary_enabled", True)),
                default_context_profile=str((self.settings.get("dictation") or {}).get("default_context_profile", "general")),
            ),
            log_path=str(self.config.data_dir / "logs" / "speech.log"),
            app_policy=self.app_rules.evaluate,
            vocabulary_provider=lambda: self.vocabulary.enabled_terms(limit=1000),
        )

    def _build_cleanup_manager(self) -> CleanupManager:
        command = []
        raw = str(self.config.s1_command or "").strip()
        if raw:
            import shlex, os
            command = shlex.split(raw, posix=os.name != "nt")
        if not command:
            return CleanupManager(RuleCleaner(), None)
        worker = JsonlWorkerSupervisor(
            name="s1-mini-by-superwhisper", command=command, broker=self.memory,
            log_path=str(self.config.data_dir / "logs" / "s1-mini.log"), request_timeout_s=30.0,
        )
        return CleanupManager(RuleCleaner(), S1MiniWorkerProvider(worker))

    def _start_speech_safely(self) -> None:
        try:
            self.speech.start(origin='auto-start')
        except Exception as exc:
            self.bus.emit("speech.runtime.error", "speech", {"error": str(exc)})

    def _handle_product_event(self, event: Any) -> None:
        if event.topic != "speech.transcript.final":
            return
        payload = dict(event.payload or {})
        # A paused-app transcript is deliberately non-persistable.  The speech
        # adapter may emit it for immediate UI/accountability, but privacy pause
        # means no history or vocabulary learning from that capture.
        if str(payload.get("status") or "").strip().lower() == "privacy_paused":
            return
        privacy = self.settings.get("privacy") or {}
        if not bool(privacy.get("save_transcripts", False)):
            return
        text = str(payload.get("text") or "")
        if not text:
            return
        actual = self.speech.status().get("actual_device") or {}
        try:
            self._record_transcript(payload, text, actual)
        except Exception as exc:
            # The bus swallows subscriber errors, so a failed write would lose
            # the dictation silently. Report it on the memory-only lane, which
            # still works when SQLite is the thing that failed. Never log text.
            self.bus.emit_ephemeral("history.record_failed", "dictation", {
                "error": type(exc).__name__, "message": str(exc)[:200],
            })

    def _record_transcript(self, payload: dict[str, Any], text: str, actual: dict[str, Any]) -> None:
        self.history.record(
            text, raw_text=str(payload.get("raw_text") or ""),
            app_id=str(payload.get("app_id") or ""), app_name=str(payload.get("app_name") or ""),
            context_profile=str(payload.get("context_profile") or "general"),
            language=str(payload.get("language") or "en"), model=str(payload.get("model") or self.speech.settings.model),
            device_kind=str(actual.get("kind") or payload.get("device_kind") or ""), provider=str(actual.get("provider") or payload.get("provider") or ""),
            status=str(payload.get("status") or "completed"), duration_ms=payload.get("duration_ms"),
            error=str(payload.get("error") or ""), metadata={"injection_method": self.speech.settings.injection_method},
        )
        if bool((self.settings.get("dictation") or {}).get("dictionary_enabled", True)):
            self.vocabulary.observe_text(text)

    def _register_default_agents(self) -> None:
        logs = str(self.config.data_dir / "logs")
        self.agents.register(HermesLocalAdapter(
            id="eop", label="E.O.P. / Hermes Local", kind="hermes-local",
            base_url=self.config.eop_url, api_key=self.config.eop_api_key, remote=False,
            start_command=self.config.eop_start_command, cwd=self.config.eop_workspace))
        ezra_url = self.config.ezra_url
        if not ezra_url and self.config.ezra_host:
            ezra_url = f"http://{self.config.ezra_host}:9200"
        self.agents.register(HermesCloudAdapter(
            id="ezra", label="Ezra / Hermes Cloud", kind="hermes-cloud",
            base_url=ezra_url, api_key=self.config.ezra_api_key, remote=True))
        self.agents.register(CodexAdapter(log_dir=logs))
        self.agents.register(ClaudeCodeAdapter(log_dir=logs))
        self.agents.register(OpenCodeAdapter(log_dir=logs))


    def _bind_agent_eviction_hooks(self) -> None:
        """Make memory eviction stop the *real* local runtime, not just accounting.

        Ezra is remote and has no local reservation. E.O.P. only terminates when
        Metatron started its process; externally managed E.O.P. remains external.
        """
        for agent_id in ("eop", "codex", "claude-code", "opencode"):
            agent = self.agents.get(agent_id)
            self.memory.set_unload_callback(
                f"agent:{agent_id}",
                lambda agent=agent: agent.stop(),
            )

    def _sync_agents_to_db(self) -> None:
        now = time.time()
        for a in self.agents.list(include_detect=False):
            agent_id = a["id"]
            kind = a["kind"]
            label = a["label"]
            transport = "ssh" if agent_id == "ezra" else "local"
            self.db.execute(
                """INSERT INTO agents(id,kind,label,transport,created_at,updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET kind=excluded.kind,label=excluded.label,
                   transport=excluded.transport,updated_at=excluded.updated_at""",
                (agent_id, kind, label, transport, now, now),
            )

    def _maintenance_loop(self) -> None:
        next_telemetry = 0.0
        next_prune = 0.0
        while not self._stop.wait(self.config.scheduler_tick_s):
            now_wall = time.time()
            now_mono = time.monotonic()
            try:
                evicted = self.memory.sweep_idle(now_mono)
                evicted += self.memory.reconcile()
                for name in dict.fromkeys(evicted):
                    self.bus.emit("memory.eviction", "memory", {"resource": name, "reason": "maintenance"})
                self.tts.maintenance()
                self.speech.maintenance()
                self.approvals.expire(now_wall)
                self.runs.release_expired(now_wall)
                self._materialize_due_schedules(now_wall)
                if now_wall >= next_telemetry:
                    self.telemetry.sample_core(persist=True)
                    self._learn_agent_memory()
                    self._release_finished_transient_agents()
                    self.apply_system_pressure()
                    next_telemetry = now_wall + max(1.0, self.config.telemetry_interval_s)
                if now_wall >= next_prune:
                    self.telemetry.prune(now_wall)
                    self.db.prune_events(self.config.event_retention)
                    dcfg = self.settings.get("dictation") or {}
                    pruned_history = self.history.prune(max_items=int(dcfg.get("history_max_items",5000)), older_than_days=int(dcfg.get("history_days",30)))
                    if pruned_history: self.bus.emit("history.pruned","maintenance",{"count":pruned_history})
                    next_prune = now_wall + 900
            except Exception as exc:
                self.bus.emit("maintenance.error", "core", {"error": type(exc).__name__, "message": str(exc)[:500]})

    def _learn_agent_memory(self) -> None:
        for agent in self.agents.list(include_detect=False):
            pid = agent.get("pid")
            if not pid:
                continue
            measured, measure_kind = process_tree_charge_mib(int(pid))
            if measured is not None:
                self.telemetry.record(agent["id"], measure_kind, measured, "MiB")
                resource_name = f"agent:{agent['id']}"
                try:
                    self.memory.set_measured_mib(resource_name, measured)
                    self.memory.set_metadata(resource_name, measurement_kind=measure_kind)
                except KeyError:
                    pass
        evicted = self.memory.reconcile()
        for name in evicted:
            self.bus.emit("memory.eviction", "memory", {"resource": name, "reason": "measured-rss"})

    def _release_finished_transient_agents(self) -> None:
        for agent_id in self.agents.ids():
            if agent_id == "ezra":
                continue
            agent = self.agents.get(agent_id)
            if not bool(getattr(agent, "transient", False)):
                continue
            if agent.status().state.value != "running":
                try:
                    self.memory.unload(f"agent:{agent_id}")
                except KeyError:
                    pass

    def apply_system_pressure(
        self,
        available_mib: float | None = None,
        commit_percent: float | None = None,
    ) -> dict[str, Any]:
        """Reduce optional residency when Windows itself is under pressure.

        Pressure is asserted by either low physical availability or high system
        commit.  The latter catches paging/commit exhaustion that a physical-RAM
        check alone can miss.  Recovery is intentionally one-way: optional
        resources stay unloaded until the user's next explicit action.
        """
        snapshot = system_memory()
        if available_mib is None:
            raw = snapshot.get("available_mib")
            available_mib = None if raw is None else float(raw)
        if commit_percent is None:
            used = snapshot.get("commit_used_mib")
            limit = snapshot.get("commit_limit_mib")
            if used is not None and limit not in (None, 0):
                commit_percent = float(used) / float(limit) * 100.0

        minimum = float(self.config.memory.min_system_available_mib)
        max_commit = float(self.config.memory.max_system_commit_percent)
        low_available = available_mib is not None and available_mib < minimum
        high_commit = commit_percent is not None and commit_percent >= max_commit
        if not low_available and not high_commit:
            return {
                "pressure": False,
                "available_mib": available_mib,
                "minimum_mib": minimum,
                "commit_percent": commit_percent,
                "max_commit_percent": max_commit,
                "evicted": [],
            }

        evicted: list[str] = []
        # Cleanup/TTS are recomputable and are the first ML workers to sacrifice.
        for name in ("s1-mini-by-superwhisper", "kokoro-82m-tts", "piper-en-tts", "windows-sapi-tts"):
            if name == "kokoro-82m-tts" and self.tts.status().get("speaking"):
                continue
            try:
                resource = next((r for r in self.memory.status()["resources"] if r["name"] == name), None)
                if resource and resource["loaded"]:
                    self.memory.unload(name)
                    evicted.append(name)
            except Exception:
                pass

        # Rendering degrades instead of disappearing. One procedural shader at
        # reduced resolution is cheaper than destroying the user's presence.
        if self.presence.snapshot().get("quality") != "eco":
            self.memory.set_estimated_mib("presence-orb-renderer", 90)
            self.presence.set_quality("eco", source="memory-pressure")

        reasons = []
        if low_available:
            reasons.append("low-available-memory")
        if high_commit:
            reasons.append("high-system-commit")
        payload = {
            "available_mib": available_mib,
            "minimum_mib": minimum,
            "commit_percent": commit_percent,
            "max_commit_percent": max_commit,
            "reasons": reasons,
            "evicted": evicted,
            "action": "eco-presence",
        }
        self.bus.emit("memory.pressure", "memory", payload)
        return {"pressure": True, **payload}

    def _materialize_due_schedules(self, now: float | None = None) -> list[dict[str, Any]]:
        created = []
        for item in self.scheduler.due(now):
            template = dict(item.get("task_template") or {})
            title = str(template.pop("title", item["label"]))
            template.setdefault("status", "ready")
            if item.get("agent_id") and "agent_id" not in template:
                template["agent_id"] = item["agent_id"]
            metadata = dict(template.get("metadata") or {})
            metadata.update({"schedule_id": item["id"], "missed_intervals": item.get("missed_intervals", 0)})
            template["metadata"] = metadata
            task = self.kanban.create(title, **template)
            created.append(task)
        return created

    def _active_local_agent_slots(self, exclude: str | None = None) -> set[str]:
        out: set[str] = set()
        for r in self.memory.status()["resources"]:
            if not r["loaded"] or r.get("metadata", {}).get("role") != "coding-agent":
                continue
            agent_id = r["name"].split(":", 1)[1]
            if agent_id != exclude:
                out.add(agent_id)
        return out

    def start_agent(self, agent_id: str) -> dict:
        agent = self.agents.get(agent_id)
        resource_name = f"agent:{agent_id}"
        transient = bool(getattr(agent, "transient", False))
        # Transient adapters (Claude print mode) do not reserve RAM until a task
        # actually launches. Ezra is remote and does not count locally.
        if agent_id != "ezra" and not transient:
            loaded_agent_ids = self._active_local_agent_slots(exclude=agent_id)
            limit = self.config.memory.max_local_agents
            if len(loaded_agent_ids) >= limit:
                labels = {a["id"]: a["label"] for a in self.agents.list(include_detect=False)}
                names = ", ".join(labels.get(i, i) for i in sorted(loaded_agent_ids))
                raise RuntimeError(f"local-agent limit ({limit}) reached; stop {names} first")
            system = system_memory()
            available = system.get("available_mib")
            minimum = self.config.memory.min_system_available_mib
            if available is not None and float(available) < minimum:
                raise RuntimeError(
                    f"system memory guard: only {float(available):.0f} MiB available; {minimum} MiB required"
                )
            commit_used = system.get("commit_used_mib")
            commit_limit = system.get("commit_limit_mib")
            if commit_used is not None and commit_limit not in (None, 0):
                commit_pct = float(commit_used) / float(commit_limit) * 100.0
                if commit_pct >= float(self.config.memory.max_system_commit_percent):
                    raise RuntimeError(
                        f"system commit guard: {commit_pct:.1f}% committed; "
                        f"limit is {self.config.memory.max_system_commit_percent:.1f}%"
                    )
            self.memory.load(resource_name)
        try:
            status = agent.start().to_dict()
        except Exception:
            if agent_id != "ezra" and not transient:
                self.memory.unload(resource_name)
            raise
        if status["state"] == "error" and agent_id != "ezra" and not transient:
            self.memory.unload(resource_name)
        self.bus.emit("agent.started", "core", {"agent_id": agent_id, "state": status["state"]})
        return status

    def submit_agent(self, agent_id: str, task: dict[str, Any]) -> dict:
        agent = self.agents.get(agent_id)
        transient = bool(getattr(agent, "transient", False))
        resource_name = f"agent:{agent_id}"
        if agent_id != "ezra":
            loaded = self._active_local_agent_slots(exclude=agent_id)
            # E.O.P. itself is a local service, so only coding-agent adapters
            # consume execution slots.
            counts_slot = agent_id in {"codex", "claude-code", "opencode"}
            if counts_slot and len(loaded) >= self.config.memory.max_local_agents:
                raise RuntimeError("local-agent concurrency limit reached")
            self.memory.load(resource_name)
        try:
            result = agent.submit(task)
        except Exception:
            if agent_id != "ezra" and transient:
                self.memory.unload(resource_name)
            raise
        if not result.get("accepted", False) and agent_id != "ezra" and transient:
            self.memory.unload(resource_name)
        self.bus.emit("agent.submitted", "core", {"agent_id": agent_id, "accepted": bool(result.get("accepted"))})
        return result

    def stop_agent(self, agent_id: str) -> dict:
        status = self.agents.get(agent_id).stop().to_dict()
        if agent_id != "ezra":
            name = f"agent:{agent_id}"
            try:
                self.memory.unload(name)
            except KeyError:
                pass
        self.bus.emit("agent.stopped", "core", {"agent_id": agent_id, "state": status["state"]})
        return status

    def automation_snapshot(self, limit: int = 80) -> dict[str, Any]:
        limit = min(max(1, int(limit)), 250)
        return {
            "schedules": self.scheduler.list(False),
            "approvals": self.approvals.list(None, limit),
            "runs": self.runs.list(None, limit),
            "agents": self.agents.list(include_detect=False),
        }

    def run_task(self, task_id: str) -> dict[str, Any]:
        task = self.kanban.get(task_id)
        agent_id = str(task.get("agent_id") or "").strip()
        if not agent_id:
            raise ValueError("task must be assigned to an agent before it can run")
        # One card, one live run: a second Run would submit the same work twice.
        if task.get("status") == "running" or any(
            r["state"] in {"queued", "leased", "running", "waiting"}
            for r in self.runs.list(task_id, 50)
        ):
            raise RuntimeError("task already has an active run; refresh or cancel it first")
        run = self.runs.create(task_id, agent_id, {"source": "dashboard", "task_title": task.get("title")})
        self.runs.set_state(run["id"], "running", "user")
        try:
            result = self.submit_agent(agent_id, task)
        except Exception as exc:
            self.runs.update_metadata(run["id"], {"submission_error": f"{type(exc).__name__}: {exc}"})
            self.runs.set_state(run["id"], "failed", "core", exit_code=1)
            self.kanban.move(task_id, "blocked", "core")
            raise
        self.runs.update_metadata(run["id"], {"submission": result})
        if not bool(result.get("accepted")):
            self.runs.set_state(run["id"], "failed", "core", exit_code=1)
            self.kanban.move(task_id, "blocked", "core")
        else:
            self.kanban.move(task_id, "running", "user")
        return {"run": self.runs.get(run["id"]), "submission": result, "task": self.kanban.get(task_id)}

    @staticmethod
    def _remote_terminal_state(payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return None
        candidate = payload.get("state") or payload.get("status")
        if candidate is None and isinstance(payload.get("job"), dict):
            candidate = payload["job"].get("state") or payload["job"].get("status")
        value = str(candidate or "").strip().lower()
        if value in {"done", "complete", "completed", "success", "succeeded"}:
            return "succeeded"
        if value in {"failed", "error"}:
            return "failed"
        if value in {"cancelled", "canceled"}:
            return "cancelled"
        if value in {"review", "waiting", "running", "queued", "leased"}:
            return "waiting" if value == "waiting" else "running"
        return None

    def refresh_run(self, run_id: str) -> dict[str, Any]:
        run = self.runs.get(run_id)
        if run["state"] in {"succeeded", "failed", "cancelled"}:
            return run
        agent_id = str(run.get("agent_id") or "")
        agent = self.agents.get(agent_id)
        submission = dict((run.get("metadata") or {}).get("submission") or {})
        observed: Any = None
        terminal: str | None = None
        if agent_id == "claude-code" and hasattr(agent, "result"):
            observed = agent.result()
            if observed is not None:
                terminal = "succeeded" if bool(observed.get("ok")) else "failed"
        elif agent_id in {"eop", "ezra"} and hasattr(agent, "job_status"):
            observed = agent.job_status(submission.get("job_id"))
            terminal = self._remote_terminal_state(observed)
        elif agent_id == "opencode" and hasattr(agent, "session_status"):
            observed = agent.session_status(submission.get("session_id"))
            terminal = self._remote_terminal_state(observed)
        elif agent_id == "codex" and hasattr(agent, "events"):
            events = agent.events(False)
            observed = {"events": events[-25:]}
            # Codex event schemas evolve; only mark terminal on explicit terminal
            # method names rather than inferring completion from silence.
            for event in reversed(events):
                method = str(event.get("method") or event.get("type") or "").lower()
                if "turn/completed" in method or method.endswith("turn.completed"):
                    terminal = "succeeded"
                    break
                if "turn/failed" in method or method.endswith("turn.failed"):
                    terminal = "failed"
                    break
        if observed is not None:
            self.runs.update_metadata(run_id, {"last_observed": observed, "last_refresh": time.time()})
        if terminal in {"succeeded", "failed", "cancelled"}:
            self.runs.set_state(run_id, terminal, "core", exit_code=0 if terminal == "succeeded" else 1)
            target = "review" if terminal == "succeeded" else ("backlog" if terminal == "cancelled" else "blocked")
            try:
                self.kanban.move(run["task_id"], target, "core")
            except Exception:
                pass
        elif terminal in {"running", "waiting"} and run["state"] != terminal:
            self.runs.set_state(run_id, terminal, "core")
        return self.runs.get(run_id)

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        run = self.runs.get(run_id)
        if run["state"] in {"succeeded", "failed", "cancelled"}:
            return run
        agent_id = str(run.get("agent_id") or "")
        agent = self.agents.get(agent_id)
        submission = dict((run.get("metadata") or {}).get("submission") or {})
        result: Any = None
        if agent_id in {"eop", "ezra"} and hasattr(agent, "cancel_job"):
            result = agent.cancel_job(submission.get("job_id"))
        elif agent_id == "opencode" and hasattr(agent, "abort") and submission.get("session_id"):
            result = {"aborted": bool(agent.abort(str(submission["session_id"])))}
        elif agent_id == "codex" and hasattr(agent, "interrupt") and submission.get("thread_id"):
            result = agent.interrupt(str(submission["thread_id"]), submission.get("turn_id"))
        else:
            result = agent.stop().to_dict()
        self.runs.update_metadata(run_id, {"cancel_result": result, "cancelled_at": time.time()})
        self.runs.set_state(run_id, "cancelled", "user", exit_code=130)
        try:
            self.kanban.move(run["task_id"], "backlog", "user")
        except Exception:
            pass
        return self.runs.get(run_id)

    def set_memory_profile(self, profile_name: str) -> dict:
        profile_name = profile_name.strip().lower()
        if profile_name not in MEMORY_PROFILES:
            raise ValueError(f"unknown memory profile {profile_name!r}")
        loaded = [x["name"] for x in self.memory.status()["resources"] if x["loaded"]]
        # Rebuild the policy then re-admit currently loaded resources. If a
        # tighter profile cannot hold one, it remains unloaded rather than overcommit.
        self.config.memory_profile = profile_name
        new_broker = self._build_memory_broker(profile_name)
        for name in loaded:
            if name in {x["name"] for x in new_broker.status()["resources"]}:
                try:
                    new_broker.load(name)
                except Exception:
                    pass
        self.speech.close()
        semantic = getattr(self.cleanup, "semantic", None)
        if semantic is not None and hasattr(semantic, "stop"):
            try: semantic.stop()
            except Exception: pass
        self.tts.close()
        self.memory = new_broker
        self._bind_agent_eviction_hooks()
        self.tts = self._build_tts_manager()
        self.speech = self._build_speech_manager()
        self.cleanup = self._build_cleanup_manager()
        if self.speech.settings.auto_start and self.speech.configured:
            threading.Thread(target=self._start_speech_safely, name="speech-autostart", daemon=True).start()
        self.bus.emit("memory.profile", "core", {"profile": profile_name})
        return self.memory.status()

    def maintenance_tick(self) -> dict[str, Any]:
        now_wall, now_mono = time.time(), time.monotonic()
        evicted = self.memory.sweep_idle(now_mono)
        evicted += self.memory.reconcile()
        for name in dict.fromkeys(evicted):
            self.bus.emit("memory.eviction", "memory", {"resource": name, "reason": "manual-tick"})
        self.tts.maintenance()
        self.speech.maintenance()
        expired = self.approvals.expire(now_wall)
        leases = self.runs.release_expired(now_wall)
        tasks = self._materialize_due_schedules(now_wall)
        dcfg = self.settings.get("dictation") or {}
        pruned_history = self.history.prune(max_items=int(dcfg.get("history_max_items",5000)), older_than_days=int(dcfg.get("history_days",30)))
        pressure = self.apply_system_pressure()
        return {"evicted": evicted, "expired_approvals": expired, "released_leases": leases, "scheduled_tasks": tasks, "pruned_history": pruned_history, "pressure": pressure}

    def close(self) -> None:
        self._stop.set()
        try: self._product_unsubscribe()
        except Exception: pass
        if self._maintenance and self._maintenance.is_alive():
            self._maintenance.join(timeout=2)
        self.speech.close()
        semantic = getattr(self.cleanup, "semantic", None)
        if semantic is not None and hasattr(semantic, "stop"):
            try: semantic.stop()
            except Exception: pass
        self.tts.close()
        self.audio_focus.close()
        self.agents.stop_all()
        self.telemetry.close()
        self.db.close()

    def set_presence_quality(self, quality: str) -> dict[str, Any]:
        q = str(quality).lower()
        estimates = {"eco": 90, "balanced": 180, "spectacle": 280}
        if q not in estimates:
            raise ValueError("quality must be eco, balanced, or spectacle")
        self.memory.set_estimated_mib("presence-orb-renderer", estimates[q])
        snap = self.presence.set_quality(q, source="user")
        evicted = self.memory.reconcile()
        for name in evicted:
            self.bus.emit("memory.eviction", "memory", {"resource": name, "reason": "presence-quality"})
        if not self.memory.status()["within_budget"]:
            self.bus.emit("memory.pressure", "memory", {"reason": "presence-quality", "quality": q})
        return {"presence": snap, "memory": self.memory.status(), "evicted": evicted}

    def set_dashboard_open(self, opened: bool) -> dict[str, Any]:
        if opened:
            self.memory.load("dashboard-webview")
        else:
            self.memory.unload("dashboard-webview")
        snap = self.presence.set_dashboard_open(bool(opened))
        return {"presence": snap, "memory": self.memory.status()}

    def barge_in(self) -> dict[str, Any]:
        """Interrupt Metatron speech and immediately give microphone focus to the user."""
        tts = self.tts.stop_speaking()
        focus = self.audio_focus.user_barge_in()
        self.bus.emit("tts.barge_in", "user", {})
        return {"tts": tts, "audio_focus": focus}

    def system_notify(
        self, text: str, *, priority: int = int(SpeechPriority.IMPORTANT),
        category: str = "system", source: str = "metatron",
    ) -> dict[str, Any]:
        priority = max(0, min(4, int(priority)))
        payload = {"text": str(text)[:2000], "priority": priority, "category": str(category)[:80]}
        ev = self.bus.emit("system.reply", source, payload)
        if priority >= int(SpeechPriority.IMPORTANT):
            kind = "error" if priority >= int(SpeechPriority.URGENT) else "success"
            self.bus.emit("presence.signal", source, {"kind": kind, "message": str(text)[:500]})
        return {"event_seq": ev.seq, **payload}

    def status(self) -> dict:
        telemetry = self.telemetry.sample_core(persist=False)
        return {
            "version": __version__,
            "memory_profile": self.config.memory_profile,
            "memory": self.memory.status(),
            "telemetry": telemetry,
            "hardware": self.hardware.status(),
            "settings": self.settings.all(),
            "presence": self.presence.snapshot(),
            "audio_focus": self.audio_focus.status(),
            "tts": self.tts.status(),
            "speech": self.speech.status(),
            "agents": self.agents.list(),
            "models": model_catalog(),
            "history_stats": self.history.stats(),
            "tasks": self.kanban.counts(),
            "pending_approvals": self.approvals.count_pending(),
        }

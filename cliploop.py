#!/usr/bin/env python3
"""A small Linux instant-replay service built around GPU Screen Recorder."""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from dataclasses import asdict, dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from sharing import (UploadedVideoError, fit_video, load_links, preview_video, save_links,
                     upload_video, verify_video_link, watch_link)
from trimming import cut_video, download_clip, validate_range

APP = "cliploop"
APP_NAME = "Serana"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / APP
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
SOCKET = RUNTIME_DIR / f"{APP}-{os.getuid()}.sock"
DEFAULTS = {
    "buffer_seconds": 600,
    "buffer_gb": 20,
    "bitrate_kbps": 8000,
    "resolution": "1920x1080",
    "fps": 60,
    "capture": "portal",
    "audio": "default_output|default_input",
    "port": 18764,
    "watch_base_url": "",
    "wake_enabled": True,
    "wake_seconds": 120,
    "wake_cooldown_seconds": 30,
    "wake_source": "",
}
OPTIONS = [60, 120, 240, 480, 900, 1800]
EXPIRY_SECONDS = 15 * 60
CAPTURE_TIMEOUT_SECONDS = 180
NO_DISPLAY_ERROR = "No display output is connected. Recording will resume automatically."
WAKE_PHRASES = ("Serana", "Ser ana", "Se ra na")


def load_config() -> dict:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path = CONFIG_DIR / "config.json"
    if not path.exists():
        path.write_text(json.dumps(DEFAULTS, indent=2) + "\n")
    config = DEFAULTS | json.loads(path.read_text())
    watch_link('https://pomf.lain.la/f/example.mp4', config['watch_base_url'])
    if not 10 <= int(config["buffer_gb"]) <= 29:
        raise ValueError("buffer_gb must be between 10 and 29")
    if not 60 <= int(config["buffer_seconds"]) <= 3600:
        raise ValueError("buffer_seconds must be between 60 and 3600")
    if not re.fullmatch(r"\d{1,5}x\d{1,5}", str(config["resolution"])):
        raise ValueError("resolution must look like 1920x1080, or 0x0 for the original size")
    if not 1000 <= int(config["bitrate_kbps"]) <= 50000:
        raise ValueError("bitrate_kbps must be between 1000 and 50000")
    if not 1 <= int(config["wake_seconds"]) <= int(config["buffer_seconds"]):
        raise ValueError("wake_seconds must be between 1 and buffer_seconds")
    if not 5 <= int(config["wake_cooldown_seconds"]) <= 600:
        raise ValueError("wake_cooldown_seconds must be between 5 and 600")
    # CBR video plus audio and container overhead must fit under the disk budget.
    expected = config["bitrate_kbps"] * 1000 / 8 * config["buffer_seconds"] * 1.25
    if expected > config["buffer_gb"] * 1_000_000_000 * 0.8:
        raise ValueError("bitrate and duration exceed the disposable storage budget")
    return config


def save_config(config: dict):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path = CONFIG_DIR / "config.json"
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(config, indent=2) + "\n")
    temp.replace(path)


def open_log(path: Path):
    """Append to a log, starting over once it passes 1 MB."""
    large = path.exists() and path.stat().st_size > 1_000_000
    return path.open("w" if large else "a", buffering=1)


def wake_environment() -> dict:
    """Give the Vosk wheel the C++ runtime when systemd's environment lacks it."""
    env = os.environ.copy()
    candidates = glob.glob("/nix/store/*-gcc-*-lib/lib/libstdc++.so.6")
    versioned = []
    for path in candidates:
        match = re.search(r"gcc-(\d+)\.(\d+)\.(\d+)", path)
        if match:
            versioned.append((tuple(int(part) for part in match.groups()), path))
    if versioned:
        library = max(versioned)[1]
        current = env.get("LD_LIBRARY_PATH", "")
        directory = str(Path(library).parent)
        env["LD_LIBRARY_PATH"] = directory + (f":{current}" if current else "")
    return env


@dataclass
class Capture:
    id: str
    created: float = field(default_factory=time.time)
    state: str = "capturing"
    source: Path | None = None
    output: Path | None = None
    error: str = ""
    seconds: int | None = None
    url: str = ""
    expires: str = ""
    host: str = ""
    auto_seconds: int = 0
    title: str = ""
    exclude_tail: float = 0
    upload_attempts: int = 0
    retry_after: float = 0
    verification_pending: bool = False
    preview: dict = field(default_factory=dict)
    preview_attempted: bool = False
    parent_id: str = ""
    source_url: str = ""
    trim_start: float = 0
    trim_end: float = 0

    def public(self) -> dict:
        return {
            "id": self.id,
            "created": self.created,
            "state": self.state,
            "output": str(self.output) if self.output else None,
            "error": self.error,
            "seconds": self.seconds,
            "url": self.url,
            "expires": self.expires,
            "auto": bool(self.auto_seconds),
            "title": self.title,
            "excluded_seconds": self.exclude_tail,
            "retry_after": self.retry_after,
        }


class ClipLoop:
    def __init__(self, config: dict):
        self.config = config
        self.lock = threading.RLock()
        self.captures: dict[str, Capture] = {}
        self.pending: queue.Queue[str] = queue.Queue()
        self.recorder: subprocess.Popen | None = None
        self.error = ""
        self.token = secrets.token_urlsafe(24)
        self.buffer_root = STATE_DIR / "buffer"
        self.buffer_run = self.buffer_root / uuid.uuid4().hex
        self.upload_dir = STATE_DIR / "uploads"
        self.links_path = STATE_DIR / "links.json"
        self.links = load_links(self.links_path)
        self.pending_path = STATE_DIR / "pending.json"
        if self.pending_path.exists():
            for row in json.loads(self.pending_path.read_text()):
                for key in ("source", "output"):
                    row[key] = Path(row[key]) if row.get(key) else None
                cap = Capture(**row)
                if any(link["id"] == cap.id for link in self.links):
                    continue
                if cap.output and cap.output.is_file():
                    cap.state = "upload_error"
                elif cap.source and cap.source.is_file():
                    cap.state = "ready"
                else:
                    continue
                self.captures[cap.id] = cap
        self.log = None
        self.stopping = threading.Event()
        self.wake_process: subprocess.Popen | None = None
        self.wake_log = None
        self.wake_started_at = 0.0
        self.wake_last_trigger = 0.0
        self.wake_last_saved = 0.0
        self.wake_last_url = ""
        self.wake_error = ""
        self.wake_retry_at = 0.0

    def _persist_captures(self):
        rows = []
        relocated = []
        for cap in self.captures.values():
            if cap.state in ("shared", "discarded", "expired", "error", "capturing"):
                continue
            row = asdict(cap)
            if cap.source and cap.source.is_file() and cap.source.parent != self.upload_dir:
                self.upload_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                durable = self.upload_dir / f"{cap.id}.source.mp4"
                if not durable.exists():
                    os.link(cap.source, durable)
                row['source'] = durable
                relocated.append((cap, cap.source, durable))
            for key in ("source", "output"):
                row[key] = str(row[key]) if row[key] else None
            rows.append(row)
        save_links(self.pending_path, rows)
        for cap, original, durable in relocated:
            cap.source = durable
            original.unlink(missing_ok=True)

    def rename(self, clip_id: str, title: str):
        title = self._clip_title(title)
        with self.lock:
            if not any(row['id'] == clip_id for row in self.links):
                raise ValueError("Clip was not found")
            rows = [row | {'title': title} if row['id'] == clip_id else row for row in self.links]
            save_links(self.links_path, rows)
            self.links = rows

    @staticmethod
    def _clip_title(title: str) -> str:
        if not isinstance(title, str) or len(title) > 96 or any(ord(c) < 32 for c in title):
            raise ValueError("Use a clip name of up to 96 characters without control characters")
        return title.strip()

    def start(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.buffer_root.mkdir(parents=True, exist_ok=True)
        self.upload_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        retained = {p for cap in self.captures.values() for p in (cap.source, cap.output) if p}
        # Abandoned temporary upload files expire; shared links are kept separately.
        for path in self.upload_dir.glob('*.mp4'):
            if path not in retained and time.time() - path.stat().st_mtime > 86400:
                path.unlink(missing_ok=True)
        # Each service start owns a fresh directory; old disposable footage can go.
        for entry in self.buffer_root.iterdir():
            if entry.is_dir() and entry != self.buffer_run:
                shutil.rmtree(entry)
        self.buffer_run.mkdir(mode=0o700)
        self.log = open_log(STATE_DIR / "recorder.log")
        self._start_recorder()
        self._start_wake()
        threading.Thread(target=self._maintain, daemon=True).start()

    def _display_available(self) -> bool:
        """KWin calls an output-less screen 'Placeholder-*'; trust that first."""
        try:
            result = subprocess.run(["busctl", "--user", "call", "org.kde.KWin", "/KWin",
                                     "org.kde.KWin", "activeOutputName"],
                                    capture_output=True, text=True, timeout=2)
            if result.returncode == 0:
                match = re.search(r'"([^"]*)"', result.stdout)
                if match:
                    return not match.group(1).startswith("Placeholder")
        except (OSError, subprocess.SubprocessError):
            pass
        root = Path("/sys/class/drm")
        if not root.is_dir():
            return True
        try:
            return any(path.read_text().strip() == "connected"
                       for path in root.glob("card*-*/status"))
        except OSError:
            return True

    def _start_recorder(self):
        with self.lock:
            if self.stopping.is_set() or (self.recorder and self.recorder.poll() is None):
                return
            if not self._display_available():
                self.error = NO_DISPLAY_ERROR
                return
            binary = shutil.which("gpu-screen-recorder")
            if binary is None:
                self.error = "gpu-screen-recorder is missing. Install it to resume Clipping."
                return
            args = [binary, "-w", str(self.config["capture"]), "-f", str(self.config["fps"]),
                    "-r", str(self.config["buffer_seconds"]), "-c", "mp4",
                    # Scaling happens on the GPU, so the encoder only sees the smaller picture.
                    "-s", str(self.config["resolution"]),
                    # RAM avoids constant disk writes. keyint is in seconds.
                    "-replay-storage", "ram", "-bm", "cbr", "-q",
                    str(self.config["bitrate_kbps"]), "-keyint", "2",
                    # AAC plays everywhere, so clips upload without being encoded again.
                    "-ac", "aac", "-v", "no",
                    "-o", str(self.buffer_run)]
            if self.config["capture"] == "portal":
                # Encode only when the screen changes, so an idle desktop costs little.
                args += ["-restore-portal-session", "yes", "-fm", "content"]
            if self.config["audio"]:
                args += ["-a", str(self.config["audio"])]
            try:
                recorder = subprocess.Popen(args, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE, stderr=self.log,
                                            text=True, bufsize=1)
            except OSError as exc:
                self.error = str(exc)
                return
            self.recorder = recorder
            self.error = ""
            threading.Thread(target=self._read_output, args=(recorder,), daemon=True).start()

    def wake_status(self) -> dict:
        running = bool(self.wake_process and self.wake_process.poll() is None)
        return {
            "enabled": bool(self.config.get("wake_enabled")),
            "running": running,
            "seconds": int(self.config.get("wake_seconds", 120)),
            "cooldown": int(self.config.get("wake_cooldown_seconds", 30)),
            "source": str(self.config.get("wake_source", "")),
            "phrases": list(WAKE_PHRASES),
            "last_trigger": self.wake_last_trigger,
            "last_saved": self.wake_last_saved,
            "last_url": self.wake_last_url,
            "error": self.wake_error,
        }

    def _wake_paths(self) -> tuple[Path, Path]:
        root = Path(__file__).resolve().parent
        return (root / ".voice-venv" / "bin" / "python",
                root / "voice-models" / "vosk-model-small-en-us-0.15")

    def _wake_log_tail(self, limit: int = 260) -> str:
        try:
            data = (STATE_DIR / "wake.log").read_bytes()[-limit:]
            lines = [line for line in data.decode(errors="replace").splitlines() if line.strip()]
            return lines[-1][:limit] if lines else ""
        except OSError:
            return ""

    def _start_wake(self, force: bool = False):
        with self.lock:
            if self.stopping.is_set() or not self.config.get("wake_enabled"):
                return
            if self.wake_process and self.wake_process.poll() is None:
                return
            if not force and time.time() < self.wake_retry_at:
                return
            python, model = self._wake_paths()
            if not python.is_file():
                self.wake_error = "Voice wake is not installed. Run install.sh to add it."
                self.wake_retry_at = time.time() + 120
                return
            if not model.is_dir():
                self.wake_error = "The offline voice model is missing. Run install.sh to add it."
                self.wake_retry_at = time.time() + 120
                return
            if self.wake_log:
                self.wake_log.close()
            self.wake_log = open_log(STATE_DIR / "wake.log")
            args = [str(python), str(Path(__file__).with_name("wake.py")),
                    "--model", str(model), "--socket", str(SOCKET),
                    "--cooldown", str(self.config.get("wake_cooldown_seconds", 30))]
            source = str(self.config.get("wake_source", "")).strip()
            if source:
                args += ["--target", source]
            try:
                self.wake_process = subprocess.Popen(args, stdin=subprocess.DEVNULL,
                                                     stdout=self.wake_log, stderr=self.wake_log,
                                                     env=wake_environment())
            except OSError as exc:
                self.wake_process = None
                self.wake_error = f"Voice wake could not start: {exc}"
                self.wake_retry_at = time.time() + 60
                return
            self.wake_started_at = time.time()
            self.wake_error = ""
            self.wake_retry_at = 0

    def _stop_wake(self):
        with self.lock:
            process, log = self.wake_process, self.wake_log
            self.wake_process, self.wake_log = None, None
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            if log:
                log.close()

    def _sync_wake(self):
        with self.lock:
            if not self.config.get("wake_enabled"):
                self._stop_wake()
                return
            if self.wake_process and self.wake_process.poll() is None:
                return
            if self.wake_process is not None:
                code = self.wake_process.returncode
                detail = self._wake_log_tail()
                self.wake_process = None
                self.wake_error = f"Voice wake stopped (exit {code}).{(' ' + detail) if detail else ''}"
                self.wake_retry_at = time.time() + 15
                if self.wake_log:
                    self.wake_log.close()
                    self.wake_log = None
            self._start_wake()

    def set_wake_enabled(self, enabled: bool):
        with self.lock:
            self.config["wake_enabled"] = bool(enabled)
            save_config(self.config)
            if enabled:
                self._start_wake(force=True)
            else:
                self._stop_wake()

    def _read_output(self, recorder: subprocess.Popen):
        assert recorder.stdout
        for line in recorder.stdout:
            name = line.strip()
            if not name:
                continue
            try:
                capture_id = self.pending.get_nowait()
            except queue.Empty:
                # A replay completed after its request was abandoned; never leak it.
                orphan = Path(name)
                if orphan.is_file() and orphan.resolve().is_relative_to(self.buffer_run.resolve()):
                    orphan.unlink(missing_ok=True)
                continue
            path = Path(name)
            auto = 0
            with self.lock:
                cap = self.captures.get(capture_id)
                if not cap:
                    continue
                if path.is_file() and path.resolve().is_relative_to(self.buffer_run.resolve()):
                    cap.source = path
                    cap.state = "ready"
                    self._persist_captures()
                    auto = cap.auto_seconds
                else:
                    cap.state = "error"
                    cap.error = f"Recorder returned an unexpected file: {name}"
            if auto:
                try:
                    self.save(capture_id, auto)
                except (ValueError, RuntimeError) as exc:
                    with self.lock:
                        cap.state = "upload_error"
                        cap.error = str(exc)
        if not self.stopping.is_set():
            with self.lock:
                if self.recorder is not recorder:
                    return
                self.error = "Recorder stopped; retrying. Check ~/.local/state/cliploop/recorder.log."
                while not self.pending.empty():
                    try:
                        cap = self.captures[self.pending.get_nowait()]
                        cap.state = "error"
                        cap.error = self.error
                    except queue.Empty:
                        break

    def _buffer_bytes(self) -> int:
        total = 0
        for directory in (self.buffer_run, self.upload_dir):
            for root, _, names in os.walk(directory):
                for name in names:
                    try:
                        total += (Path(root) / name).stat().st_size
                    except FileNotFoundError:
                        pass
        return total

    def _expire_stalled_captures(self, now: float) -> None:
        """Release a request the recorder never answered so wake can retry."""
        for cap in list(self.captures.values()):
            if cap.state != "capturing" or now - cap.created <= CAPTURE_TIMEOUT_SECONDS:
                continue
            cap.state = "error"
            cap.error = ("The recorder did not return a clip within "
                         f"{CAPTURE_TIMEOUT_SECONDS} seconds. It may be waiting for a display output.")
            # The request is abandoned; drop its queue entry without losing newer work.
            while not self.pending.empty():
                try:
                    pending_id = self.pending.get_nowait()
                except queue.Empty:
                    break
                if pending_id != cap.id:
                    self.pending.put(pending_id)
            break

    def _maintain(self):
        limit = int(self.config["buffer_gb"] * 1_000_000_000)
        while not self.stopping.wait(5):
            self._sync_wake()
            with self.lock:
                if not self._display_available():
                    self.error = NO_DISPLAY_ERROR
                    if self.recorder and self.recorder.poll() is None:
                        self.recorder.send_signal(signal.SIGINT)
                elif self.error == NO_DISPLAY_ERROR:
                    # A fresh portal session is the reliable way back after headless.
                    self.error = ""
                    if self.recorder and self.recorder.poll() is None:
                        self.recorder.send_signal(signal.SIGINT)
                self._expire_stalled_captures(time.time())
                for cap in self.captures.values():
                    if cap.state == "upload_error" and cap.retry_after and time.time() >= cap.retry_after:
                        self.save(cap.id, max(1, int(cap.seconds or 1)))
                    if cap.state == "ready" and time.time() - cap.created > EXPIRY_SECONDS:
                        if cap.source:
                            cap.source.unlink(missing_ok=True)
                        cap.source = None
                        if cap.output:
                            cap.output.unlink(missing_ok=True)
                            cap.output = None
                        cap.state = "expired"
                for capture_id, cap in list(self.captures.items()):
                    if cap.state not in ("capturing", "ready", "saving", "compressing", "uploading", "upload_error") and time.time() - cap.created > 86400:
                        del self.captures[capture_id]
                size = self._buffer_bytes()
                # If many replays were requested, expire the oldest unchosen ones first.
                for cap in sorted(self.captures.values(), key=lambda item: item.created):
                    if size < limit:
                        break
                    if cap.state == "ready" and cap.source:
                        try:
                            size -= cap.source.stat().st_size
                        except FileNotFoundError:
                            pass
                        cap.source.unlink(missing_ok=True)
                        cap.source = None
                        cap.state = "expired"
                # Never delete a file while the recorder may be writing it.
                if self.recorder and self.recorder.poll() is None and size >= limit:
                    self.error = "Disposable buffer reached its storage limit; recording stopped."
                    self.recorder.send_signal(signal.SIGINT)
                elif size < limit and (not self.recorder or self.recorder.poll() is not None):
                    self._start_recorder()

    def capture(self, auto_seconds: int = 0, exclude_tail: float = 0) -> Capture:
        if (type(exclude_tail) not in (float, int) or not math.isfinite(exclude_tail) or
                not 0 <= exclude_tail < self.config['buffer_seconds']):
            raise ValueError("Return to the game and capture again; the recorder has been open longer than the replay buffer")
        with self.lock:
            if not self.recorder or self.recorder.poll() is not None or self.error:
                raise RuntimeError(self.error or "Recorder is not running")
            if not self.pending.empty():
                raise RuntimeError("A clip is already being captured. Try again in a moment.")
            cap = Capture(uuid.uuid4().hex, auto_seconds=auto_seconds, exclude_tail=exclude_tail)
            self.captures[cap.id] = cap
            self.pending.put(cap.id)
            self.recorder.send_signal(signal.SIGUSR1)
            return cap

    def trim(self, clip_id: str, start, end):
        validate_range(start, end)
        with self.lock:
            original = next((row for row in self.links if row['id'] == clip_id), None)
            if not original:
                raise ValueError('Choose an existing clip from your library.')
            if any(c.parent_id and c.state in ('saving', 'compressing', 'uploading') for c in self.captures.values()):
                raise ValueError('Wait for the current cut to finish first.')
            cap = Capture(uuid.uuid4().hex, state='saving', parent_id=clip_id,
                          source_url=original['url'], trim_start=start, trim_end=end,
                          seconds=end-start)
            self.captures[cap.id] = cap
            self._persist_captures()
            threading.Thread(target=self._finish_save, args=(cap,), daemon=True).start()
            return cap

    def save(self, capture_id: str, seconds: int, title: str | None = None):
        if title is not None:
            title = self._clip_title(title)
        with self.lock:
            cap = self.captures.get(capture_id)
            if not cap or cap.state not in ("ready", "upload_error") or not (cap.source or cap.output or cap.source_url):
                raise ValueError("Clip is not ready or has expired")
            if not cap.parent_id and not 1 <= seconds <= self.config["buffer_seconds"]:
                raise ValueError(f"Choose 1–{self.config['buffer_seconds']} seconds")
            if title is not None:
                cap.title = title
            cap.state = "saving"
            cap.error = ""
            cap.retry_after = 0
            if not cap.output and not cap.parent_id:
                cap.seconds = seconds
            self._persist_captures()
            threading.Thread(target=self._finish_save, args=(cap,), daemon=True).start()

    def _finish_save(self, cap: Capture):
        name = datetime.now().strftime("Clipping_%Y-%m-%d_%H-%M-%S") + f"_{cap.id[:6]}.mp4"
        target = cap.output or self.upload_dir / name
        partial = self.upload_dir / (name + ".part.mp4")
        try:
            self.upload_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            if cap.parent_id and not cap.output:
                if not cap.source:
                    downloaded = self.upload_dir / f'{cap.id}.source.mp4'
                    download_clip(cap.source_url, downloaded)
                    cap.source = downloaded
                cap.seconds = cut_video(cap.source, partial, cap.trim_start, cap.trim_end)
                partial.replace(target)
                cap.output = target
            if not cap.output:
                assert cap.source
                probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                        "-of", "default=noprint_wrappers=1:nokey=1", str(cap.source)],
                                       check=True, capture_output=True, text=True, timeout=30)
                duration = float(probe.stdout.strip())
                end = duration - cap.exclude_tail
                seconds = min(cap.seconds or 0, end)
                if seconds <= 0:
                    raise RuntimeError("No footage remains before the recorder was opened. Return to the game and capture again.")
                if cap.exclude_tail > 0:
                    cap.seconds = cut_video(cap.source, partial, max(0, end - seconds), end)
                    partial.replace(target)
                elif seconds >= duration - 0.5:
                    shutil.copyfile(cap.source, target)
                else:
                    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                                    "-ss", f"{max(0, duration - seconds):.3f}", "-i", str(cap.source), "-t",
                                    f"{seconds:.3f}", "-map", "0", "-c", "copy", "-movflags", "+faststart",
                                    "-avoid_negative_ts", "make_zero", str(partial)],
                                   check=True, timeout=600)
                    if not partial.is_file() or partial.stat().st_size == 0:
                        raise RuntimeError("FFmpeg produced an empty clip")
                    partial.replace(target)
                with self.lock:
                    cap.seconds = seconds
                    cap.output = target
            with self.lock:
                cap.state = "compressing"
            fitted = fit_video(target, cap.seconds or 1)
            if fitted != target:
                with self.lock:
                    cap.output = fitted
                target.unlink(missing_ok=True)
                target = fitted
            with self.lock:
                cap.state = "uploading"
                cap.upload_attempts += 1
                self._persist_captures()
            if not cap.url:
                uploaded = upload_video(target)
                with self.lock:
                    cap.url = uploaded['url']
                    cap.expires = uploaded['expires']
                    cap.host = uploaded['host']
                    self._persist_captures()
            if cap.verification_pending:
                verify_video_link(cap.url)
                cap.verification_pending = False
            if not cap.preview_attempted:
                cap.preview_attempted = True
                try:
                    cap.preview = preview_video(target, cap.seconds or 1)
                except Exception:
                    # A missing poster must never lose an already uploaded video.
                    cap.preview = {}
            with self.lock:
                rows = [row for row in self.links if row['id'] != cap.id]
                rows.insert(0, {'id': cap.id, 'created': cap.created, 'shared': time.time(),
                                'seconds': cap.seconds, 'url': cap.url, 'name': name,
                                'expires': cap.expires, 'host': cap.host,
                                'discord_ready': cap.host in ('Pomf', 'Catbox'),
                                'media_verified': cap.host in ('Pomf', 'Catbox'),
                                'auto': bool(cap.auto_seconds), 'excluded_seconds': cap.exclude_tail, **cap.preview,
                                **({'parent_id': cap.parent_id, 'trim_start': cap.trim_start,
                                    'trim_end': cap.trim_end, 'title': 'Cut · ' + datetime.fromtimestamp(cap.created).strftime('%H:%M')}
                                   if cap.parent_id else {}),
                                **({'title': cap.title} if cap.title else {})})
                save_links(self.links_path, rows)
                self.links = rows
                if cap.source:
                    cap.source.unlink(missing_ok=True)
                target.unlink(missing_ok=True)
                cap.source = None
                cap.output = None
                cap.state = "shared"
                cap.retry_after = 0
                try:
                    self._persist_captures()
                except OSError:
                    pass  # Durable link history excludes this clip during recovery.
                if cap.auto_seconds:
                    self.wake_last_saved = time.time()
                    self.wake_last_url = cap.url
        except Exception as exc:
            partial.unlink(missing_ok=True)
            with self.lock:
                cap.state = "upload_error"
                if isinstance(exc, UploadedVideoError):
                    cap.url = exc.uploaded['url']
                    cap.host = exc.uploaded['host']
                    cap.verification_pending = True
                cap.error = str(exc)
                cap.retry_after = time.time() + 60 * 2 ** (cap.upload_attempts - 1) if 0 < cap.upload_attempts < 3 else 0
                try:
                    self._persist_captures()
                except OSError as persistence_error:
                    cap.error += f"; could not save recovery state: {persistence_error}"

    def discard(self, capture_id: str):
        with self.lock:
            cap = self.captures.get(capture_id)
            if not cap or cap.state not in ("ready", "upload_error", "error"):
                raise ValueError("Clip is not ready")
            if cap.source:
                cap.source.unlink(missing_ok=True)
            cap.source = None
            if cap.output:
                cap.output.unlink(missing_ok=True)
                cap.output = None
            cap.state = "discarded"
            self._persist_captures()

    def status(self) -> dict:
        with self.lock:
            running = bool(self.recorder and self.recorder.poll() is None and not self.error)
            return {"app_name": APP_NAME, "running": running, "error": self.error,
                    "fps": self.config["fps"],
                    "audio": self.config["audio"],
                    "buffer_seconds": self.config["buffer_seconds"],
                    "buffer_gb": self.config["buffer_gb"],
                    "buffer_bytes": self._buffer_bytes(),
                    "links": [row | {'watch_url': watch_link(row['url'], self.config.get('watch_base_url', ''), row)}
                              for row in self.links],
                    "options": [n for n in OPTIONS if n <= self.config["buffer_seconds"]],
                    "wake": self.wake_status(),
                    "captures": [c.public() for c in sorted(self.captures.values(),
                                                              key=lambda c: c.created, reverse=True)[:20]]}

    def stop(self):
        self.stopping.set()
        self._stop_wake()
        if self.recorder and self.recorder.poll() is None:
            self.recorder.send_signal(signal.SIGINT)
            try:
                self.recorder.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.recorder.kill()
        if self.log:
            self.log.close()
        shutil.rmtree(self.buffer_run, ignore_errors=True)


def make_handler(app: ClipLoop):
    html = (Path(__file__).with_name("index.html")).read_text()
    assets = {"/trimming.js": "text/javascript; charset=utf-8", '/clipping.css': 'text/css; charset=utf-8',
              '/clipping.js': 'text/javascript; charset=utf-8',
              '/clipping.svg': 'image/svg+xml'}

    class Handler(BaseHTTPRequestHandler):
        def _json(self, status: int, value: dict):
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self):
            return self.headers.get("X-ClipLoop-Token") == app.token

        def do_GET(self):
            url = urlparse(self.path)
            if url.path in assets:
                body = Path(__file__).with_name(url.path[1:]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", assets[url.path])
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)
            elif url.path == "/" and parse_qs(url.query).get("token") == [app.token]:
                body = html.replace("__TOKEN__", app.token).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif url.path == "/download" and parse_qs(url.query).get("token") == [app.token]:
                clip_id = parse_qs(url.query).get("id", [""])[0]
                with app.lock:
                    cap = app.captures.get(clip_id)
                    path = cap.output if cap else None
                    if not path or not path.is_file():
                        self._json(404, {"error": "No prepared clip is available"})
                        return
                    stream = path.open("rb")
                with stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
                    self.send_header("Content-Disposition", f'attachment; filename="clip-{cap.id}.mp4"')
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.end_headers()
                    try:
                        shutil.copyfileobj(stream, self.wfile, 1024 * 1024)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
            elif url.path == "/api/status" and self._authorized():
                self._json(200, app.status())
            elif url.path == "/api/wake" and self._authorized():
                self._json(200, app.wake_status())
            else:
                self._json(404, {"error": "Not found"})

        def do_POST(self):
            if not self._authorized():
                self._json(403, {"error": "Forbidden"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size > 4096 or size < 0:
                    raise ValueError("Request is too large")
                data = json.loads(self.rfile.read(size) or b"{}")
                if self.path == "/api/capture":
                    self._json(202, {"id": app.capture(exclude_tail=data.get("exclude_tail", 0)).id})
                elif self.path in ("/api/save", "/api/share"):
                    if "title" in data:
                        app.save(str(data["id"]), int(data["seconds"]), title=data["title"])
                    else:
                        app.save(str(data["id"]), int(data["seconds"]))
                    self._json(202, {"ok": True})
                elif self.path == "/api/rename":
                    app.rename(str(data["id"]), data["title"])
                    self._json(200, {"ok": True})
                elif self.path == "/api/trim":
                    cap = app.trim(str(data['id']), data['start'], data['end'])
                    self._json(202, {"id": cap.id})
                elif self.path == "/api/discard":
                    app.discard(str(data["id"]))
                    self._json(200, {"ok": True})
                elif self.path == "/api/wake":
                    app.set_wake_enabled(bool(data.get("enabled")))
                    self._json(200, app.wake_status())
                else:
                    self._json(404, {"error": "Not found"})
            except (ValueError, KeyError, RuntimeError, OSError) as exc:
                self._json(400, {"error": str(exc)})

        def log_message(self, *_):
            pass

    return Handler


def handle_command(app: ClipLoop, command: str) -> dict:
    if command == "wake":
        seconds = int(app.config.get("wake_seconds", 120))
        cap = app.capture(auto_seconds=seconds)
        app.wake_last_trigger = time.time()
        return {"id": cap.id, "seconds": seconds, "state": cap.state}
    if command == "save":
        cap = app.capture()
        return {"url": f"http://127.0.0.1:{app.config['port']}/?token={app.token}#clip={cap.id}"}
    if command == "open":
        return {"url": f"http://127.0.0.1:{app.config['port']}/?token={app.token}"}
    if command == "status":
        return app.status()
    raise ValueError("Unknown command")


def socket_server(app: ClipLoop):
    SOCKET.unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(SOCKET))
    SOCKET.chmod(0o600)
    server.listen(4)
    server.settimeout(1)
    try:
        while not app.stopping.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            with conn:
                try:
                    conn.settimeout(5)
                    chunks, total = [], 0
                    while chunk := conn.recv(4096):
                        total += len(chunk)
                        if total > 16 * 1024:
                            raise ValueError("Command is too large")
                        chunks.append(chunk)
                    command = b"".join(chunks).decode().strip()
                    result = handle_command(app, command)
                except Exception as exc:
                    result = {"error": str(exc)}
                conn.sendall(json.dumps(result).encode())
    finally:
        server.close()
        SOCKET.unlink(missing_ok=True)


def client(command: str):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(str(SOCKET))
            conn.sendall(command.encode())
            conn.shutdown(socket.SHUT_WR)
            chunks, total = [], 0
            while chunk := conn.recv(65536):
                total += len(chunk)
                if total > 16 * 1024 * 1024:
                    raise RuntimeError("Clipping response is too large")
                chunks.append(chunk)
            data = b''.join(chunks)
    except OSError as exc:
        raise SystemExit(f"Clipping is not running: {exc}")
    result = json.loads(data)
    if result.get("error") and command != "status":
        raise SystemExit(result["error"])
    if "url" in result:
        webbrowser.open(result["url"])
        print(result["url"])
    else:
        print(json.dumps(result, indent=2))


def main():
    parser = argparse.ArgumentParser(description="Linux rolling replay recorder")
    parser.add_argument("command", choices=["start", "save", "open", "status"])
    args = parser.parse_args()
    if args.command != "start":
        client(args.command)
        return
    config = load_config()
    app = ClipLoop(config)
    app.start()
    def terminate(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)
    thread = threading.Thread(target=socket_server, args=(app,), daemon=True)
    thread.start()
    try:
        http = ThreadingHTTPServer(("127.0.0.1", int(config["port"])), make_handler(app))
    except OSError as exc:
        app.stop()
        raise SystemExit(f"Could not start Clipping UI: {exc}")
    print(f"Clipping listening on 127.0.0.1:{config['port']}", flush=True)
    try:
        http.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        http.server_close()
        app.stop()


if __name__ == "__main__":
    main()

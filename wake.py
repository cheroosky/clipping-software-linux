#!/usr/bin/env python3
"""Listen locally for Serana's wake phrase and ask the recorder for a clip.

Audio is processed on this machine with Vosk and is never written to disk or
sent anywhere. A match only sends the word "wake" over the local Clipping
socket; the recorder owns the replay buffer and the upload.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

APP = "cliploop"
RATE = 16000
CHUNK = 4000  # 125 ms of 16-bit mono audio
DEFAULT_SOCKET = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / f"{APP}-{os.getuid()}.sock"
DEFAULT_MODEL = Path(__file__).resolve().parent / "voice-models" / "vosk-model-small-en-us-0.15"

# The small English model has "serena" but not "serana", so the three requested
# pronunciations are represented with words it knows. Multi-word entries teach
# the grammar how the name is split when it is spoken slowly.
PHRASES = (
    ("serena",),
    ("ser", "ana"),
    ("se", "ra", "na"),
    ("serana",),
)
GRAMMAR_PHRASES = (
    "serena",
    "hey serena",
    "okay serena",
    "ser ana",
    "se ra na",
)
TOKEN = re.compile(r"[a-z']+")


def words(text: str) -> list[str]:
    """Lower-case, punctuation-free tokens with Vosk's unknown marker removed."""
    return [word for word in TOKEN.findall(text.lower()) if word != "unk"]


def matches(text: str, phrases=PHRASES) -> bool:
    """Return True when the transcript contains a full wake phrase."""
    tokens = words(text)
    if not tokens:
        return False
    for phrase in phrases:
        size = len(phrase)
        for start in range(len(tokens) - size + 1):
            if tuple(tokens[start:start + size]) == phrase:
                return True
    return False


def match_result(result: dict, phrases=PHRASES, min_conf: float = 0.7) -> bool:
    """Accept only a finished phrase whose words are reasonably confident.

    Partial results are deliberately not used: a constrained grammar can force
    "serena" out of unrelated speech before the utterance ends. The final
    result includes word confidences, which rejects those hallucinations.
    """
    tokens = [(word.get("word", ""), float(word.get("conf", 0)))
              for word in result.get("result", [])]
    tokens = [(word, conf) for word, conf in tokens if word != "[unk]"]
    if not tokens:
        return False
    for phrase in phrases:
        size = len(phrase)
        for start in range(len(tokens) - size + 1):
            if tuple(word for word, _ in tokens[start:start + size]) == phrase:
                confidence = sum(conf for _, conf in tokens[start:start + size]) / size
                if confidence >= min_conf:
                    return True
    return False


def socket_command(path: Path, command: str, timeout: float = 5.0) -> dict:
    """Send one command to the recorder's Unix socket and read its reply."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        conn.connect(str(path))
        conn.sendall(command.encode())
        conn.shutdown(socket.SHUT_WR)
        chunks, total = [], 0
        while chunk := conn.recv(65536):
            total += len(chunk)
            if total > 1024 * 1024:
                raise RuntimeError("Recorder response is too large")
            chunks.append(chunk)
    return json.loads(b"".join(chunks) or b"{}")


def build_grammar(model) -> str:
    """Keep only phrases whose words exist in the model vocabulary."""
    known = []
    for phrase in GRAMMAR_PHRASES:
        if all(model.vosk_model_find_word(word) >= 0 for word in phrase.split()):
            known.append(phrase)
    if not known:
        raise RuntimeError("The voice model has none of Serana's wake words")
    return json.dumps(known + ["[unk]"])


def load_model(path: Path):
    from vosk import Model, SetLogLevel

    SetLogLevel(-1)
    if not path.is_dir():
        raise RuntimeError(f"Voice model is missing: {path}")
    return Model(str(path))


def recognize_file(path: Path, model_path: Path, quiet: bool = False) -> bool:
    """Recognize a header-less 16 kHz mono s16 file. Used by tests."""
    from vosk import KaldiRecognizer

    model = load_model(model_path)
    recognizer = KaldiRecognizer(model, RATE, build_grammar(model))
    recognizer.SetWords(True)
    found = False
    last = ""
    with path.open("rb") as audio:
        while chunk := audio.read(CHUNK):
            if recognizer.AcceptWaveform(chunk):
                result = json.loads(recognizer.Result())
                text = result.get("text", "")
                found = match_result(result) or found
                if text and text != last and not quiet:
                    print(text, flush=True)
                    last = text
            else:
                text = json.loads(recognizer.PartialResult()).get("partial", "")
                if text != last and not quiet:
                    print(text, flush=True)
                    last = text
    result = json.loads(recognizer.FinalResult())
    text = result.get("text", "")
    if text and not quiet:
        print(text, flush=True)
    return match_result(result) or found


def capture_command(target: str | None = None) -> list[str]:
    """Prefer PipeWire, then ALSA, so the listener follows the desktop mic."""
    pipewire = shutil.which("pw-record")
    if pipewire:
        command = [pipewire, "--rate", str(RATE), "--channels", "1", "--format", "s16",
                   "--container", "raw", "--latency", "100ms"]
        if target:
            command += ["--target", target]
        return command + ["-"]
    arecord = shutil.which("arecord")
    if arecord:
        return [arecord, "-q", "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw"]
    raise RuntimeError("Neither pw-record nor arecord is installed")


class Gate:
    """Suppress repeat matches from one spoken phrase and quick retries."""

    def __init__(self, cooldown: float):
        self.cooldown = max(0.0, cooldown)
        self.last = -float("inf")

    def allow(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if now - self.last < self.cooldown:
            return False
        self.last = now
        return True

    def reset(self):
        self.last = -float("inf")


def send_wake(path: Path, log) -> bool:
    for attempt in range(3):
        try:
            reply = socket_command(path, "wake")
            if reply.get("error"):
                print(f"wake rejected: {reply['error']}", file=log, flush=True)
                return False
            print(f"wake accepted: {reply}", file=log, flush=True)
            return True
        except (OSError, ValueError, RuntimeError) as exc:
            if attempt == 2:
                print(f"wake send failed: {exc}", file=log, flush=True)
            else:
                time.sleep(0.5)
    return False


def listen(model_path: Path, socket_path: Path, cooldown: float, target: str | None = None) -> int:
    from vosk import KaldiRecognizer

    model = load_model(model_path)
    grammar = build_grammar(model)
    gate = Gate(cooldown)
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    print(f"listening with {model_path.name}; phrase: Serana / Ser ana / Se ra na",
          flush=True)
    while not stopping:
        try:
            process = subprocess.Popen(capture_command(target), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=sys.stderr)
        except OSError as exc:
            print(f"microphone unavailable: {exc}", file=sys.stderr, flush=True)
            return 3
        wake_recognizer = KaldiRecognizer(model, RATE, grammar)
        wake_recognizer.SetWords(True)
        history: list[tuple[str, float, float]] = []
        try:
            while not stopping:
                chunk = process.stdout.read(CHUNK)
                if not chunk:
                    break
                if wake_recognizer.AcceptWaveform(chunk):
                    result = json.loads(wake_recognizer.Result())
                    now = time.monotonic()
                    for word in result.get("result", []):
                        if word.get("word") != "[unk]":
                            history.append((word["word"], float(word.get("conf", 0)), now))
                    history = [entry for entry in history if now - entry[2] <= 4.0][-8:]
                    hit = match_result({"result": [{"word": word, "conf": conf}
                                                   for word, conf, _ in history]})
                else:
                    hit = False
                if hit and gate.allow():
                    # Keep the log free of ambient transcripts; only report triggers.
                    print("MATCH", flush=True)
                    send_wake(socket_path, sys.stderr)
                    wake_recognizer.Reset()
                    history.clear()
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
        if not stopping:
            print("microphone capture stopped; retrying in 2 seconds", file=sys.stderr, flush=True)
            time.sleep(2)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Serana's local wake-phrase listener")
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--socket", type=Path, default=DEFAULT_SOCKET)
    parser.add_argument("--cooldown", type=float, default=30)
    parser.add_argument("--target", help="PipeWire source name; default follows the desktop")
    parser.add_argument("--test", type=Path, help="recognize a raw 16 kHz s16 file and exit")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()
    os.nice(10)  # never compete with a game for the processor
    try:
        if args.test:
            found = recognize_file(args.test, args.model, args.quiet)
            if not args.quiet:
                print("MATCH" if found else "no match")
            return 0 if found else 1
        return listen(args.model, args.socket, args.cooldown, args.target)
    except Exception as exc:
        print(f"voice wake failed: {exc}", file=sys.stderr, flush=True)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())

"""Keep transcripts that could not be delivered, and (opt-in) recordings."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
import time
import wave
import uuid
from pathlib import Path

import numpy as np

STATE_DIR = os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
    "voicekey",
)
LAST_RECOVERY = os.path.join(STATE_DIR, "last-recovery.txt")


_saving = threading.Lock()
log = logging.getLogger("voicekey.recovery")


def save(text: str) -> str:
    """Retain an undelivered transcript, mode 0600, and return its path.

    Written whole to a private temporary file and renamed into place, under
    a lock: the delivery and transcription workers can both fail at once,
    and the file must always hold one complete transcript."""
    with _saving:
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        os.chmod(STATE_DIR, 0o700)
        fd, temporary = tempfile.mkstemp(prefix=".last-recovery-", dir=STATE_DIR)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                os.fchmod(fd, 0o600)
                handle.write(text)
                handle.write("\n")
            os.replace(temporary, LAST_RECOVERY)
            # A second failure must not erase the first one. The last-file
            # remains a convenience; the unique record is the recovery source.
            archive = os.path.join(STATE_DIR, "recovered")
            os.makedirs(archive, mode=0o700, exist_ok=True)
            with open(os.path.join(archive, uuid.uuid4().hex + ".txt"), "x", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(text + "\n")
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
    return LAST_RECOVERY


class Journal:
    """Per-dictation records, written on pipeline workers before side effects.

    Unresolved audio is retained until recovery. Successful audio is removed
    after its transcripts and outcome are saved. Successful text expires after
    history_days. Unresolved entries are never automatically removed; reaching
    the quota refuses new work. This protects process-crash recovery, not an
    in-memory recording or an unflushed filesystem after power loss.
    """
    SUCCESS = {"confirmed", "submitted", "dropped"}

    def __init__(self, directory: str | None = None, *, megabytes=256, history_days=7):
        self.directory = Path(directory or os.path.join(STATE_DIR, "sessions"))
        self.limit = megabytes * 1024 * 1024
        self.history_days = history_days
        self._lock = threading.Lock()
        self.available = 0

    def prepare(self, required: int = 0) -> None:
        with self._lock:
            self._prepare(required)

    def _prepare(self, required: int = 0) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        cutoff = time.time() - self.history_days * 86400
        for path in self.directory.glob("*.done"):
            if path.stat().st_mtime < cutoff:
                for suffix in (".jsonl", ".txt", ".wav", ".done"):
                    path.with_suffix(suffix).unlink(missing_ok=True)
        size = sum(p.stat().st_size for p in self.directory.iterdir() if p.is_file())
        if size + required > self.limit:
            for done in sorted(self.directory.glob("*.done"), key=lambda p: p.stat().st_mtime):
                for suffix in (".jsonl", ".txt", ".wav", ".done"):
                    path = done.with_suffix(suffix)
                    if path.exists():
                        size -= path.stat().st_size
                        path.unlink()
                if size + required <= self.limit:
                    break
        if size + required > self.limit:
            raise OSError(f"recovery quota reached; recover or remove files in {self.directory}")
        self.available = self.limit - size

    def path(self, identity: str, suffix: str) -> Path:
        if not identity or any(c not in "0123456789abcdef" for c in identity):
            raise ValueError("invalid utterance id")
        return self.directory / (identity + suffix)

    def capture(self, identity: str, samples: np.ndarray, live: str) -> str:
        with self._lock:
            path = self.path(identity, ".wav")
            if path.exists():
                return str(path)
            self._prepare(samples.nbytes // 2 + 4096)
            fd, temporary = tempfile.mkstemp(prefix=".audio-", dir=self.directory)
            try:
                with os.fdopen(fd, "wb") as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    with wave.open(handle, "wb") as wav:
                        wav.setnchannels(1)
                        wav.setsampwidth(2)
                        wav.setframerate(16000)
                        wav.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())
                os.replace(temporary, path)
                self.available -= path.stat().st_size
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary)
            self._append(identity, "captured", live=live, samples=len(samples))
            return str(path)

    def append(self, identity: str, event: str, **data) -> str:
        with self._lock:
            return self._append(identity, event, **data)

    def recover(self, identity: str, text: str) -> str:
        """Refresh the convenience file; the per-ID journal remains authoritative."""
        destination = self.directory.parent / "last-recovery.txt"
        with self._lock:
            self._write_recovery(destination, text + "\n")
        return str(self.path(identity, ".txt"))

    def recover_interrupted(self) -> list[str]:
        """At startup, close durable session indexes left by the old process.

        Run before starting capture or delivery workers. This only collects
        recovery evidence; it never retries an insertion or transcription.
        """
        pending = []
        with self._lock:
            for path in self.directory.glob("*.jsonl"):
                entries, _ = self._recovery_records(path)
                events = {r["event"] for r in entries}
                if events.intersection({"session-start", "utterance"}) and "session-closed" not in events:
                    pending.append((path.stat().st_mtime, path.stem))
        recovered = []
        # The convenience file should end up holding the most recent session.
        for _, identity in sorted(pending):
            path = self.close_session(identity)
            if path:
                recovered.append(path)
        return recovered

    def close_session(self, identity: str) -> str | None:
        """Collect unresolved utterances from durable records in spoken order."""
        with self._lock:
            parts = []
            manifest = self.path(identity, ".jsonl")
            entries, damaged = self._recovery_records(manifest) if manifest.exists() else ([], False)
            if any(r.get('draft') for r in entries):
                return self._close_draft(identity, entries, damaged)
            if damaged:
                parts.append((-1, f"[Incomplete session journal; inspect {manifest} before pasting.]"))
            utterances = {r["utterance_id"]: r["sequence"] for r in entries if r["event"] == "utterance"}
            for utterance_id, sequence in utterances.items():
                self.revoke(utterance_id)
                path = self.path(utterance_id, ".jsonl")
                if not path.exists():
                    continue  # successful history may already have expired
                records, damaged = self._recovery_records(path)
                if damaged:
                    parts.append((sequence, f"[Incomplete utterance journal; inspect {path} before pasting. "
                                  f"Audio, if retained: {path.with_suffix('.wav')}]"))
                    continue
                outcome = next((r.get("outcome") for r in reversed(records)
                                if r["event"] == "outcome"), None)
                if outcome in self.SUCCESS:
                    continue
                text = ""
                for key in ("final", "raw", "live"):
                    text = next((r[key] for r in reversed(records) if r.get(key)), "")
                    if text:
                        break
                uncertain = outcome == "unknown" or (outcome is None and any(
                    r["event"] == "delivery-attempt" for r in records)) or any(
                    r.get("disposition") == "unknown" for r in records)
                if not text:
                    text = f"[Audio awaiting recovery: {path.with_suffix('.wav')}]"
                if uncertain:
                    text = "[Delivery uncertain; check the destination before pasting.]\n" + text
                parts.append((sequence, text))
            destination = None
            if parts:
                text = "\n\n".join(text for _, text in sorted(parts)) + "\n"
                destination = self.path(identity, ".recovery.txt")
                self._write_recovery(destination, text)
                self._write_recovery(self.directory.parent / "last-recovery.txt", text)
                self.available -= len(text.encode())
            self._append(identity, "session-closed", recovery=str(destination) if destination else "")
            return str(destination) if destination else None

    def _close_draft(self, identity, entries, damaged):
        """A draft snapshot replaces covered chunks; never concatenate revisions."""
        self.revoke(identity)
        snapshot = next((r for r in reversed(entries) if r['event'] == 'draft-update'), {})
        final = next((r.get('final', '') for r in reversed(entries) if 'final' in r), '')
        outcome = next((r.get('outcome') for r in reversed(entries) if r['event'] == 'outcome'), None)
        attempt = next((r for r in reversed(entries) if r['event'] == 'delivery-attempt'), None)
        result = next((r for r in reversed(entries) if r['event'] == 'delivery-result'
                       and attempt is not None and r.get('attempt') == attempt.get('attempt')), None)
        if outcome is None and result is not None and result.get('outcome') in self.SUCCESS:
            outcome = result['outcome']
        settled = outcome in self.SUCCESS
        closing = next((r for r in reversed(entries) if r['event'] == 'outcome'), {})
        if outcome == 'dropped' and final and closing.get('cancelled'):
            # A discarded draft is not unresolved work, but an accidental
            # Escape must be easy to undo: keep it where recovery points.
            self._write_recovery(self.directory.parent / 'last-recovery.txt', final + '\n')
        uncertain = outcome == 'unknown' or (outcome is None and attempt is not None
                                            and (result is None or result.get('outcome') == 'unknown'))
        parts = [(-1, final)] if final and not settled else []
        if damaged:
            parts.insert(0, (-2, '[Incomplete draft journal; inspect the journal before pasting.]'))
        for entry in entries:
            if entry['event'] != 'utterance':
                continue
            uid = entry['utterance_id']
            self.revoke(uid)
            path = self.path(uid, '.jsonl')
            if not path.exists():
                continue
            records, broken = self._recovery_records(path)
            if settled and not damaged:
                needed = any(r.get('recovery_needed') for r in records)
                self._append(uid, 'outcome', outcome=outcome, recovery_needed=needed)
                continue
            if not broken and entry['sequence'] <= snapshot.get('through', -1):
                continue
            last = next((r.get('outcome') for r in reversed(records) if r['event'] == 'outcome'), None)
            if last == 'dropped':
                continue
            text = ''
            for key in ('raw', 'final', 'live'):
                text = next((r[key] for r in reversed(records) if r.get(key)), '')
                if text:
                    break
            if broken:
                text = f'[Incomplete chunk journal: {path}]\n' + text
            parts.append((entry['sequence'], text or f'[Audio awaiting recovery: {path.with_suffix(".wav")}]'))
        destination = None
        if parts:
            text = '\n\n'.join(value for _, value in sorted(parts)) + '\n'
            if uncertain:
                text = '[Delivery uncertain; check the destination before pasting.]\n' + text
            destination = self.path(identity, '.recovery.txt')
            self._write_recovery(destination, text)
            self._write_recovery(self.directory.parent / 'last-recovery.txt', text)
            self.available -= len(text.encode())
        self._append(identity, 'session-closed', recovery=str(destination) if destination else '')
        return str(destination) if destination else None

    @staticmethod
    def _recovery_records(path):
        """A damaged record must not prevent recovery of other utterances.

        Keep the original file intact and make incompleteness explicit in the
        summary. Actual filesystem errors still propagate to storage handling.
        """
        records, damaged = [], False
        for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            try:
                record = json.loads(line)
                if not isinstance(record, dict) or not isinstance(record.get("event"), str):
                    raise ValueError("invalid journal record")
                if record["event"] == "utterance" and (
                        not isinstance(record.get("utterance_id"), str)
                        or not isinstance(record.get("sequence"), int)):
                    raise ValueError("invalid utterance reference")
                records.append(record)
            except ValueError as exc:
                damaged = True
                log.warning("recovery record %s:%d is unreadable: %s", path, number, exc)
        return records, damaged

    @staticmethod
    def _write_recovery(destination, text):
        fd, temporary = tempfile.mkstemp(prefix=".recovery-", dir=destination.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                os.fchmod(fd, 0o600)
                handle.write(text)
            os.replace(temporary, destination)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)

    def revoke(self, identity: str) -> None:
        self.path(identity, ".permit").unlink(missing_ok=True)

    def _append(self, identity: str, event: str, **data) -> str:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        entry = {"id": identity, "event": event, "time": time.time(), **data}
        encoded = json.dumps(entry, ensure_ascii=False) + "\n"
        with open(self.path(identity, ".jsonl"), "a+b") as handle:
            os.fchmod(handle.fileno(), 0o600)
            # A crash can leave the previous line unterminated. Separate it
            # from new events so a recovery close marker remains readable.
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    handle.write(b"\n")
                    self.available -= 1
            handle.write(encoded.encode())
        self.available -= len(encoded.encode())
        # This is a readable append-only companion, not a second mutable truth.
        with open(self.path(identity, ".txt"), "a", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            readable = f"[{event}]\n"
            for key, value in data.items():
                if value:
                    readable += f"{key}: {value}\n"
            handle.write(readable)
        self.available -= len(readable.encode())
        if event == "segment":
            self._append(data["session_id"], "utterance", utterance_id=identity, sequence=data["sequence"])
        if event == "delivery-attempt":
            with open(self.path(identity, ".permit"), "w") as handle:
                os.fchmod(handle.fileno(), 0o600)
        if event == "outcome":
            self.revoke(identity)
        if event == "session-closed" and not data.get("recovery"):
            # Controller metadata may expire normally. Unresolved utterances
            # have their own retained records, including session ID and order.
            with open(self.path(identity, ".done"), "w") as handle:
                os.fchmod(handle.fileno(), 0o600)
        if event == "outcome" and data.get("outcome") in self.SUCCESS and not data.get("recovery_needed"):
            audio = self.path(identity, ".wav")
            if audio.exists():
                size = audio.stat().st_size
                audio.unlink()
                self.available += size
            with open(self.path(identity, ".done"), "w") as handle:
                os.fchmod(handle.fileno(), 0o600)
        return str(self.path(identity, ".txt"))


def keep(directory: str, samples: np.ndarray, live_text: str, text: str,
         polished: str | None = None) -> str:
    """Debug aid (``recordings_dir``): store the audio and every transcript
    of a recording so models can be compared on real speech later."""
    os.makedirs(directory, mode=0o700, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    base = os.path.join(directory, stamp)
    with wave.open(base + ".wav", "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())
    with open(base + ".txt", "w", encoding="utf-8") as handle:
        handle.write(f"live:  {live_text}\nfinal: {text}\n")
        if polished is not None:
            handle.write(f"polished: {polished}\n")
    return base

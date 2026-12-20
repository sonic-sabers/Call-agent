"""Bounded audio cache for approved speech only; never caller/model-generated facts."""
from collections import OrderedDict, Counter
from contextlib import asynccontextmanager
import asyncio
import fcntl
import hashlib
import json
from pathlib import Path
import tempfile
import os
import time
import threading

from app.voice.voice_config import housr_speech_profile

DIRECTORY = Path(tempfile.gettempdir()) / "mehman-housr-audio"
MAX_ENTRIES = 64
MAX_BYTES = 24000 * 2 * 30
TTL = 86400
_MEMORY = OrderedDict()
_LOCK = threading.RLock()
_STATS = Counter()
_DATA = Path(__file__).parent / "data"
KNOWLEDGE_VERSION = hashlib.sha256(b"".join(
    (_DATA / name).read_bytes() for name in ("knowledge-base-v1.md", "properties.json", "lead-flow.json")
)).hexdigest()


def key_for(text, approved, *, rendered=None):
    if not text or text not in approved:
        return None
    # Match build_tts(conversational=True). Version changes invalidate old PCM.
    profile = ["housr-v4-indian", KNOWLEDGE_VERSION, text, rendered or text, housr_speech_profile(),
               "auto-language", False, "pcm_24000"]
    return hashlib.sha256(json.dumps(profile, ensure_ascii=False).encode()).hexdigest()


def read(key):
    if key is None:
        return None
    try:
        with _LOCK:
            entry = _MEMORY.get(key)
            if entry and time.time() - entry[0] < TTL:
                _MEMORY.move_to_end(key)
                _STATS["memory_hit"] += 1
                return entry[1]
            _MEMORY.pop(key, None)
        path = DIRECTORY / f"{key}.pcm"
        metadata = path.stat()
        if time.time() - metadata.st_mtime >= TTL or not 0 < metadata.st_size <= MAX_BYTES:
            _count("miss")
            return None
        audio = path.read_bytes()
        if not audio or len(audio) % 2 or len(audio) > MAX_BYTES:
            _count("miss")
            return None
        _remember(key, metadata.st_mtime, audio)
        _count("disk_hit")
        return audio
    except OSError:
        _count("miss")
        return None  # Cache unavailable: keep normal streaming functional.


def _remember(key, created, audio):
    with _LOCK:
        _MEMORY[key] = (created, audio)
        _MEMORY.move_to_end(key)
        while len(_MEMORY) > 16:
            _MEMORY.popitem(last=False)


def _count(event):
    with _LOCK:
        _STATS[event] += 1


def stats():
    with _LOCK:
        return dict(_STATS)


@asynccontextmanager
async def generation(key, *, wait_timeout=.75):
    """Share cold fills across threads/processes, with bounded, cancellable waits.

    Lock stripes bound lock files too. The caller rechecks the cache after entry.
    Failure or deadline expiry falls back to live synthesis.
    """
    lock = None
    try:
        if key:
            DIRECTORY.mkdir(mode=0o700, exist_ok=True)
            stripe = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) % MAX_ENTRIES
            lock = open(DIRECTORY / f"fill-{stripe}.lock", "a+b")
            deadline = time.monotonic() + wait_timeout
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        _count("fill_wait_timeout")
                        lock.close()
                        lock = None
                        break
                    await asyncio.sleep(.025)
    except OSError:
        if lock:
            lock.close()
            lock = None
        _count("error")
    except BaseException:
        if lock:
            lock.close()
        raise
    try:
        yield
    finally:
        if lock:
            lock.close()  # Also releases on producer cancellation or disconnect.


def write(key, audio):
    if not key or not audio or len(audio) % 2 or len(audio) > MAX_BYTES:
        return
    pending = None
    try:
        DIRECTORY.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=DIRECTORY, delete=False) as file:
            pending = file.name
            file.write(audio)
        os.replace(pending, DIRECTORY / f"{key}.pcm")
        _remember(key, time.time(), audio)
        _count("write")
        files = sorted(DIRECTORY.glob("*.pcm"), key=lambda path: path.stat().st_mtime, reverse=True)
        for path in files[MAX_ENTRIES:]:
            path.unlink(missing_ok=True)
    except OSError:
        _count("error")
    finally:
        if pending:
            try:
                Path(pending).unlink(missing_ok=True)
            except OSError:
                pass

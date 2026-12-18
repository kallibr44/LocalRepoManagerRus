import contextvars
import os
import re
import signal
import time

current_mirror_id = contextvars.ContextVar("current_mirror_id", default=None)
running = {}
progress = {}

_pct = re.compile(r"(\d{1,3})\s*%")
_downloaded = re.compile(r"Downloaded\s+(\d+)\s+packages", re.I)
_ansi = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_disk_at = 0.0
_speed_samples: dict[int, tuple[float, int]] = {}
_speed_smooth: dict[int, float] = {}
_speed_alpha = 0.6
_speed_min_gap = 4.0
_speed_stale = 20.0


def set_mirror(mirror_id: int):
    progress[mirror_id] = {
        "percent": None,
        "line": "запуск",
        "files": 0,
        "size_bytes": 0,
        "speed_bps": None,
    }
    _speed_samples.pop(mirror_id, None)
    _speed_smooth.pop(mirror_id, None)
    return current_mirror_id.set(mirror_id)


def track(process):
    mirror_id = current_mirror_id.get()
    if mirror_id is not None:
        running[mirror_id] = process
    return mirror_id


def note(line: str):
    mirror_id = current_mirror_id.get()
    if mirror_id is None:
        return
    item = progress.setdefault(mirror_id, {})
    text = _ansi.sub("", line).strip()
    if text:
        item["line"] = text[:300]
    match = _pct.search(text)
    if match:
        item["percent"] = int(match.group(1))
    done = _downloaded.search(text)
    low = text.lower()
    if done:
        item["files"] = int(done.group(1))
    elif ".rpm" in low and ("[skipped]" in low or "[downloaded]" in low):
        item["files"] = int(item.get("files") or 0) + 1
    elif "downloading" in low and ".deb" in low:
        item["files"] = int(item.get("files") or 0) + 1
    _guard_disk(mirror_id)


def _guard_disk(mirror_id: int):
    global _disk_at
    now = time.time()
    if now - _disk_at < 10:
        return
    _disk_at = now
    from app.services.proxy import sync_blocked

    reason = sync_blocked()
    if not reason:
        return
    item = progress.setdefault(mirror_id, {})
    item["stop_reason"] = reason.replace("не запущен", "остановлен")
    process = running.get(mirror_id)
    if process is None or process.returncode is not None:
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def mark_stopped(mirror_id: int, reason: str = "Остановлено пользователем"):
    item = progress.setdefault(mirror_id, {})
    item["cancelled"] = True
    item["stop_reason"] = reason


def set_files(files: int, size_bytes: int):
    mirror_id = current_mirror_id.get()
    if mirror_id is None:
        return
    item = progress.setdefault(mirror_id, {})
    item["files"] = files
    item["size_bytes"] = size_bytes


def sample_bytes(mirror_id: int, size_bytes: int | None):
    """Скорость как сглаженный прирост объёма за время. Вызывается при каждом опросе прогресса.

    Если объём не менялся дольше _speed_stale секунд, скорость считаем нулевой: качать уже нечего.
    """
    if mirror_id is None or size_bytes is None:
        return None
    item = progress.setdefault(mirror_id, {})
    now = time.time()
    size_bytes = int(size_bytes)
    last = _speed_samples.get(mirror_id)
    if last is None:
        _speed_samples[mirror_id] = (now, size_bytes)
        item["speed_bps"] = 0
        return 0
    at, prev = last
    if size_bytes < prev:
        # объём уменьшился: старую точку сбрасываем, скорость не показываем
        _speed_samples[mirror_id] = (now, size_bytes)
        item["speed_bps"] = None
        return None
    if now - at >= _speed_stale:
        _speed_smooth.pop(mirror_id, None)
        _speed_samples[mirror_id] = (now, size_bytes)
        item["speed_bps"] = 0
        return 0
    if size_bytes == prev or now - at < _speed_min_gap:
        return item.get("speed_bps")
    instant = (size_bytes - prev) / (now - at)
    smooth = _speed_smooth.get(mirror_id)
    smooth = instant if smooth is None else _speed_alpha * instant + (1 - _speed_alpha) * smooth
    _speed_smooth[mirror_id] = smooth
    _speed_samples[mirror_id] = (now, size_bytes)
    item["speed_bps"] = int(smooth)
    return smooth


def untrack(mirror_id):
    if mirror_id is not None:
        running.pop(mirror_id, None)


def get_process(mirror_id: int):
    return running.get(mirror_id)


def get_progress(mirror_id: int):
    return progress.get(mirror_id, {})

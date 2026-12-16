import asyncio
import copy
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.parse
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections.abc import Callable
from typing import Any, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    EASTERN_TZ = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError as exc:  # pragma: no cover - depends on host tz database
    raise RuntimeError("America/New_York timezone data is unavailable; install the 'tzdata' dependency.") from exc

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
_raw_logger = logging.getLogger("PermBot")


class PermLogger:
    def __init__(self, target_logger: logging.Logger):
        self._logger = target_logger

    def __call__(self, message: str, level: str = "INFO") -> None:
        self._logger.log(getattr(logging, level.upper(), logging.INFO), message)

    def info(self, msg: str, *args, **kwargs) -> None:
        self._logger.info(msg, *args, **kwargs)

    def error(self, msg: str, *args, **kwargs) -> None:
        self._logger.error(msg, *args, **kwargs)

    def warning(self, msg: str, *args, **kwargs) -> None:
        self._logger.warning(msg, *args, **kwargs)

    warn = warning

    def critical(self, msg: str, *args, **kwargs) -> None:
        self._logger.critical(msg, *args, **kwargs)

    def debug(self, msg: str, *args, **kwargs) -> None:
        self._logger.debug(msg, *args, **kwargs)

    def exception(self, msg: str, *args, **kwargs) -> None:
        self._logger.exception(msg, *args, **kwargs)


log = PermLogger(_raw_logger)
logger = _raw_logger
TOKEN_KEYS = ["DISCORD_TOKEN", "BOT_TOKEN", "TOKEN", "DISCORD_BOT_TOKEN", "APP_TOKEN"]


def secure_env_path() -> Path:
    """Per-user token file kept outside the project folder (and so outside any cloud-synced copy of it)."""
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / ".config"
    return root / "PermBot" / ".env"


def _token_from_env_file(env_file: Path, keys: list[str]) -> str:
    if not env_file.is_file():
        return ""
    try:
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            env_key, value = line.split("=", 1)
            env_key = env_key.strip()
            value = value.strip().strip("'").strip('"')
            if env_key in keys and value:
                return value
    except (OSError, UnicodeError):
        pass
    return ""


LEGACY_TOKEN_FILES = ("token.txt", ".token", "token", "bot.token.txt")


def find_token(key: str | None = None, filepath: str = ".env") -> tuple[str, str]:
    """Return (token, source). source is "environment", "secure_file", "project_env", "legacy_file" or ""."""
    keys = [key] if key else TOKEN_KEYS
    for candidate in keys:
        value = os.getenv(candidate) if candidate else None
        if value and value.strip():
            return value.strip().strip("'").strip('"'), "environment"

    secure_token = _token_from_env_file(secure_env_path(), keys)
    if secure_token:
        return secure_token, "secure_file"

    project_token = _token_from_env_file(Path(filepath), keys)
    if project_token:
        return project_token, "project_env"

    for fallback in LEGACY_TOKEN_FILES:
        token_file = Path(filepath).parent / fallback
        if token_file.is_file():
            try:
                content = token_file.read_text(encoding="utf-8-sig").strip()
                if content and not content.startswith("#"):
                    token = content.splitlines()[0].strip().strip("'").strip('"')
                    if token:
                        return token, "legacy_file"
            except (OSError, UnicodeError):
                pass
    return "", ""


def load_token(key: str | None = None, filepath: str = ".env") -> str:
    return find_token(key, filepath)[0]


def path_is_cloud_synced(path: Path) -> bool:
    """True when `path` is inside a OneDrive, Dropbox or Google Drive folder."""
    resolved = path.resolve()
    for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        root = os.environ.get(variable)
        if root:
            try:
                resolved.relative_to(Path(root).resolve())
                return True
            except ValueError:
                pass
    return any(part.casefold().startswith(("onedrive", "dropbox", "google drive")) for part in resolved.parts)


def get_env(key: str, default: Any = None, filepath: str = ".env") -> Any:
    value = os.getenv(key)
    if value is not None:
        return value
    env_file = Path(filepath)
    if env_file.is_file():
        try:
            for line in env_file.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                env_key, value = line.split("=", 1)
                if env_key.strip() == key:
                    return value.strip().strip("'").strip('"')
        except (OSError, UnicodeError):
            pass
    return default


async def delete_after_delay(message: Any, delay: float = 5.0) -> None:
    try:
        await asyncio.sleep(delay)
        if hasattr(message, "delete") and callable(message.delete):
            await message.delete()
    except Exception:
        _raw_logger.debug("Could not delete a delayed Discord message.", exc_info=True)


_CORRUPT_JSON_ARCHIVED: set[Path] = set()
_JSON_LOCKS: dict[Path, threading.RLock] = {}
_JSON_LOCKS_GUARD = threading.Lock()
T = TypeVar("T")


def _json_lock(path: Path) -> threading.RLock:
    resolved = path.resolve(strict=False)
    with _JSON_LOCKS_GUARD:
        return _JSON_LOCKS.setdefault(resolved, threading.RLock())


def _fresh_default(default: Any) -> Any:
    return copy.deepcopy(default if default is not None else {})


def _preserve_runtime_file(path: Path, reason: Any) -> None:
    resolved = path.resolve(strict=False)
    if resolved in _CORRUPT_JSON_ARCHIVED or not path.is_file():
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    preserved = path.with_name(f"{path.name}.corrupt-{stamp}")
    try:
        shutil.copy2(path, preserved)
        _CORRUPT_JSON_ARCHIVED.add(resolved)
        log.error("Invalid runtime data in %s; preserved at %s: %s", path, preserved, reason)
    except OSError as archive_exc:
        log.error("Invalid runtime data in %s; preservation failed: %s", path, archive_exc)


# Parsed-JSON cache keyed by resolved path -> (mtime_ns, size, data). Listeners like afk.on_message read
# data files on every event; with the cache an unchanged file costs one stat() instead of read+parse.
# Callers always get a deep copy, so mutating a returned value can never corrupt the cache.
_JSON_CACHE: dict[Path, tuple[int, int, Any]] = {}


def _cache_store(path: Path, data: Any) -> None:
    try:
        stat = path.stat()
    except OSError:
        _JSON_CACHE.pop(path.resolve(strict=False), None)
        return
    _JSON_CACHE[path.resolve(strict=False)] = (stat.st_mtime_ns, stat.st_size, copy.deepcopy(data))


def _load_json_unlocked(path: Path, default: Any = None) -> Any:
    try:
        stat = path.stat()
    except FileNotFoundError:
        _JSON_CACHE.pop(path.resolve(strict=False), None)
        return _fresh_default(default)
    except OSError:
        stat = None
    if stat is not None:
        cached = _JSON_CACHE.get(path.resolve(strict=False))
        if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return copy.deepcopy(cached[2])
    try:
        content = path.read_text(encoding="utf-8-sig").strip()
        if not content:
            return _fresh_default(default)
        data = json.loads(content)
        _cache_store(path, data)
        return data
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        _preserve_runtime_file(path, exc)
        return _fresh_default(default)


def load_json(filepath: str | os.PathLike[str], default: Any = None) -> Any:
    """Load JSON while preserving malformed runtime data before replacement."""
    path = Path(filepath)
    with _json_lock(path):
        return _load_json_unlocked(path, default)


_REPLACE_ATTEMPTS = 6


def _replace_with_retry(source: Path, target: Path) -> None:
    """os.replace, retrying while Windows reports the target as locked.

    OneDrive sync and antivirus scanners briefly hold open handles on freshly written files; on Windows that
    makes os.replace raise PermissionError even though a moment later it would succeed.
    """
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(0.05 * (2 ** attempt))  # 50ms .. 800ms, ~1.5s total


def _save_json_unlocked(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(temp_path, path)
        _cache_store(path, data)
        # Persist the directory entry where supported.
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def save_json(filepath: str | os.PathLike[str], data: Any) -> bool:
    """Atomically replace a JSON file with a flushed, fsynced complete file."""
    path = Path(filepath)
    with _json_lock(path):
        _save_json_unlocked(path, data)
    return True


def update_json(
    filepath: str | os.PathLike[str],
    updater: Callable[[Any], T],
    default: Any = None,
) -> T:
    """Atomically perform a locked read/modify/write transaction."""
    path = Path(filepath)
    with _json_lock(path):
        data = _load_json_unlocked(path, default)
        if default is not None and not isinstance(data, type(default)):
            reason = f"expected a {type(default).__name__} root, found {type(data).__name__}"
            _preserve_runtime_file(path, reason)
            data = _fresh_default(default)
        result = updater(data)
        _save_json_unlocked(path, data)
        return result


# Async wrappers: run the blocking (fsync'd) file work in a worker thread so the event loop - gateway
# heartbeats and voice audio - never waits on disk. The per-file threading.RLock keeps them transactional,
# and updaters still run synchronously under that lock, so read-modify-write stays atomic.
async def aload_json(filepath: str | os.PathLike[str], default: Any = None) -> Any:
    return await asyncio.to_thread(load_json, filepath, default)


async def asave_json(filepath: str | os.PathLike[str], data: Any) -> bool:
    return await asyncio.to_thread(save_json, filepath, data)


async def aupdate_json(filepath: str | os.PathLike[str], updater: Callable[[Any], T], default: Any = None) -> T:
    return await asyncio.to_thread(update_json, filepath, updater, default)


def weak_lock(registry: weakref.WeakValueDictionary, key: Any) -> asyncio.Lock:
    """Return a shared lock for key; the entry vanishes once no task holds it."""
    lock = registry.get(key)
    if lock is None:
        lock = asyncio.Lock()
        registry[key] = lock
    return lock


class ParsedDuration(timedelta):
    @property
    def seconds_total(self) -> int:
        return int(self.total_seconds())

    def __int__(self) -> int:
        return int(self.total_seconds())

    def __float__(self) -> float:
        return float(self.total_seconds())


def safe_int(value: Any, default: int = 0) -> int:
    """Convert persisted/user-adjacent values without malformed state crashing a cog."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def parse_duration(time_str: str | None) -> ParsedDuration | None:
    """Parse a complete duration; reject partial or malformed input."""
    if not time_str:
        return None
    clean = str(time_str).strip().lower()
    token = re.compile(
        r"(\d+(?:\.\d+)?)\s*"
        r"(weeks?|days?|hours?|hrs?|minutes?|mins?|seconds?|secs?|[smhdw])?"
    )
    matches = list(token.finditer(clean))
    if not matches:
        return None
    multipliers = {
        "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
        "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
        "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
        "d": 86400, "day": 86400, "days": 86400,
        "w": 604800, "week": 604800, "weeks": 604800,
        "": 3600,
    }
    total_seconds = 0.0
    cursor = 0
    for match in matches:
        separator = clean[cursor:match.start()].strip(" ,+")
        if separator not in ("", "and"):
            return None
        total_seconds += float(match.group(1)) * multipliers[(match.group(2) or "").lower()]
        cursor = match.end()
    if clean[cursor:].strip(" ,+") or total_seconds < 0 or total_seconds > 10 * 365 * 86400:
        return None
    return ParsedDuration(seconds=int(total_seconds))


def create_progress_bar(current: float, total: float, length: int = 10, filled_char: str = "█", empty_char: str = "░") -> str:
    if total <= 0:
        return empty_char * length
    progress = max(0.0, min(1.0, current / total))
    filled = round(progress * length)
    return filled_char * filled + empty_char * (length - filled)


def format_seconds(seconds: float) -> str:
    secs = int(max(0, seconds))
    minutes, secs = divmod(secs, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours > 0 else f"{minutes:02d}:{secs:02d}"


format_duration = format_seconds
humanize_time = format_seconds


def format_bytes(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0:
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} PB"


WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}


def parse_eastern_datetime(date_str: str, time_str: str) -> datetime:
    now_et = datetime.now(EASTERN_TZ)
    date_value = date_str.strip().lower()
    time_value = time_str.strip().lower()
    if date_value in {"today", "tdy", "t"}:
        target_date = now_et.date()
    elif date_value in {"tomorrow", "tmrw", "tmw"}:
        target_date = now_et.date() + timedelta(days=1)
    elif date_value in WEEKDAYS:
        days_ahead = (WEEKDAYS[date_value] - now_et.weekday()) % 7 or 7
        target_date = now_et.date() + timedelta(days=days_ahead)
    else:
        target_date = None
        for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d", "%m-%d", "%d/%m/%Y"):
            try:
                parsed = datetime.strptime(date_value, fmt)
                year = parsed.year if "%Y" in fmt else now_et.year
                target_date = parsed.replace(year=year).date()
                break
            except ValueError:
                continue
        if target_date is None:
            raise ValueError(f"Could not understand date: '{date_str}'")

    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", time_value)
    if not match:
        raise ValueError(f"Could not understand time: '{time_str}'")
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    meridiem = match.group(3)
    if minute > 59 or (meridiem and not 1 <= hour <= 12) or (not meridiem and hour > 23):
        raise ValueError(f"Could not understand time: '{time_str}'")
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0

    result = datetime(target_date.year, target_date.month, target_date.day, hour, minute, tzinfo=EASTERN_TZ)
    round_trip = result.astimezone(timezone.utc).astimezone(EASTERN_TZ)
    if (round_trip.date(), round_trip.hour, round_trip.minute) != (result.date(), result.hour, result.minute):
        raise ValueError(f"Time does not exist in US Eastern due to daylight saving: '{time_str}'")
    return result


def parse_dt_flexible(value: datetime | str | float | None) -> datetime:
    if value is None:
        return datetime.now(EASTERN_TZ)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=EASTERN_TZ)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc).astimezone(EASTERN_TZ)
    if isinstance(value, str):
        try:
            result = datetime.fromisoformat(value.strip())
            return result if result.tzinfo else result.replace(tzinfo=EASTERN_TZ)
        except ValueError as exc:
            raise ValueError(f"Invalid date/time value: {value!r}") from exc
    raise ValueError(f"Unsupported date/time value: {value!r}")


def generate_gcal_link(
    title: str,
    description: str,
    start_dt: datetime | str | float,
    end_dt: datetime | str | float | None = None,
) -> str:
    start_utc = parse_dt_flexible(start_dt).astimezone(timezone.utc)
    end_utc = parse_dt_flexible(end_dt).astimezone(timezone.utc) if end_dt else start_utc + timedelta(hours=1)
    fmt = "%Y%m%dT%H%M%SZ"
    params = {
        "text": title or "Discord Event",
        "details": description or "",
        "dates": f"{start_utc.strftime(fmt)}/{end_utc.strftime(fmt)}",
    }
    return "https://calendar.google.com/calendar/render?action=TEMPLATE&" + urllib.parse.urlencode(params)

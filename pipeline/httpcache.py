"""Polite HTTP for the public data APIs: timeouts, retry with backoff, and an
on-disk response cache under ``config.DATA_DIR/cache/``.

- ``get()`` retries connection errors, timeouts, HTTP 429 and 5xx with
  exponential backoff (``BACKOFF_S``, doubling). Read timeouts are retried at
  most once: a server that took 60 s once usually does it again.
- ``cached_bytes()`` / ``cached_json()`` store the raw response body on disk.
  ``ttl=None`` keeps it forever (closed date ranges, finished NDBC yearly
  files); otherwise it is refetched once older than ``ttl``. A 404 is
  remembered for ``MISSING_TTL`` so a nightly run does not ask again.

Cache files are named by source plus a hash of the URL and parameters, or by
an explicit ``name`` (e.g. ``ndbc/<buoy>h2024.txt.gz``). Delete the directory
to start over.
"""

import hashlib
import json
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional

import requests

import config

DEFAULT_TIMEOUT = 30            # seconds
RETRIES = 2                     # extra attempts after the first
BACKOFF_S = 2.0                 # first retry delay; doubles each time
MISSING_TTL = timedelta(days=1)  # how long a 404 is remembered

# Tests point this at a temp directory (see tests/conftest.py).
CACHE_DIR_OVERRIDE: Optional[Path] = None

_sleep = time.sleep


class NotFound(Exception):
    """The server answered 404 (or a cached 404 is still fresh)."""


def cache_dir() -> Path:
    return CACHE_DIR_OVERRIDE or Path(config.DATA_DIR) / "cache"


def _retryable_status(code: int) -> bool:
    return code == 429 or code >= 500


def get(url: str, params: Optional[dict] = None, timeout: float = DEFAULT_TIMEOUT,
        retries: int = RETRIES, headers: Optional[dict] = None):
    """``requests.get`` with retries. Returns the response for any status
    below 400 and for 404; raises the last error otherwise."""
    kwargs: dict[str, Any] = {"params": params, "timeout": timeout}
    if headers:
        kwargs["headers"] = headers
    timeouts = 0
    for attempt in range(retries + 1):
        last = attempt >= retries
        try:
            resp = requests.get(url, **kwargs)
        except requests.Timeout:
            if last or timeouts >= 1:
                raise
            timeouts += 1
        except requests.ConnectionError:
            if last:
                raise
        else:
            code = getattr(resp, "status_code", 200)
            if code < 400 or code == 404:
                return resp
            if last or not _retryable_status(code):
                resp.raise_for_status()
                return resp
        _sleep(BACKOFF_S * (2 ** attempt))
    raise AssertionError("unreachable")


def get_json(url: str, params: Optional[dict] = None, timeout: float = DEFAULT_TIMEOUT,
             retries: int = RETRIES, headers: Optional[dict] = None) -> Optional[dict]:
    """JSON body of a GET, or None (with a warning) on any failure or 404."""
    try:
        resp = get(url, params, timeout, retries, headers)
        if getattr(resp, "status_code", 200) == 404:
            raise NotFound(url)
        return resp.json()
    except Exception as exc:
        print(f"  WARNING: request to {url} failed: {exc}")
        return None


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

def _key(url: str, params: Optional[dict]) -> str:
    raw = url + "?" + json.dumps(params or {}, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()[:20]


def _fresh(path: Path, ttl: Optional[timedelta]) -> bool:
    if not path.exists():
        return False
    return ttl is None or time.time() - path.stat().st_mtime < ttl.total_seconds()


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _body(resp) -> bytes:
    content = getattr(resp, "content", None)
    if isinstance(content, (bytes, bytearray)):
        return bytes(content)
    return json.dumps(resp.json()).encode()


def cached_bytes(url: str, params: Optional[dict] = None, *, source: str,
                 name: Optional[str] = None, ttl: Optional[timedelta] = None,
                 timeout: float = DEFAULT_TIMEOUT, retries: int = RETRIES,
                 headers: Optional[dict] = None) -> bytes:
    """Response body, from the cache when fresh. Raises ``NotFound`` on a 404
    (remembered for ``MISSING_TTL``) and the request error on other failures.
    A stale cached copy is returned if the refetch fails."""
    path = cache_dir() / source / (name or _key(url, params))
    missing = path.with_name(path.name + ".404")
    if _fresh(path, ttl):
        return path.read_bytes()
    if _fresh(missing, MISSING_TTL):
        raise NotFound(url)
    try:
        resp = get(url, params, timeout, retries, headers)
    except Exception:
        if path.exists():
            print(f"  WARNING: {url} failed; using the cached copy")
            return path.read_bytes()
        raise
    if getattr(resp, "status_code", 200) == 404:
        _write(missing, b"")
        raise NotFound(url)
    data = _body(resp)
    _write(path, data)
    missing.unlink(missing_ok=True)
    return data


def cached_json(url: str, params: Optional[dict] = None, *, source: str,
                ttl: Optional[timedelta] = None, timeout: float = DEFAULT_TIMEOUT,
                retries: int = RETRIES, headers: Optional[dict] = None) -> Optional[dict]:
    """Parsed JSON via ``cached_bytes`` (name ``<hash>.json``), or None with
    a warning on failure."""
    try:
        data = cached_bytes(url, params, source=source, name=_key(url, params) + ".json",
                            ttl=ttl, timeout=timeout, retries=retries, headers=headers)
        return json.loads(data)
    except Exception as exc:
        print(f"  WARNING: request to {url} failed: {exc}")
        return None


def ttl_for_range(end_date, today, settled_days: int = 45) -> Optional[timedelta]:
    """Cache forever when a date range ended at least ``settled_days`` ago
    (the data are final), else for six hours."""
    return None if (today - end_date).days >= settled_days else timedelta(hours=6)

"""
Shared pytest fixtures.

- ``tmp_db`` gives each test an isolated, initialised SQLite database.
- ``load_fixture`` loads recorded API responses from ``tests/fixtures/`` so
  tests can run offline.
- ``mock_requests_get`` replaces ``requests.get`` with a stub that serves
  recorded responses.
"""

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

# Make the project root importable (config.py and cli.py live there).
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Safety net: point the data directory at a throwaway location *before*
# config is imported anywhere, so no test can ever touch the real database.
os.environ["FISHING_LOG_DATA_DIR"] = tempfile.mkdtemp(prefix="fishing-log-test-")

import config  # noqa: E402


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def _redirect_default_db_path(monkeypatch, module, old_path: Path, new_path: Path) -> None:
    """
    Functions declared as ``def f(..., db_path=config.DB_PATH)`` capture the
    path at import time, so patching ``config.DB_PATH`` alone is not enough.
    Rewrite those captured defaults (monkeypatch restores them afterwards).
    """
    for obj in vars(module).values():
        defaults = getattr(obj, "__defaults__", None)
        if callable(obj) and defaults and old_path in defaults:
            new_defaults = tuple(new_path if d == old_path else d for d in defaults)
            monkeypatch.setattr(obj, "__defaults__", new_defaults)


@pytest.fixture
def tmp_db_path(tmp_path, monkeypatch) -> Path:
    """
    Redirect every DB path the code knows about to ``tmp_path`` and return the
    new database path. The database file is not created.
    """
    # Import DB-using modules *before* patching, so their captured defaults
    # hold the original path and can be found and rewritten below.
    import pipeline.db  # noqa: F401

    data_dir = tmp_path / "data"
    db_path = data_dir / "fishing_log.db"
    old_db_path = config.DB_PATH

    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "FITS_DIR", data_dir / "fits")
    monkeypatch.setattr(config, "DB_PATH", db_path)

    for name, module in list(sys.modules.items()):
        if module is not None and name.startswith("pipeline"):
            _redirect_default_db_path(monkeypatch, module, old_db_path, db_path)

    return db_path


@pytest.fixture
def tmp_db(tmp_db_path) -> Path:
    """An initialised, empty database in a temp directory. Returns its path."""
    from pipeline import db

    db.init_db()  # no argument: exercises the redirected default path
    assert tmp_db_path.exists()
    return tmp_db_path


@pytest.fixture(autouse=True)
def isolated_http_cache(tmp_path, monkeypatch):
    """Each test gets its own empty HTTP cache, no retry delays and no
    in-process NDBC records from another test."""
    from pipeline import httpcache, observed

    monkeypatch.setattr(httpcache, "CACHE_DIR_OVERRIDE", tmp_path / "http-cache")
    monkeypatch.setattr(httpcache, "_sleep", lambda s: None)
    observed._YEAR_RECORDS.clear()
    yield
    observed._YEAR_RECORDS.clear()


# ---------------------------------------------------------------------------
# Recorded API responses
# ---------------------------------------------------------------------------

def _load_fixture(name: str):
    path = FIXTURES_DIR / name
    if not path.suffix:
        path = path.with_suffix(".json")
    with path.open() as fh:
        return json.load(fh)


@pytest.fixture
def load_fixture():
    """Return a loader: ``load_fixture("noaa_tides_hilo")`` -> parsed JSON."""
    return _load_fixture


class FakeResponse:
    def __init__(self, payload, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"HTTP {self.status_code}")


@pytest.fixture
def mock_requests_get(monkeypatch):
    """
    Stub ``requests.get`` for offline tests.

    Usage::

        calls = mock_requests_get({"tidesandcurrents.noaa.gov": "noaa_tides_hilo"})

    Each key is a substring matched against the requested URL; the value is a
    fixture file name (or an already-parsed payload). Requests to unmapped
    URLs fail the test. Returns the list of ``(url, params)`` calls made.
    """
    import requests

    def install(routes: dict):
        calls: list[tuple[str, dict]] = []

        def fake_get(url, params=None, **kwargs):
            calls.append((url, params or {}))
            for fragment, payload in routes.items():
                if fragment in url:
                    if isinstance(payload, str):
                        payload = _load_fixture(payload)
                    return FakeResponse(payload)
            pytest.fail(f"Unexpected HTTP request in offline test: {url}")

        monkeypatch.setattr(requests, "get", fake_get)
        return calls

    return install


# Fixture used by the schema v2 tests
from pipeline import db  # noqa: E402


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    """Fresh, fully migrated database; config.DB_PATH points at it."""
    path = tmp_path / "fishing_log.db"
    monkeypatch.setattr(config, "DB_PATH", path)
    db.init_db(path)
    return path

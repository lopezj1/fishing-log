import pytest

import config
from pipeline import db


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    """Fresh, fully migrated database; config.DB_PATH points at it."""
    path = tmp_path / "fishing_log.db"
    monkeypatch.setattr(config, "DB_PATH", path)
    db.init_db(path)
    return path

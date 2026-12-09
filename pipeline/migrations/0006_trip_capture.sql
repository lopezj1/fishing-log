-- Trip capture (issues #54, #56, #57): raw messages as the source of truth,
-- parser output on trips, parser-owned rows, photos and Telegram bot state.
-- Additive only (ALTER TABLE ADD COLUMN / new tables), so it composes with
-- other migrations that touch the same tables.

-- Full parser output and its schema version, so `fishing-log reparse` can diff.
ALTER TABLE trips ADD COLUMN parsed_json TEXT
    CHECK (parsed_json IS NULL OR json_valid(parsed_json));
ALTER TABLE trips ADD COLUMN parser_schema_version TEXT;
ALTER TABLE trips ADD COLUMN parsed_at TEXT;

-- Placeholder spots created from messages/pins that need a human look.
ALTER TABLE spots ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0
    CHECK (needs_review IN (0, 1));

-- Rows created from parser output are replaced on re-parse; others are kept.
ALTER TABLE observations ADD COLUMN from_parser INTEGER NOT NULL DEFAULT 0
    CHECK (from_parser IN (0, 1));

-- Tips that came from a trip's lessons (replaced on re-parse of that trip).
ALTER TABLE tips ADD COLUMN trip_id INTEGER REFERENCES trips(id) ON DELETE CASCADE;
CREATE INDEX idx_tips_trip ON tips(trip_id);

-- Raw messages that make up a trip, in order. Text messages are re-parsed by
-- `fishing-log reparse`; location pins keep the spot they resolved to.
CREATE TABLE trip_messages (
    id          INTEGER PRIMARY KEY,
    trip_id     INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL DEFAULT 0,
    kind        TEXT NOT NULL DEFAULT 'text' CHECK (kind IN ('text', 'location')),
    text        TEXT,
    sent_at     TEXT,                   -- ISO 8601 UTC
    asked       TEXT CHECK (asked IS NULL OR json_valid(asked)),  -- questions asked before it (JSON list)
    lat         REAL,
    lon         REAL,
    spot_id     INTEGER REFERENCES spots(id) ON DELETE SET NULL,
    source      TEXT,                   -- telegram | manual
    chat_id     INTEGER,
    message_id  INTEGER,
    created_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_trip_messages_trip ON trip_messages(trip_id, position);
CREATE INDEX idx_trip_messages_sent ON trip_messages(sent_at);

-- Photos stored under $FISHING_LOG_DATA_DIR (path is relative to it).
CREATE TABLE trip_photos (
    id              INTEGER PRIMARY KEY,
    trip_id         INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    observation_id  INTEGER REFERENCES observations(id) ON DELETE SET NULL,
    path            TEXT NOT NULL,
    file_unique_id  TEXT,
    caption         TEXT,
    sent_at         TEXT,               -- ISO 8601 UTC
    taken_at        TEXT,               -- from EXIF when available
    lat             REAL,
    lon             REAL,
    created_at      TEXT DEFAULT (datetime('now')),
    UNIQUE (trip_id, path)
);
CREATE INDEX idx_trip_photos_trip ON trip_photos(trip_id);

-- Telegram bot drafts (pending messages awaiting confirmation). Kept in the DB
-- so a restart does not lose them. At most one open draft per chat.
CREATE TABLE bot_drafts (
    id              INTEGER PRIMARY KEY,
    chat_id         INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'saved', 'discarded', 'expired')),
    merge_trip_id   INTEGER REFERENCES trips(id) ON DELETE SET NULL,
    messages        TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(messages)),
    photos          TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(photos)),
    parsed_json     TEXT CHECK (parsed_json IS NULL OR json_valid(parsed_json)),
    questions       TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(questions)),
    trip_id         INTEGER REFERENCES trips(id) ON DELETE SET NULL,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX idx_bot_drafts_open ON bot_drafts(chat_id) WHERE status = 'open';

-- Telegram messages already handled (redelivered updates are ignored).
CREATE TABLE bot_seen_messages (
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    seen_at     TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (chat_id, message_id)
);

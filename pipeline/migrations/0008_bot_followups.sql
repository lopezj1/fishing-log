-- Debrief follow-ups (issue #82): after a trip is saved, the bot asks for
-- manual-only fields the messages did not mention (lure, lure oz, water
-- clarity, bait), at most two questions per trip. One row per round of
-- questions; `keys` are the follow-up keys asked, so a trip is never asked
-- the same thing twice. Additive only (new table).

CREATE TABLE bot_followups (
    id          INTEGER PRIMARY KEY,
    chat_id     INTEGER NOT NULL,
    trip_id     INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    keys        TEXT NOT NULL CHECK (json_valid(keys)),       -- follow-up keys (JSON list)
    questions   TEXT NOT NULL CHECK (json_valid(questions)),  -- question texts (JSON list)
    status      TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'answered', 'skipped', 'expired')),
    asked_at    TEXT NOT NULL,          -- ISO 8601 UTC
    closed_at   TEXT
);
CREATE UNIQUE INDEX idx_bot_followups_open ON bot_followups(chat_id) WHERE status = 'open';
CREATE INDEX idx_bot_followups_trip ON bot_followups(trip_id);

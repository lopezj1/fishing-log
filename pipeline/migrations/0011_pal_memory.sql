-- Fishing pal conversation memory (issue #78): the last few question/answer
-- turns per Telegram chat, so follow-ups ("and in the fall?") have context.
-- Only the user's text and the pal's final answer are kept (no tool calls);
-- turns older than the memory window are ignored and pruned on write.
-- Additive only (new table), so it composes with other migrations.

CREATE TABLE pal_turns (
    id          INTEGER PRIMARY KEY,
    chat_id     INTEGER NOT NULL,
    role        TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content     TEXT NOT NULL,
    created_at  TEXT NOT NULL           -- ISO 8601 UTC
);
CREATE INDEX idx_pal_turns_chat ON pal_turns(chat_id, id);

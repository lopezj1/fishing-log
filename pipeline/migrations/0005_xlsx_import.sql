-- Columns for the spreadsheet importer (`fishing-log import-xlsx`).
--
-- source_key:    stable identity of the source sheet row / note, so a re-run
--                of the import inserts no duplicates.
-- import_flags:  JSON list of things the importer repaired or could not
--                decide (e.g. an Excel-mangled range, a guessed am/pm), each
--                with the original cell text, for later review.
-- obs_moon_*:    the moon phase as recorded in the sheet (observed value;
--                environmental_data.moon_illumination_pct is the API side).

ALTER TABLE trips ADD COLUMN source_key TEXT;
ALTER TABLE trips ADD COLUMN import_flags TEXT
    CHECK (import_flags IS NULL OR json_valid(import_flags));
ALTER TABLE trips ADD COLUMN obs_moon_illumination_pct REAL;
ALTER TABLE trips ADD COLUMN obs_moon_phase TEXT;
CREATE UNIQUE INDEX idx_trips_source_key ON trips(source_key);

ALTER TABLE tips ADD COLUMN source_key TEXT;
CREATE UNIQUE INDEX idx_tips_source_key ON tips(source_key);

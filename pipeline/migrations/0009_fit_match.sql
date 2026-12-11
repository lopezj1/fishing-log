-- FIT activity matching (issue #67): a Garmin activity is attached to an
-- existing trip that overlaps it in time instead of creating a new trip.
-- Additive only, so it composes with other migrations that touch trips.

-- Identity of the attached FIT activity, independent of the file's path:
-- '<manufacturer>:<serial>:<time_created>' from the FIT file_id message, else
-- 'start:<session start UTC>'. Recognizes a re-exported or moved copy of an
-- activity that is already ingested.
ALTER TABLE trips ADD COLUMN fit_activity_key TEXT;
CREATE UNIQUE INDEX idx_trips_fit_activity ON trips(fit_activity_key)
    WHERE fit_activity_key IS NOT NULL;

-- Fields the FIT activity filled on a trip that existed before it (JSON list
-- of trip columns, plus "trip_spots" when it linked the nearest spot, e.g.
-- ["lat", "lon"]). NULL for trips created from the FIT file. Everything else
-- on the trip came from its own source.
ALTER TABLE trips ADD COLUMN fit_filled TEXT
    CHECK (fit_filled IS NULL OR json_valid(fit_filled));

CREATE INDEX idx_gps_track_trip ON gps_track(trip_id, ts);

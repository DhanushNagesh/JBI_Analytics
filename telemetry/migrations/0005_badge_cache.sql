-- The two song badges read ~20k rows to work out, too many to redo whenever somebody opens the
-- README. The cron works them out every 30 minutes and keeps the answer here.
CREATE TABLE badge_cache (
  game   TEXT NOT NULL,
  metric TEXT NOT NULL,
  at     INTEGER NOT NULL,  -- when it was last tried
  body   TEXT,              -- Shields.io JSON, NULL until the first one works
  PRIMARY KEY (game, metric)
) WITHOUT ROWID;

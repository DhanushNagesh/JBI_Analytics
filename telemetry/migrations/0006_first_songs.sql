-- Each player's first song line. The first-song badge used to look for it in `events`, which took two
-- extra index rows for every song line. This takes two for every new player. cron.py fills it.
CREATE TABLE first_songs (
  game    TEXT NOT NULL,
  user_id INTEGER NOT NULL,
  at      INTEGER NOT NULL,
  event   TEXT NOT NULL,     -- song_result | song_left
  job_id  TEXT,
  PRIMARY KEY (game, user_id)
) WITHOUT ROWID;
CREATE INDEX first_songs_at ON first_songs(game, at);

-- The only thing in a stored round_start or round_end that `rounds` didn't have. Those two aren't
-- copied into `events` any more.
ALTER TABLE rounds ADD COLUMN joined INTEGER;

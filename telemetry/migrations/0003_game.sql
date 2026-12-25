-- Which game a row came from. Existing rows, and events with no `game`, belong to jan.
-- A constant default makes these metadata-only: no rows are rewritten.
ALTER TABLE servers  ADD COLUMN game TEXT NOT NULL DEFAULT 'jan';
ALTER TABLE sessions ADD COLUMN game TEXT NOT NULL DEFAULT 'jan';
ALTER TABLE rounds   ADD COLUMN game TEXT NOT NULL DEFAULT 'jan';
ALTER TABLE events   ADD COLUMN game TEXT NOT NULL DEFAULT 'jan';

-- ccu_minute stays jan-only. Rebuilding it with game in the key would rewrite ~130k rows,
-- which is over D1's free 100k rows-written/day and would block ingest for the day.
CREATE TABLE ccu_minute_game (
  game    TEXT NOT NULL,
  minute  INTEGER NOT NULL,
  ccu     INTEGER NOT NULL,
  servers INTEGER NOT NULL,
  PRIMARY KEY (game, minute)
) WITHOUT ROWID;

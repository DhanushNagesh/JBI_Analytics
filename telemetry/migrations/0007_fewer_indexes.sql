-- Only for the Worker that reads first_songs (0006): run it once that one is live and working. The Worker
-- before it needs the two events_song indexes, and without them its first-song badge reads millions of
-- rows. Before rolling back that far, run 0004 again.
DROP INDEX events_song_at;
DROP INDEX events_song_user;

-- Every presence moves last_seen, so an index on it is rewritten twice a minute for each server.
-- Few servers are open at once, so any index of the open ones will do.
DROP INDEX servers_open;
CREATE INDEX servers_open ON servers(job_id) WHERE closed_at IS NULL;
-- sessions_open already lists the open sessions.
DROP INDEX sessions_open_joined;

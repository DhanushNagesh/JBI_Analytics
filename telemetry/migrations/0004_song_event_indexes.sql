-- For the song badges. Without these they would read every stored event on each refresh, which
-- would pass D1's free 5M rows read a day. Both are partial, so only song lines cost a write.
CREATE INDEX events_song_at   ON events(at) WHERE event IN ('song_result', 'song_left');
CREATE INDEX events_song_user ON events(json_extract(body, '$.userId'), at) WHERE event IN ('song_result', 'song_left');

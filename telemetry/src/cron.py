from games import DEFAULT, GAMES

STALE_AFTER = 90
DAY = 86400


def minute_statements(now: int, retired=()) -> list:
    stale = now - STALE_AFTER
    return [
        ("UPDATE servers SET closed_at = last_seen WHERE closed_at IS NULL AND last_seen < ?", [stale]),
        # Any open session whose server is closed or was never seen (died before its first
        # presence). Closed at the server's last presence, the last moment it was known online.
        (
            # Left alone, SQLite picks sessions_joined, which reads every session ever, every minute.
            "UPDATE sessions INDEXED BY sessions_open SET"
            " left_at = MAX(joined_at, COALESCE((SELECT last_seen FROM servers s WHERE s.job_id = sessions.job_id), joined_at)),"
            " seconds = MAX(0, COALESCE((SELECT last_seen FROM servers s WHERE s.job_id = sessions.job_id), joined_at) - joined_at),"
            " end_reason = 'timeout'"
            " WHERE left_at IS NULL AND joined_at < ?"
            " AND NOT EXISTS (SELECT 1 FROM servers s WHERE s.job_id = sessions.job_id AND s.closed_at IS NULL)",
            [stale],
        ),
    ] + ([
        (
            "INSERT INTO ccu_minute (minute, ccu, servers)"
            " SELECT ?, COALESCE(SUM(json_array_length(players_json)), 0), COUNT(*)"
            " FROM servers WHERE closed_at IS NULL AND private = 0 AND studio = 0 AND game = ?"
            " ON CONFLICT(minute) DO UPDATE SET ccu = excluded.ccu, servers = excluded.servers",
            [now - now % 60, DEFAULT],
        ),
    ] if DEFAULT not in retired else []) + [
        (
            "INSERT INTO ccu_minute_game (game, minute, ccu, servers)"
            " SELECT ?1, ?2, COALESCE(SUM(json_array_length(players_json)), 0), COUNT(*)"
            " FROM servers WHERE closed_at IS NULL AND private = 0 AND studio = 0 AND game = ?1"
            " ON CONFLICT(game, minute) DO UPDATE SET ccu = excluded.ccu, servers = excluded.servers",
            [game, now - now % 60],
        )
        for game in GAMES if game != DEFAULT and game not in retired
    ]


def retention_statements(now: int, retired=()) -> list:
    """Deletes old rows, except those of retired games: nothing new replaces them."""
    keep = "".join(" AND game != ?" for _ in retired)
    stmts = [
        (f"DELETE FROM {table} WHERE {col} < ?{keep}", [now - days * DAY, *retired])
        for table, col, days in (
            ("sessions", "joined_at", 90), ("rounds", "started_at", 90),
            ("ccu_minute_game", "minute", 90), ("events", "at", 14),
        )
    ]
    if DEFAULT not in retired:
        stmts.append(("DELETE FROM ccu_minute WHERE minute < ?", [now - 90 * DAY]))
    # Kept for as long as the player has visits, or somebody coming back would count as new.
    stmts.append((
        "DELETE FROM first_songs WHERE at < ?"
        " AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.user_id = first_songs.user_id AND s.game = first_songs.game)",
        [now - 90 * DAY],
    ))
    return stmts + [("DELETE FROM servers WHERE closed_at < ?", [now - 7 * DAY])]


def statements_for(now: int, retired=()) -> list:
    stmts = minute_statements(now, retired)
    if now % DAY < 60:
        stmts += retention_statements(now, retired)
    return stmts

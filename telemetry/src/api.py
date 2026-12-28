"""Read API. Each handler takes a `db` with `async all(sql, params) -> list[dict]`."""

import json

from daytime import day_start
from games import DEFAULT, GAMES

STALE_AFTER = 120
# Sessions are assumed shorter than this, so range queries can use the joined_at index.
MAX_SESSION = 86400
BUCKETS = [(60, "<1"), (300, "1-5"), (900, "5-15"), (1800, "15-30"), (3600, "30-60"), (None, "60+")]


class Filters:
    def __init__(self, q: dict):
        self.game = q.get("game") or DEFAULT
        if self.game not in GAMES:
            raise ValueError("unknown game")
        self.private = q.get("private") == "1"
        self.studio = q.get("studio") == "1"
        v = q.get("version") or ""
        self.version = int(v) if v.isdigit() else None

    def clause(self, prefix=""):
        parts, params = [f"{prefix}game = ?"], [self.game]
        if not self.private:
            parts.append(f"{prefix}private = 0")
        if not self.studio:
            parts.append(f"{prefix}studio = 0")
        if self.version is not None:
            parts.append(f"{prefix}place_version = ?")
            params.append(self.version)
        return "".join(" AND " + p for p in parts), params


def time_range(q: dict, now: int):
    to = int(q["to"]) if q.get("to", "").isdigit() else now
    frm = int(q["from"]) if q.get("from", "").isdigit() else to - 86400
    if frm >= to:
        raise ValueError("from must be before to")
    return frm, min(to, now)


async def live(db, q, now):
    f = Filters(q)
    where, params = f.clause()
    rows = await db.all(
        "SELECT job_id, place_version, private, studio, max_players, first_seen, last_seen, players_json"
        " FROM servers WHERE closed_at IS NULL" + where + " ORDER BY first_seen",
        params,
    )
    states = {"lobby": 0, "hider": 0, "seeker": 0, "jailed": 0, "practice": 0, "afk": 0}
    servers, players = [], []
    for r in rows:
        ps = json.loads(r["players_json"] or "[]")
        for p in ps:
            st = p.get("st") or "lobby"
            states[st] = states.get(st, 0) + 1
            players.append({"userId": p.get("u"), "state": st, "since": p.get("t"), "jobId": r["job_id"]})
        servers.append({
            "jobId": r["job_id"], "players": len(ps), "maxPlayers": r["max_players"],
            "placeVersion": r["place_version"], "private": bool(r["private"]),
            "studio": bool(r["studio"]), "firstSeen": r["first_seen"], "lastSeen": r["last_seen"],
        })
    last = max((s["lastSeen"] for s in servers), default=None)
    return {
        "now": now, "ccu": len(players), "servers": servers, "players": players, "states": states,
        "lastData": last, "stale": last is not None and now - last > STALE_AFTER,
    }


async def summary(db, q, now):
    frm, to = time_range(q, now)
    where, fp = Filters(q).clause()
    overlap = "MAX(0, MIN(COALESCE(left_at, ?), ?) - MAX(joined_at, ?))"
    in_range = " WHERE joined_at < ? AND joined_at >= ? AND (left_at IS NULL OR left_at > ?)"
    totals = (await db.all(
        f"SELECT COALESCE(SUM({overlap}), 0) AS secs, COUNT(DISTINCT user_id) AS users,"
        " COUNT(*) AS sessions, SUM(left_at IS NULL) AS open FROM sessions" + in_range + where,
        [now, to, frm, to, frm - MAX_SESSION, frm] + fp,
    ))[0]

    # Length stats cover sessions that started in the range and have ended.
    closed = " WHERE joined_at >= ? AND joined_at < ? AND left_at IS NOT NULL" + where
    cp = [frm, to] + fp
    case = "CASE " + " ".join(
        f"WHEN seconds < {lim} THEN '{label}'" for lim, label in BUCKETS if lim
    ) + f" ELSE '{BUCKETS[-1][1]}' END"
    hist_rows = await db.all(f"SELECT {case} AS bucket, COUNT(*) AS n FROM sessions" + closed + " GROUP BY bucket", cp)
    stats = (await db.all(
        "SELECT COUNT(*) AS n, AVG(seconds) AS avg, SUM(afk_seconds) AS afk, SUM(seconds) AS total"
        " FROM sessions" + closed, cp,
    ))[0]
    median = None
    n = stats["n"] or 0
    if n:
        mid = await db.all(
            "SELECT seconds FROM sessions" + closed + " ORDER BY seconds LIMIT 2 OFFSET ?",
            cp + [(n - 1) // 2],
        )
        median = mid[0]["seconds"] if n % 2 else (mid[0]["seconds"] + mid[1]["seconds"]) / 2

    counts = {r["bucket"]: r["n"] for r in hist_rows}
    return {
        "from": frm, "to": to,
        "hours": round(totals["secs"] / 3600, 2),
        "uniquePlayers": totals["users"],
        "sessions": totals["sessions"],
        "openSessions": totals["open"] or 0,
        "closedSessions": n,
        "avgSeconds": round(stats["avg"]) if stats["avg"] is not None else None,
        "medianSeconds": median,
        "afkShare": (stats["afk"] or 0) / stats["total"] if stats["total"] else None,
        "histogram": [{"bucket": label, "n": counts.get(label, 0)} for _, label in BUCKETS],
    }


async def ccu(db, q, now):
    frm, to = time_range(q, now)
    step = int(q["step"]) if q.get("step", "").isdigit() else 60
    step = max(60, step - step % 60)
    game = Filters(q).game
    table, gw, gp = ("ccu_minute", "", []) if game == DEFAULT else ("ccu_minute_game", "game = ? AND ", [game])
    sql = (
        "SELECT (minute - minute % ?) AS t, MAX(ccu) AS ccu, MAX(servers) AS servers"
        f" FROM {table} WHERE {gw}minute >= ? AND minute < ? GROUP BY t ORDER BY t"
    )
    series = await db.all(sql, [step] + gp + [frm, to])
    # Same window a day earlier, shifted forward so it lines up on the chart.
    prev = await db.all(sql, [step] + gp + [frm - 86400, to - 86400])
    for r in prev:
        r["t"] += 86400
    return {"from": frm, "to": to, "step": step, "series": series, "previous": prev}


async def playtime(db, q, now):
    """Running average session length. Each point averages every session that started in the
    range and had ended by then, so the last point equals summary's avgSeconds."""
    frm, to = time_range(q, now)
    where, fp = Filters(q).clause()
    step = int(q["step"]) if q.get("step", "").isdigit() else 60
    step = max(60, step - step % 60)
    rows = await db.all(
        "SELECT left_at - left_at % ? AS t, SUM(seconds) AS secs, COUNT(*) AS n FROM sessions"
        " WHERE joined_at >= ? AND joined_at < ? AND left_at IS NOT NULL" + where + " GROUP BY t ORDER BY t",
        [step, frm, to] + fp,
    )
    series, secs, n = [], 0, 0
    for r in rows:
        secs, n = secs + (r["secs"] or 0), n + r["n"]
        series.append({"t": r["t"], "avgSeconds": round(secs / n), "sessions": n})
    return {"from": frm, "to": to, "step": step, "series": series}


async def top(db, q, now):
    frm, to = time_range(q, now)
    where, fp = Filters(q).clause()
    limit = min(int(q["limit"]), 200) if q.get("limit", "").isdigit() else 25
    rows = await db.all(
        "SELECT user_id AS userId, SUM(MAX(0, MIN(COALESCE(left_at, ?), ?) - MAX(joined_at, ?))) AS seconds,"
        " COUNT(*) AS sessions, COALESCE(SUM(rounds), 0) AS rounds FROM sessions"
        " WHERE joined_at < ? AND joined_at >= ? AND (left_at IS NULL OR left_at > ?)" + where +
        " GROUP BY user_id ORDER BY seconds DESC LIMIT ?",
        [now, to, frm, to, frm - MAX_SESSION, frm] + fp + [limit],
    )
    return {"from": frm, "to": to, "players": rows}


async def rounds(db, q, now):
    frm, to = time_range(q, now)
    where, fp = Filters(q).clause()
    base = " FROM rounds WHERE started_at >= ? AND started_at < ?" + where
    p = [frm, to] + fp
    per_hour = await db.all("SELECT (started_at / 3600) * 3600 AS t, COUNT(*) AS n" + base + " GROUP BY t ORDER BY t", p)
    reasons = await db.all("SELECT COALESCE(end_reason, 'unfinished') AS reason, COUNT(*) AS n" + base + " GROUP BY reason ORDER BY n DESC", p)
    winners = await db.all("SELECT winning_role AS role, COUNT(*) AS n" + base + " AND winning_role IS NOT NULL GROUP BY role ORDER BY n DESC", p)
    maps = await db.all("SELECT map, COUNT(*) AS n" + base + " AND map IS NOT NULL GROUP BY map ORDER BY n DESC LIMIT 20", p)
    return {"from": frm, "to": to, "maps": maps, "perHour": per_hour, "endReasons": reasons, "winningRoles": winners}


def new_first_songs(game):
    """Copies the first song line of each new player into first_songs. Starts an hour before the newest
    one there, for lines that came late, so it also catches up by itself after an outage."""
    return (
        "INSERT INTO first_songs (game, user_id, at, event, job_id)"
        " SELECT game, json_extract(body, '$.userId'), at, event, job_id FROM events"
        " WHERE event IN ('song_result', 'song_left') AND game = ?1 AND json_extract(body, '$.userId') IS NOT NULL"
        " AND at >= COALESCE((SELECT MAX(at) FROM first_songs WHERE game = ?1), 0) - 3600"
        " ORDER BY at, id"
        " ON CONFLICT(game, user_id) DO UPDATE SET at = excluded.at, event = excluded.event, job_id = excluded.job_id"
        " WHERE excluded.at < first_songs.at",
        [game],
    )


async def first_songs(db, game, frm, to):
    """New players whose first song ended in the range, and how many of them finished it.
    Somebody still in their first song has no line yet, so they count once it ends."""
    return (await db.all(
        "SELECT COUNT(*) AS players, COALESCE(SUM(f.event = 'song_result'), 0) AS finished FROM first_songs f"
        " WHERE f.game = ? AND f.at >= ? AND f.at <= ?"
        " AND NOT EXISTS (SELECT 1 FROM servers v WHERE v.job_id = f.job_id AND (v.private = 1 OR v.studio = 1))",
        [game, frm, to],
    ))[0]


async def songs_per_visit(db, game, frm, to):
    """Songs finished in each public visit that started in the range and has ended. Visits closed
    by a timeout are left out: their server was lost, and may have taken song lines with it."""
    visit = ("s.joined_at >= ?1 AND s.joined_at < ?2 AND s.game = ?3"
             " AND s.private = 0 AND s.studio = 0 AND s.left_at IS NOT NULL AND s.rounds IS NOT NULL")
    return (await db.all(
        f"SELECT (SELECT COUNT(*) FROM sessions s WHERE {visit}) AS visits,"
        # CROSS JOIN makes SQLite start from the song lines and look up each one's visit.
        " (SELECT COUNT(*) FROM events e CROSS JOIN sessions s WHERE e.event = 'song_result' AND e.game = ?3"
        "  AND e.at >= ?1 AND s.user_id = json_extract(e.body, '$.userId')"
        f"  AND s.joined_at <= e.at AND s.left_at + 6 >= e.at AND {visit}) AS songs",  # lines can be a few seconds late
        [frm, to, game],
    ))[0]


def delete_user_statements(user_id: int) -> list:
    return [
        ("DELETE FROM sessions WHERE user_id = ?", [user_id]),
        ("DELETE FROM first_songs WHERE user_id = ?", [user_id]),
        ("DELETE FROM events WHERE json_extract(body, '$.userId') = ?", [user_id]),
    ]


def _duration(secs):
    m, s = divmod(round(secs), 60)
    return f"{m}m {s:02d}s"


async def badge(db, metric, now, game=DEFAULT):
    """Shields.io endpoint JSON for the README. Public, so it only exposes aggregate numbers."""
    if metric == "ccu":
        return {"schemaVersion": 1, "label": "playing now", "color": "2a78d6",
                "message": str((await live(db, {"game": game}, now))["ccu"])}
    if metric == "players":
        s = await summary(db, {"game": game, "from": str(day_start(now)), "to": str(now)}, now)
        return {"schemaVersion": 1, "label": "players today (PT)", "color": "2a78d6",
                "message": f"{s['uniquePlayers']:,}"}
    if metric in ("playtime", "median"):
        # Sessions that started since midnight Pacific and have ended, same as the dashboard's average and median.
        s = await summary(db, {"game": game, "from": str(day_start(now)), "to": str(now)}, now)
        name, secs = ("avg", s["avgSeconds"]) if metric == "playtime" else ("median", s["medianSeconds"])
        msg = _duration(secs) if secs is not None else "no sessions yet"
        return {"schemaVersion": 1, "label": f"{name} session today (PT)", "color": "2a78d6", "message": msg}
    if metric == "first-song":
        r = await first_songs(db, game, day_start(now), now)
        msg = f"{100 * r['finished'] / r['players']:.0f}% of {r['players']:,} new players" if r["players"] else "no songs yet"
        return {"schemaVersion": 1, "label": "finished their first song today (PT)", "color": "2a78d6", "message": msg}
    if metric == "songs":
        r = await songs_per_visit(db, game, day_start(now), now)
        msg = f"{r['songs'] / r['visits']:.1f} ({r['visits']:,} visits)" if r["visits"] else "no visits yet"
        return {"schemaVersion": 1, "label": "songs finished per visit today (PT)", "color": "2a78d6", "message": msg}
    raise KeyError(metric)


STORED_BADGES = ("first-song", "songs")
REFRESH = 1800


async def refresh_badges(db, now, game):
    """Called by the cron every minute. Works out each stored badge when it is 30 minutes old,
    or left over from yesterday."""
    rows = await db.all("SELECT metric, at FROM badge_cache WHERE game = ?", [game])
    tried = {r["metric"]: r["at"] for r in rows}
    for metric in STORED_BADGES:
        at = tried.get(metric, 0)
        if now - at < REFRESH and at >= day_start(now):
            continue
        # Noted before the work, so one that keeps failing costs a try every 30 minutes, not every minute.
        await db.batch([(
            "INSERT INTO badge_cache (game, metric, at) VALUES (?, ?, ?)"
            " ON CONFLICT(game, metric) DO UPDATE SET at = excluded.at", [game, metric, now],
        )])
        if metric == "first-song":
            await db.batch([new_first_songs(game)])
        body = json.dumps(await badge(db, metric, now, game))
        await db.batch([("UPDATE badge_cache SET body = ? WHERE game = ? AND metric = ?", [body, game, metric])])


async def stored_badge(db, metric, game):
    rows = await db.all("SELECT body FROM badge_cache WHERE game = ? AND metric = ?", [game, metric])
    if rows and rows[0]["body"]:
        return json.loads(rows[0]["body"])
    return {"schemaVersion": 1, "label": metric, "color": "9f9f9f", "message": "not counted yet"}

"""Runs the Worker's SQL against sqlite3 with the real migration. D1 is SQLite, so the
statements behave the same; only the binding layer in entry.py is not covered here."""

import asyncio
import json
import pathlib
import sqlite3
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import api  # noqa: E402
import cron  # noqa: E402
import daytime  # noqa: E402
import ingest  # noqa: E402

T0 = 1_790_000_000
JOB = "job-a"


def d1_params(params):
    # D1 receives numbers from JS, so integers arrive bound as REAL. Mirror that here or
    # integer-division bugs pass locally and fail on D1.
    return [float(p) if isinstance(p, int) and not isinstance(p, bool) else p for p in params]


class DB:
    def __init__(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        for m in sorted((ROOT / "migrations").glob("*.sql")):
            self.c.executescript(m.read_text())

    def run(self, stmts):
        with self.c:
            for sql, params in stmts:
                self.c.execute(sql, d1_params(params))

    async def all(self, sql, params=()):
        return [dict(r) for r in self.c.execute(sql, d1_params(params))]

    async def batch(self, stmts):
        self.run(stmts)

    def rows(self, sql, params=()):
        return [dict(r) for r in self.c.execute(sql, params)]

    def counts(self):
        return {t: self.c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("servers", "sessions", "ccu_minute", "rounds", "events")}


def env(event, at, **kw):
    return {"event": event, "level": "INFO", "jobId": JOB, "placeVersion": 42, "at": at,
            "uptime": at - T0, **kw}


def start(uid, sid, at):
    return env("session_start", at, userId=uid, sessionId=sid, joinedAt=at,
               accountAgeDays=400, followed=False, private=False, studio=False)


def end(uid, sid, joined, left, reason="left"):
    return env("session_end", left, userId=uid, sessionId=sid, joinedAt=joined, leftAt=left,
               seconds=left - joined, afkSeconds=10, practiceSeconds=5, roundSeconds=100,
               rounds=2, reason=reason)


def pres(at, players):
    return env("presence", at, maxPlayers=11, private=False, studio=False,
               players=[{"u": u, "s": s, "t": t, "st": st} for u, s, t, st in players])


def ingest_batch(db, events, now):
    stmts, skipped = ingest.statements_for(events, now, {"shot"})
    db.run(stmts)
    return skipped


def q(**kw):
    return {k: str(v) for k, v in kw.items()}


def test_parse_batch_rejects_bad_bodies():
    with pytest.raises(ingest.BadRequest):
        ingest.parse_batch(b'{"event":"x"}')
    with pytest.raises(ingest.BadRequest):
        ingest.parse_batch(b"not json")
    with pytest.raises(ingest.BadRequest):
        ingest.parse_batch(b"[" + b",".join([b"{}"] * 501) + b"]")
    with pytest.raises(ingest.BadRequest):
        ingest.parse_batch(b" " * (256 * 1024 + 1))
    assert ingest.parse_batch(b"[]") == []


def test_replayed_batch_changes_nothing():
    db = DB()
    batch = [start(1, "s1", T0), pres(T0 + 30, [(1, "s1", T0, "lobby")]),
             env("round_start", T0 + 40, roundId="r1", map="Mall", players=1, hiders=0),
             env("hider_tagged", T0 + 50, level="WARN", roundId="r1", userId=1),
             env("shot", T0 + 51), end(1, "s1", T0, T0 + 60)]
    ingest_batch(db, batch, T0 + 61)
    first = (db.counts(), db.rows("SELECT * FROM sessions"), db.rows("SELECT * FROM servers"))
    ingest_batch(db, batch, T0 + 62)
    assert (db.counts(), db.rows("SELECT * FROM sessions")) == first[:2]
    assert db.rows("SELECT received_at FROM servers")[0]["received_at"] == T0 + 61
    assert db.counts()["events"] == 1  # hider_tagged; round_start goes in rounds, shot is dropped


def test_malformed_events_are_skipped_not_fatal():
    db = DB()
    skipped = ingest_batch(db, [{"nope": 1}, "str", env("session_start", T0), start(1, "s1", T0)], T0)
    assert skipped == 3
    assert db.counts()["sessions"] == 1


def test_presence_heals_lost_start_and_end():
    db = DB()
    ingest_batch(db, [pres(T0 + 30, [(1, "s1", T0, "lobby"), (2, "s2", T0 + 5, "hider")])], T0 + 31)
    assert db.counts()["sessions"] == 2
    # s2's session_end is lost; the next snapshot no longer lists it.
    ingest_batch(db, [pres(T0 + 60, [(1, "s1", T0, "seeker")])], T0 + 61)
    s2 = db.rows("SELECT * FROM sessions WHERE session_id = 's2'")[0]
    assert (s2["left_at"], s2["seconds"], s2["end_reason"]) == (T0 + 30, 25, "timeout")
    assert db.rows("SELECT left_at FROM sessions WHERE session_id = 's1'")[0]["left_at"] is None


def test_session_end_alone_creates_complete_row():
    db = DB()
    ingest_batch(db, [end(7, "s7", T0, T0 + 1800)], T0 + 1800)
    r = db.rows("SELECT * FROM sessions")[0]
    assert (r["user_id"], r["seconds"], r["rounds"], r["end_reason"]) == (7, 1800, 2, "left")


def test_server_close_closes_open_sessions():
    db = DB()
    ingest_batch(db, [start(1, "s1", T0), start(2, "s2", T0 + 10), end(2, "s2", T0 + 10, T0 + 20),
                      pres(T0 + 30, [(1, "s1", T0, "lobby")]), env("server_close", T0 + 45)], T0 + 46)
    rows = {r["session_id"]: r for r in db.rows("SELECT * FROM sessions")}
    assert (rows["s1"]["end_reason"], rows["s1"]["seconds"]) == ("shutdown", 45)
    assert rows["s2"]["end_reason"] == "left"
    assert db.rows("SELECT closed_at FROM servers")[0]["closed_at"] == T0 + 45


def test_cron_times_out_silent_server_and_presence_reopens_it():
    db = DB()
    ingest_batch(db, [start(1, "s1", T0), pres(T0 + 30, [(1, "s1", T0, "lobby")])], T0 + 31)
    db.run(cron.statements_for(T0 + 100))  # 70 s of silence: not stale yet
    assert db.rows("SELECT left_at FROM sessions")[0]["left_at"] is None
    db.run(cron.statements_for(T0 + 121))
    s = db.rows("SELECT * FROM sessions")[0]
    assert (s["left_at"], s["seconds"], s["end_reason"]) == (T0 + 30, 30, "timeout")
    assert db.rows("SELECT closed_at FROM servers")[0]["closed_at"] == T0 + 30
    # Ingest was only down, the server is alive: the next presence reopens both.
    ingest_batch(db, [pres(T0 + 210, [(1, "s1", T0, "hider")])], T0 + 211)
    s = db.rows("SELECT * FROM sessions")[0]
    assert (s["left_at"], s["end_reason"]) == (None, None)
    assert db.rows("SELECT closed_at FROM servers")[0]["closed_at"] is None


def test_cron_closes_session_whose_server_never_sent_presence():
    db = DB()
    ingest_batch(db, [start(1, "s1", T0)], T0)
    db.run(cron.statements_for(T0 + 200))
    s = db.rows("SELECT * FROM sessions")[0]
    assert (s["seconds"], s["end_reason"]) == (0, "timeout")


def test_ccu_minute_counts_public_non_studio_only():
    db = DB()
    now = T0 - T0 % 60 + 30
    ingest_batch(db, [pres(now, [(1, "a", now, "lobby"), (2, "b", now, "afk")]),
                      {**pres(now, [(3, "c", now, "lobby")]), "jobId": "priv", "private": True},
                      {**pres(now, [(4, "d", now, "lobby")]), "jobId": "", "studio": True}], now)
    db.run(cron.statements_for(now + 5))
    assert db.rows("SELECT ccu, servers FROM ccu_minute") == [{"ccu": 2, "servers": 1}]
    db.run(cron.statements_for(now + 6))  # same minute again: replaced, not duplicated
    assert db.counts()["ccu_minute"] == 1


def test_retention_runs_at_utc_midnight_only():
    assert len(cron.statements_for(T0 - T0 % 86400 + 30)) == 11
    assert len(cron.statements_for(T0 - T0 % 86400 + 90)) == 4


def test_live_and_summary():
    db = DB()
    day = T0 - T0 % 86400
    ingest_batch(db, [
        start(1, "s1", day - 600), end(1, "s1", day - 600, day + 600),       # crosses midnight
        start(2, "s2", day + 1000), end(2, "s2", day + 1000, day + 1030),    # 30 s
        start(2, "s3", day + 2000),                                          # still open
        pres(day + 2100, [(2, "s3", day + 2000, "hider")]),
        {**start(9, "p1", day + 100), "jobId": "priv", "private": True},
    ], day + 2100)
    now = day + 2400
    live = asyncio.run(api.live(db, {}, now))
    assert (live["ccu"], live["states"]["hider"], live["stale"]) == (1, 1, True)

    s = asyncio.run(api.summary(db, q(**{"from": day, "to": now}), now))
    # s1: 600 s after midnight, s2: 30 s, s3: open for 400 s
    assert s["hours"] == round(1030 / 3600, 2)
    assert (s["uniquePlayers"], s["sessions"], s["openSessions"], s["closedSessions"]) == (2, 3, 1, 1)
    assert s["medianSeconds"] == 30
    assert {h["bucket"]: h["n"] for h in s["histogram"]}["<1"] == 1

    s_priv = asyncio.run(api.summary(db, q(**{"from": day, "to": now, "private": 1}), now))
    assert s_priv["uniquePlayers"] == 3

    top = asyncio.run(api.top(db, q(**{"from": day, "to": now}), now))
    assert [(p["userId"], p["seconds"]) for p in top["players"]] == [(1, 600), (2, 430)]


def test_badges():
    db = DB()
    day = daytime.day_start(T0)
    empty = asyncio.run(api.badge(db, "playtime", day + 60))
    assert empty["message"] == "no sessions yet"
    assert asyncio.run(api.badge(db, "median", day + 60))["message"] == "no sessions yet"
    ingest_batch(db, [
        start(1, "s1", day + 100), end(1, "s1", day + 100, day + 700),     # 10 min
        start(2, "s2", day + 200), end(2, "s2", day + 200, day + 290),     # 90 s
        start(3, "s3", day + 300),
        pres(day + 400, [(3, "s3", day + 300, "seeker")]),
    ], day + 400)
    assert asyncio.run(api.badge(db, "ccu", day + 450))["message"] == "1"
    assert asyncio.run(api.badge(db, "playtime", day + 800))["message"] == "5m 45s"
    ingest_batch(db, [end(2, "s4", day + 100, day + 130)], day + 400)  # 30 s, 90 s, 10 min
    med = asyncio.run(api.badge(db, "median", day + 800))
    assert (med["label"], med["message"]) == ("median session today (PT)", "1m 30s")
    ingest_batch(db, [start(1, "again", day + 900), {**start(8, "b8", day + 900), "game": "band", "jobId": "job-b"}], day + 900)
    assert asyncio.run(api.badge(db, "players", day + 950))["message"] == "3"  # player 1 counts once
    assert asyncio.run(api.badge(db, "players", day + 950, "band"))["message"] == "1"
    assert asyncio.run(api.badge(db, "players", day + 86400 + 90000))["message"] == "0"
    with pytest.raises(KeyError):
        asyncio.run(api.badge(db, "revenue", day))


def test_ccu_series_and_previous_day():
    db = DB()
    m = T0 - T0 % 3600
    db.run([("INSERT INTO ccu_minute VALUES (?, ?, 1)", [m + i * 60, i]) for i in range(10)] +
           [("INSERT INTO ccu_minute VALUES (?, 7, 1)", [m - 86400])])
    r = asyncio.run(api.ccu(db, q(**{"from": m, "to": m + 600, "step": 300}), m + 600))
    assert [x["ccu"] for x in r["series"]] == [4, 9]
    assert r["previous"] == [{"t": m, "ccu": 7, "servers": 1}]


def test_rounds_and_delete_user():
    db = DB()
    ingest_batch(db, [pres(T0, [(1, "s1", T0, "lobby")]),
                      env("round_start", T0 + 10, roundId="r1", map="Mall"),
                      env("round_end", T0 + 200, roundId="r1", reason="all_tagged", winningRole="seeker", joined=3),
                      env("round_end", T0 + 400, roundId="r2", reason="timer", winningRole="hider", duration=180),
                      env("error_thing", T0 + 5, level="ERROR", userId=1), start(1, "s1", T0)], T0 + 400)
    r = asyncio.run(api.rounds(db, q(**{"from": T0 - 3600, "to": T0 + 3600}), T0 + 400))
    assert sum(x["n"] for x in r["perHour"]) == 2
    assert {x["role"] for x in r["winningRoles"]} == {"seeker", "hider"}
    assert db.rows("SELECT started_at FROM rounds WHERE round_id = 'job-a:r2'")[0]["started_at"] == T0 + 220
    assert [r["joined"] for r in db.rows("SELECT joined FROM rounds ORDER BY round_id")] == [3, None]

    db.run(api.delete_user_statements(1))
    assert db.counts()["sessions"] == 0
    assert all(json.loads(e["body"]).get("userId") != 1 for e in db.rows("SELECT body FROM events"))


def test_round_ids_are_per_server():
    db = DB()
    ingest_batch(db, [env("round_start", T0, roundId=1, map="Mall"),
                      {**env("round_start", T0 + 5, roundId=1, map="Pagoda"), "jobId": "job-b"},
                      env("round_end", T0 + 100, roundId=1, reason="pot filled", winningRole="Hider", seconds=99.6)], T0 + 100)
    rows = {r["round_id"]: r for r in db.rows("SELECT * FROM rounds")}
    assert set(rows) == {"job-a:1", "job-b:1"}
    assert (rows["job-a:1"]["map"], rows["job-a:1"]["winning_role"], rows["job-a:1"]["started_at"]) == ("Mall", "Hider", T0)
    assert rows["job-b:1"]["ended_at"] is None


def test_games_do_not_mix():
    db = DB()
    m = T0 - T0 % 60
    band = {"game": "band", "jobId": "job-b"}
    ingest_batch(db, [
        start(1, "s1", m), pres(m + 10, [(1, "s1", m, "hider")]), env("round_start", m + 5, roundId=1, map="Mall"),
        {**start(1, "b1", m), **band}, {**start(2, "b2", m), **band},
        {**pres(m + 10, [(1, "b1", m, "playing"), (2, "b2", m, "lobby"), (3, "b3", m, "afk")]), **band},
        {**env("round_start", m + 5, roundId=1, map="Ode to Joy", players=1), **band},
        {**env("round_end", m + 20, roundId=1, reason="finished", winningRole="A"), **band},
        {**env("song_result", m + 20, roundId=1, userId=1, score=91), **band},
        {**end(2, "b2", m, m + 25), **band},
    ], m + 26)
    db.run(cron.statements_for(m + 30))
    now, rng = m + 60, {"from": m - 60, "to": m + 60}

    def call(fn, **kw):
        return asyncio.run(fn(db, q(**rng, **kw), now))

    assert call(api.live)["ccu"] == 1
    assert call(api.live, game="band")["states"]["playing"] == 1
    assert call(api.summary)["sessions"] == 1
    assert call(api.summary, game="band")["sessions"] == 3  # b3 healed from presence
    assert [p["userId"] for p in call(api.top)["players"]] == [1]
    assert call(api.rounds)["maps"] == [{"map": "Mall", "n": 1}]
    r = call(api.rounds, game="band")
    assert (r["maps"], r["winningRoles"]) == ([{"map": "Ode to Joy", "n": 1}], [{"role": "A", "n": 1}])
    assert [x["ccu"] for x in call(api.ccu)["series"]] == [1]
    assert [x["ccu"] for x in call(api.ccu, game="band")["series"]] == [3]
    assert asyncio.run(api.badge(db, "ccu", now))["message"] == "1"
    assert {e["event"]: e["game"] for e in db.rows("SELECT * FROM events WHERE job_id = 'job-b'")}["song_result"] == "band"
    with pytest.raises(ValueError):
        call(api.live, game="nope")


def test_unknown_game_is_skipped():
    db = DB()
    assert ingest_batch(db, [{**start(1, "s1", T0), "game": "nope"}, {**start(2, "s2", T0), "game": ["x"]}], T0) == 2
    assert db.counts()["sessions"] == 0


def test_studio_sessions_of_two_games_do_not_close_each_other():
    db = DB()
    ingest_batch(db, [{**start(1, "s1", T0), "jobId": ""}, {**pres(T0 + 5, [(1, "s1", T0, "lobby")]), "jobId": ""},
                      {**pres(T0 + 10, [(1, "b1", T0, "lobby")]), "jobId": "", "game": "band"}], T0 + 10)
    assert db.rows("SELECT COUNT(*) AS n FROM sessions WHERE left_at IS NULL") == [{"n": 2}]


def test_migration_keeps_existing_rows_as_jan():
    c = sqlite3.connect(":memory:")
    ms = sorted((ROOT / "migrations").glob("*.sql"))
    for m in ms[:2]:
        c.executescript(m.read_text())
    c.execute("INSERT INTO sessions (session_id, user_id, job_id, joined_at) VALUES ('old', 1, 'j', 1)")
    for m in ms[2:]:
        c.executescript(m.read_text())
    assert c.execute("SELECT game FROM sessions").fetchall() == [("jan",)]


def test_running_average_ends_at_the_summary_average():
    db = DB()
    m = T0 - T0 % 3600
    ingest_batch(db, [end(1, "a", m, m + 100), end(2, "b", m, m + 400), end(3, "c", m + 10, m + 1000),
                      start(4, "open", m + 20), {**end(5, "x", m, m + 50), "game": "band"}], m + 1000)
    rng = q(**{"from": m, "to": m + 3600, "step": 300})
    r = asyncio.run(api.playtime(db, rng, m + 3600))
    assert r["series"] == [{"t": m, "avgSeconds": 100, "sessions": 1}, {"t": m + 300, "avgSeconds": 250, "sessions": 2},
                           {"t": m + 900, "avgSeconds": 497, "sessions": 3}]
    assert asyncio.run(api.summary(db, rng, m + 3600))["avgSeconds"] == 497


def test_retired_game_is_dropped_but_its_history_is_kept():
    db = DB()
    old = T0 - T0 % 86400 - 200 * 86400
    band = {"game": "band", "jobId": "job-b"}
    ingest_batch(db, [start(1, "s1", old), env("note", old), {**start(2, "b1", old), **band}, {**env("note", old + 1), **band}], old)
    db.run([("INSERT INTO ccu_minute VALUES (?, 7, 1)", [old])])
    retired = ("jan",)
    now = T0 - T0 % 86400 + 30
    stmts, skipped = ingest.statements_for([start(3, "s3", now), {**start(4, "b4", now), **band}], now, set(), retired)
    assert skipped == 0
    db.run(stmts)
    db.run(cron.statements_for(now, retired))
    assert {r["session_id"] for r in db.rows("SELECT session_id FROM sessions")} == {"s1", "b4"}
    assert [r["game"] for r in db.rows("SELECT game FROM events")] == ["jan"]
    assert db.rows("SELECT ccu FROM ccu_minute") == [{"ccu": 7}]
    assert db.counts()["ccu_minute"] == 1 and len(db.rows("SELECT * FROM ccu_minute_game")) == 1


def test_day_starts_at_pacific_midnight_all_year():
    la = ZoneInfo("America/Los_Angeles")
    start = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    for t in range(start, start + 4 * 366 * 86400, 1800):
        local = datetime.fromtimestamp(t, la)
        assert daytime.day_start(t) == int(local.replace(hour=0, minute=0, second=0, fold=0).timestamp()), local


def test_retention_query_uses_pacific_days():
    db = DB()
    la = ZoneInfo("America/Los_Angeles")
    band = {"game": "band"}

    def at(*a):
        return int(datetime(*a, tzinfo=la).timestamp())

    for i, (uid, t) in enumerate([
        (1, at(2026, 12, 25, 15)), (1, at(2026, 12, 25, 23)),  # both sides of UTC midnight, one Pacific day
        (2, at(2026, 12, 25, 23)), (2, at(2026, 12, 26, 1)),   # back the next Pacific day
        (3, at(2027, 7, 1, 23, 30)), (3, at(2027, 7, 2, 0, 30)),  # summer time
    ]):
        ingest_batch(db, [{**start(uid, f"r{i}", t), **band}], t)
    rows = db.rows((ROOT / "queries/retention.sql").read_text())
    assert [(r["cohort_day"], r["new_players"], r["d1_pct"]) for r in rows] == [("2026-12-25", 2, 50.0), ("2027-07-01", 1, 100.0)]


def song(event, uid, at, job="job-b", **kw):
    return {**env(event, at, userId=uid, song="Ode to Joy", **kw), "game": "band", "jobId": job}


def test_first_song_badge():
    db = DB()
    day = daytime.day_start(T0)
    band = {"game": "band", "jobId": "job-b"}

    def ask(now):
        db.run([api.new_first_songs("band")])
        return asyncio.run(api.badge(db, "first-song", now, "band"))["message"]

    assert ask(day + 60) == "no songs yet"
    ingest_batch(db, [
        song("song_result", 1, day - 500), song("song_left", 1, day + 100),   # not new today
        song("song_result", 2, day + 100), song("song_left", 2, day + 300),   # first one finished
        song("song_left", 3, day + 100), song("song_result", 3, day + 300),   # first one not finished
        song("song_result", 4, day + 100), song("song_left", 4, day + 100),   # same second: the first line wins
        {**start(5, "s5", day + 50), **band},                                 # still in the first song
        {**pres(day + 90, [(6, "p6", day + 50, "playing")]), "game": "band", "jobId": "priv", "private": True},
        song("song_result", 6, day + 100, job="priv"),
    ], day + 400)
    assert ask(day + 500) == "67% of 3 new players"
    ingest_batch(db, [song("song_left", 2, day + 90)], day + 600)  # an earlier line that came late
    assert ask(day + 700) == "33% of 3 new players"
    db.run([("DELETE FROM events", [])])  # song lines are deleted after two weeks, but 1 still isn't new
    ingest_batch(db, [song("song_result", 1, day + 900)], day + 900)
    assert ask(day + 900) == "33% of 3 new players"
    assert asyncio.run(api.badge(db, "first-song", day + 500, "jan"))["message"] == "no songs yet"


def test_songs_per_visit_badge():
    db = DB()
    day = daytime.day_start(T0)
    band = {"game": "band", "jobId": "job-b"}
    ask = lambda now: asyncio.run(api.badge(db, "songs", now, "band"))["message"]
    assert ask(day + 60) == "no visits yet"
    ingest_batch(db, [
        {**end(1, "a", day + 10, day + 400), **band}, song("song_result", 1, day + 100), song("song_result", 1, day + 300),
        song("song_left", 1, day + 400),
        {**end(1, "b", day + 1000, day + 1300), **band}, song("song_result", 1, day + 1302),  # line came late
        {**end(2, "c", day + 10, day + 40), **band},                                          # none
        {**start(3, "open", day + 10), **band}, song("song_result", 3, day + 200),            # still playing
        {**end(4, "y", day - 900, day + 100), **band}, song("song_result", 4, day + 50),      # began yesterday
        {**start(6, "lost", day + 10), "game": "band", "jobId": "job-c"},                     # its server was lost
        end(5, "jan", day + 10, day + 400),
    ], day + 1400)
    db.run(cron.statements_for(day + 1500))
    assert db.rows("SELECT end_reason FROM sessions WHERE session_id = 'lost'") == [{"end_reason": "timeout"}]
    assert ask(day + 1500) == "1.0 (3 visits)"


def test_first_songs_go_when_the_players_visits_do():
    db = DB()
    now = T0 - T0 % 86400 + 30
    old, band = now - 100 * 86400, {"game": "band", "jobId": "job-b"}
    ingest_batch(db, [song("song_result", 1, old), song("song_result", 2, old), {**end(1, "a", old, old + 60), **band},
                      {**end(2, "b", old, old + 60), **band}, {**end(2, "c", now - 86400, now - 86000), **band}], now)
    db.run([api.new_first_songs("band")])
    db.run(cron.statements_for(now))
    assert db.rows("SELECT user_id FROM first_songs") == [{"user_id": 2}]


def test_song_badges_use_their_indexes():
    db = DB()
    plans = []

    class Explain:
        async def all(self, sql, params=()):
            plans.append(" | ".join(r["detail"] for r in await db.all("EXPLAIN QUERY PLAN " + sql, params)))
            return [{"players": 0, "finished": 0, "visits": 0, "songs": 0}]

    asyncio.run(api.first_songs(Explain(), "band", T0, T0 + 1))
    asyncio.run(api.songs_per_visit(Explain(), "band", T0, T0 + 1))
    asyncio.run(Explain().all(*api.new_first_songs("band")))
    assert "first_songs_at" in plans[0]
    assert "events_at" in plans[1] and "sessions_user" in plans[1] and "sessions_joined" in plans[1]
    assert "SEARCH events USING INDEX" in plans[2]
    assert not any("SCAN" in p.replace("SCAN CONSTANT ROW", "") for p in plans), plans


def test_cron_only_looks_at_open_rows():
    # On 2026-12-28 this read every session, every minute, and used up D1's 5M rows read a day. Nothing
    # was saved for hours. "SEARCH" in a plan isn't enough: joined_at < ? matches nearly every row.
    db = DB()
    for sql, params in cron.minute_statements(T0):
        plan = [r["detail"] for r in db.rows("EXPLAIN QUERY PLAN " + sql, d1_params(params))]
        reads = [d for d in plan if d.startswith(("SCAN", "SEARCH")) and "autoindex" not in d]
        assert reads and all("_open" in d for d in reads), plan


def test_song_badges_are_worked_out_every_half_hour(monkeypatch):
    db = DB()
    day = daytime.day_start(T0)
    runs, real = [], api.badge

    async def counted(db, metric, now, game):
        runs.append((metric, now - day))
        if now == day + 7200:
            raise RuntimeError
        return await real(db, metric, now, game)

    monkeypatch.setattr(api, "badge", counted)
    show = lambda: asyncio.run(api.stored_badge(db, "first-song", "band"))["message"]
    tick = lambda now: asyncio.run(api.refresh_badges(db, now, "band"))
    assert show() == "not counted yet"
    ingest_batch(db, [song("song_result", 1, day + 100)], day + 200)
    for now in range(day + 600, day + 600 + 1800, 60):
        tick(now)
    assert runs == [("first-song", 600), ("songs", 600)]
    assert show() == "100% of 1 new players"
    ingest_batch(db, [song("song_left", 2, day + 700)], day + 800)
    tick(day + 2400)
    assert (len(runs), show()) == (4, "50% of 2 new players")
    with pytest.raises(RuntimeError):
        tick(day + 7200)
    tick(day + 7260)  # the one that failed waits its half hour, the other one runs
    assert runs[4:] == [("first-song", 7200), ("songs", 7260)] and show() == "50% of 2 new players"
    tick(day + 86400 - 60)
    tick(day + 86400)  # a new day doesn't wait
    assert runs[-1] == ("songs", 86400) and show() == "no songs yet"

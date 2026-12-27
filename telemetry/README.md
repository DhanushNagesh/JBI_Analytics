# jan-telemetry

Cloudflare Python Worker + D1: `/ingest` for Log.luau batches, `/api/*` read routes, the
dashboard at `/`, and a once-a-minute cron. Spec: "Real-Time Playtime Telemetry", Sep 27 2026.

## Local

```bash
uv tool install workers-py                      # provides pywrangler
printf 'INGEST_TOKEN=local-dev-token\nDEV_NO_AUTH=1\n' > .dev.vars
npx wrangler d1 migrations apply DB --local
pywrangler dev --port 8787
./test/smoke.sh                                 # 401/400/204 checks + every read route
uv run --no-project --with pytest pytest -q test
```

Cron locally:

```bash
curl "localhost:8787/cdn-cgi/handler/scheduled?cron=*+*+*+*+*"
```

Fake history for looking at the dashboard: `python3 test/seed_local.py > /tmp/seed.sql && npx wrangler d1 execute DB --local --file /tmp/seed.sql`.

## Deploy

```bash
npx wrangler login
npx wrangler d1 create jan-telemetry           # paste database_id into wrangler.toml
npx wrangler d1 migrations apply DB --remote
(umask 077; mkdir -p ~/.config/jan-telemetry; openssl rand -hex 32 | tr -d "\n" > ~/.config/jan-telemetry/ingest_token)
cat ~/.config/jan-telemetry/ingest_token | npx wrangler secret put INGEST_TOKEN
pywrangler deploy
./test/smoke.sh https://jan-telemetry.dhanushnagesh.workers.dev "$(cat ~/.config/jan-telemetry/ingest_token)"   # /api/* will 403 until Access is set
```

Then in the Cloudflare dashboard, Zero Trust → Access → Applications: add a self-hosted app
for the Worker's hostname covering `/`, with bypass policies for `/ingest` and `/badge/*`. Copy the app's AUD
tag and team domain into `ACCESS_AUD` and `ACCESS_TEAM_DOMAIN` in wrangler.toml and redeploy.
The Worker verifies the Access JWT itself, so `/api/*` stays closed even on a hostname Access
does not cover.

Game side: set `ServerStorage.TelemetryEndpoint` to `https://…/ingest` and
`ServerStorage.TelemetryToken` to the same token.

## More than one game

Every event can carry `"game"`. The known names are in `src/games.py`; an event without one is
from `jan` (Just Act Natural), and an unknown one is skipped. Every `/api/*` route takes `?game=` (default `band`),
and the dashboard has a Game picker. The README badges count `band`.

`jan` is retired (`RETIRED` in `src/games.py`): its events are dropped, and its stored rows are
kept past the usual 90 days. Dropping them does not save requests, only the game no longer
sending does. To track it again, take it out of `RETIRED` and deploy.

`band` is Rushing or Dragging?. For it a round is a song, `map` is the song's name and
`winningRole` is the band's grade.

To add a game: add its name to `src/games.py` and to the picker in `public/index.html`, then
send that name from its server code. Apply migrations and deploy **before** the game starts
sending, or its data is stored as `jan`.

## README badges

`/badge/ccu`, `/badge/players` (different players since midnight Pacific time), `/badge/playtime`, `/badge/median`, `/badge/first-song` and `/badge/songs` are public and return Shields.io endpoint JSON. Each Worker
isolate caches them for 60 s, and Shields caches for 300 s on top of that. The two song badges read many rows, so
the cron works them out every 30 minutes and keeps the answer in `badge_cache`. Opening the README never runs those queries.

## Budget (free tier)

One POST per server per Log flush. At `FLUSH_INTERVAL = 10` that is 8,640 requests a day per
server, and all games share the limit, so the 100,000/day Workers limit is reached at about 10 concurrent servers, before
D1's write limit. At `FLUSH_INTERVAL = 30`, about 30 servers fit.

D1 allows 100,000 rows written a day, and each index a row is in counts as one more. With the band game that limit comes
first. A day with 1,200 visits, 1,060 songs and 5,800 song results is about 37,000 (measured on local D1 with a made-up day of
that size). So before adding an index to `events`, or a new event, count what it costs a day. From two weeks in, deleting
old events costs one more per event.

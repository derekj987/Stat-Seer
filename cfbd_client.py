"""
cfbd_client.py -- pull College Football (CFB) data from the CollegeFootballData (CFBD)
API v2, the college equivalent of nflverse. First step of the CFB module: schedule +
results (and, later, team/advanced stats) that feed a CFB power-rating model -- our
pre-NFL-Week-1 measuring stick. Odds come from The Odds API (americanfootball_ncaaf),
not here.

    python cfbd_client.py --year 2024                    # regular-season games (dry print)
    python cfbd_client.py --year 2025 --week 1
    python cfbd_client.py --year 2024 --fields            # dump one game's full field list

Auth: CFBD uses a Bearer API key. Secret in .env: CFBD_API_KEY
      (free/patreon key at https://collegefootballdata.com/key)
Stdlib only (certifi via odds_client for local TLS). This is intentionally read-only /
print-first so we can eyeball the real payload before wiring storage + a model.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import odds_client as oc  # reuse load_env() + ensure_ssl_certs()

CFBD_BASE = "https://api.collegefootballdata.com"


# CFBD sits behind Cloudflare and intermittently returns a 502/503 (or a request hits a network
# blip). A single such hiccup used to crash the whole nightly refresh — retry transient errors with
# exponential backoff so one bad moment on their end doesn't fail the run.
_TRANSIENT = {408, 425, 429, 500, 502, 503, 504}

def cfbd_get(path, params, api_key, retries=4):
    """One authenticated GET against the CFBD v2 API -> (status, parsed JSON).
    Retries transient 5xx/429 responses and network errors; on a persistent failure returns a
    (status, body) tuple (status 0 for network errors) so callers fail cleanly instead of crashing."""
    oc.ensure_ssl_certs()
    url = CFBD_BASE + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "statseer-cfbd/0.1",
    })
    last = (0, "no attempt made")
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.getcode(), json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code in _TRANSIENT and attempt < retries:
                last = (e.code, body)
            else:
                return e.code, body
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt >= retries:
                return 0, f"network error: {e}"
            last = (0, f"network error: {e}")
        time.sleep(min(30.0, 2 ** attempt) + 0.5)  # 1.5, 2.5, 4.5, 8.5s backoff
    return last


def fetch_games(api_key, year, season_type="regular", week=None):
    params = {"year": year, "seasonType": season_type}
    if week:
        params["week"] = week
    return cfbd_get("/games", params, api_key)


# ---------------------------------------------------------------------------
# 🚨 CFBD RESTARTS WEEK NUMBERING AT 1 FOR THE POSTSEASON
#
# A bowl game is `seasonType=postseason, week=1`, which collides head-on with the season opener.
# `games.week` alone is therefore NOT a timeline: it is a (season_type, week) pair flattened badly.
# Every reader that treats it as one merges two slates four months apart.
#
# Measured 2026-12-12, on the live board: `/ncaaf` week 1 carried **140 games spanning August,
# September, December AND January** -- the openers plus the entire bowl + CFP slate -- and
# `detect_upcoming_week`'s MIN(week) made that merged board the CURRENT slate all December. The
# same omission in `cfb_power.load_games` meant the published WALK-FORWARD validation trained on
# bowl results to predict week 2, in every season since 2020.
#
# The fix is to map the postseason onto a CONTINUING number: bowls become the week after the
# regular season ends (16/17 rather than 1). That keeps one monotone timeline, needs no second
# namespace, and reads naturally in the `Week {n}` labels the site already renders.
#
# Use `board_week_expr()` in SQL and `board_week()` in Python. Never select a bare `week`.
# ---------------------------------------------------------------------------

# Used only when a season has no regular-season rows at all (a fresh DB mid-backfill). 2020-2026
# all run to 15 or 16, so this cannot collide downward.
REG_WEEKS_FALLBACK = 16


def board_week_expr(alias="g"):
    """SQL for the board week of a row of `games` aliased `alias` -- postseason weeks continue on
    from the end of that season's regular schedule. The outer table MUST be aliased, because the
    subquery reads `games` too."""
    return (f"CASE WHEN {alias}.season_type='postseason' THEN {alias}.week + "
            f"(SELECT COALESCE(MAX(week), {REG_WEEKS_FALLBACK}) FROM games "
            f"WHERE season={alias}.season AND season_type='regular') "
            f"ELSE {alias}.week END")


def board_week(season_type, week, reg_max=REG_WEEKS_FALLBACK):
    """The Python twin of `board_week_expr`, for callers holding CFBD JSON rather than our DB.

    >>> board_week("regular", 3, 16)
    3
    >>> board_week("postseason", 1, 16)
    17
    >>> board_week("postseason", 2, 15)
    17
    >>> board_week(None, 4, 16)
    4
    """
    w = int(week or 0)
    return w + int(reg_max) if (season_type or "").lower() == "postseason" else w


def _g(g, *keys):
    """First present key (handles v2 camelCase and any v1 snake_case fallbacks)."""
    for k in keys:
        if g.get(k) is not None:
            return g.get(k)
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--year", type=int, required=True, help="season year, e.g. 2024")
    ap.add_argument("--week", type=int, help="single week (else the whole season type)")
    ap.add_argument("--season-type", default="regular",
                    choices=["regular", "postseason", "both"])
    ap.add_argument("--fields", action="store_true", help="dump one game's full field list + JSON")
    args = ap.parse_args(argv)

    env = oc.load_env()
    api_key = env.get("CFBD_API_KEY")
    if not api_key:
        print("ERROR: CFBD_API_KEY missing in .env -- get one at "
              "https://collegefootballdata.com/key", file=sys.stderr)
        return 1

    status, games = fetch_games(api_key, args.year, args.season_type, args.week)
    if status != 200:
        print(f"CFBD returned HTTP {status}: {str(games)[:400]}", file=sys.stderr)
        return 1
    if not isinstance(games, list):
        print(f"unexpected payload (not a list): {str(games)[:400]}", file=sys.stderr)
        return 1

    print(f"{len(games)} games -- {args.year} {args.season_type}"
          + (f" week {args.week}" if args.week else ""))
    played = [g for g in games if _g(g, "homePoints", "home_points") is not None]
    print(f"  {len(played)} with a final score\n")

    for g in games[:10]:
        home = _g(g, "homeTeam", "home_team")
        away = _g(g, "awayTeam", "away_team")
        hp = _g(g, "homePoints", "home_points")
        ap_ = _g(g, "awayPoints", "away_points")
        wk = _g(g, "week")
        date = (_g(g, "startDate", "start_date") or "")[:16]
        score = f"{ap_}-{hp}" if hp is not None else "--"
        print(f"  W{wk:<2} {away} @ {home:<24} {score:<8} {date}")

    if args.fields and games:
        print("\nFIELDS:", ", ".join(sorted(games[0].keys())))
        print("\nSAMPLE GAME:")
        print(json.dumps(games[0], indent=2)[:1600])
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""
cfb_export.py -- freeze the CFB power rating + its honest track record into a typed
data module the web app imports for the /ncaaf Model panel. No fabrication: every
number is computed here from data/cfb.db and written verbatim.

Writes web/app/ncaaf/model-data.ts. Re-run whenever the backfill refreshes.

    python cfb_export.py

Stdlib + numpy; reuses cfb_power / cfb_ats.
"""
import datetime as dt
import json
import math
import sqlite3
import unicodedata
import statistics
import sys
import urllib.request

import cfb_power as cp
import cfb_ats as ca
import cfbd_client as cc
import odds_client as oc

DB = "data/cfb.db"
LAM, CAP, DECAY, FROM_WEEK = 5.0, 28, 0.6, 6
OUT = "web/app/ncaaf/model-data.ts"

# Preseason seed. With NO current-season games, our forward projection would otherwise
# lean only on last season's results-based rating -- which we measured to be badly off the
# board (MAE 8.2 pts vs the market, and it even picks the WRONG favorite in a handful of
# reload/rebuild spots our results-only carryover can't see). Preseason SP+ (Bill
# Connelly's published, line-blind efficiency projection, pulled the day the card is built
# so there's no hindsight) prices returning production + recruiting + transfers, fixing
# both the ordering and the compression. We blend it with our own carryover so the number
# stays partly ours, and it WASHES OUT: once real 2026 games arrive the ridge refit (LAM=5)
# moves off this prior, ~parity by week 5-6. This seed touches ONLY the forward card -- the
# published walk-forward track record (SU/RMSE/ATS) never sees SP+ and is unchanged.
# 🚨 "PULLED THE DAY THE CARD IS BUILT SO THERE'S NO HINDSIGHT" WAS WRONG, and so was
# "it WASHES OUT ... ~parity by week 5-6". Both sentences above describe what this seed was
# meant to be; neither described what it was. CFBD's /ratings/sp?year=Y UPDATES IN-SEASON the
# moment games are played (cfb_preseason_snapshot.py says so in its own docstring), and this
# module re-fetched it on every refresh — every 6 hours. So the "preseason" seed was a
# CURRENT SP+ that already contained the season, and it could never wash out, because it was
# being replaced with a fresher copy faster than the ridge could move off it.
#
# Measured against the frozen daily snapshots (2026-08-27 .. today, 50 of them):
#
#     mean |change| per team, preseason -> week 7     4.92 pts   (max 24.5, Georgia State)
#     corr(live SP+, 2026 points-per-game diff)        0.882     — it knows this season
#     close/mid median |ours|-|line|, live seed        +1.63
#     close/mid median |ours|-|line|, frozen seed      +0.42
#     ...SP+'s OWN margin vs the market, preseason     -0.35     — essentially unbiased
#     ...SP+'s OWN margin vs the market, live          +1.20
#
# That is the whole of the close/mid lean, and it is not a washing-out problem. It is
# DOUBLE-COUNTING: the prior already contained the 2026 results, and then fit_ratings fitted
# the SAME 2026 results on top of it, so the season was used twice and the ratings spread.
#
# So the seed is now the FROZEN preseason snapshot — the value this code always meant, which
# cfb_preseason_snapshot.py has been capturing daily since 2026-08-27 precisely because it
# cannot be recovered later. Validated out of sample WITHIN 2026, both arms training only on
# games before the test week and the live arm using the snapshot dated just before it (what a
# refresh that morning would really have fetched), scored against ACTUAL margins:
#
#     weeks 3-5, 171 games       MAE      bias
#     frozen preseason          11.406   — best in 1 of 3 weeks, pooled winner
#     current SP+ (shipped)     11.530
#     no seed at all            12.584   — both seeds are worth ~9%, so do NOT drop the seed
#
# BE HONEST ABOUT WHAT THAT BUYS: on accuracy the two seeds are a TIE (1.1% on 171 games is
# inside the noise). The case for the change is the calibration — the one-directional +1.2
# against the market disappears — plus the fact that double-counting a season is wrong however
# it scores. Same footing as the anchored de-bias: it buys the calibration for nothing.
# Raised 0.65 -> 0.80: at 0.65 the preseason card still under-projected big favorites vs the
# market by ~2.3 pts on average (our compressed carryover dragged the well-ordered SP+ number
# down). 0.80 leans harder on SP+ (still line-blind — it's Connelly's efficiency projection, not
# the betting line) and closes that average gap to ~0.8, while 20% carryover keeps the number
# partly ours so genuine divergences persist (SP+ itself has Alabama well under the market).
SP_BLEND = 0.80


def frozen_preseason_sp(season, db=DB):
    """The season's TRUE preseason SP+, from the frozen cfb_preseason_snapshots capture.

    Returns ({team: rating}, snapshot_date) or ({}, None) when nothing usable is stored.

    Picks the NEWEST snapshot strictly before the season's first completed FBS game — the most
    informed value that still saw no results. Reading "the earliest row" instead would work
    today and silently break the first time the capture is started mid-August of a season that
    opens in week 0.

    🚨 FBS, not "any game". The first completed 2026 row is an FCS-vs-FCS game at 22:00 UTC on
    2026-08-27 — the same day as the only preseason snapshot — so taking the first game of ANY
    class excluded every snapshot and the function returned nothing at all. SP+ rates FBS teams
    only, so an FCS result cannot move it; the boundary that matters is the first FBS kickoff
    (2026-08-29), which leaves 08-27 and 08-28, both still at the untouched preseason values.

    Pages with Range headers. PostgREST caps a response at 1000 rows whatever `limit` says,
    and 138 teams x 50 daily snapshots is already past that — a read that stops at the cap
    looks exactly like a complete one, and here it would silently drop the oldest dates,
    which are the only ones this function wants.
    """
    url = (oc.load_env().get("SUPABASE_URL") or "").rstrip("/")
    key = oc.load_env().get("SUPABASE_SERVICE_KEY") or ""
    if not url or not key:
        print("  frozen SP+: SUPABASE_URL / SUPABASE_SERVICE_KEY not set", file=sys.stderr)
        return {}, None
    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT MIN(start_date) FROM games WHERE season=? AND home_points IS NOT NULL "
        "AND (home_class='fbs' OR away_class='fbs')", (season,)).fetchone()
    conn.close()
    first_game = (row[0] or "")[:10] if row else ""

    out, off = {}, 0
    while True:
        req = urllib.request.Request(
            f"{url}/rest/v1/cfb_preseason_snapshots"
            f"?select=snapshot_date,team,sp_rating&season=eq.{season}",
            headers={"apikey": key, "Authorization": f"Bearer {key}",
                     "Range-Unit": "items", "Range": f"{off}-{off + 999}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                rows = json.loads(r.read())
        except Exception as e:  # noqa: BLE001
            print("  frozen SP+ read failed: %s" % e, file=sys.stderr)
            return {}, None
        for x in rows:
            if x.get("sp_rating") is None:
                continue
            d = x["snapshot_date"][:10]
            if first_game and d >= first_game:
                continue                      # a snapshot taken after kickoff is not preseason
            out.setdefault(d, {})[x["team"]] = float(x["sp_rating"])
        if len(rows) < 1000:
            break
        off += 1000
    if not out:
        return {}, None
    pick = max(out)
    return out[pick], pick


def team_conferences(db, season):
    conn = sqlite3.connect(db)
    rows = conn.execute(
        """SELECT home_team AS t, home_conf AS c FROM games
             WHERE season=? AND home_class='fbs' AND home_conf IS NOT NULL
           UNION
           SELECT away_team AS t, away_conf AS c FROM games
             WHERE season=? AND away_class='fbs' AND away_conf IS NOT NULL""",
        (season, season)).fetchall()
    conn.close()
    return {t: c for t, c in rows}


def season_final_ratings(games, upto):
    """Chain the carryover through seasons and return `upto` season's final rating+hfa."""
    seasons = sorted({g["season"] for g in games})
    prior, final, hfa = {}, {}, 0.0
    for s in seasons:
        sg = [g for g in games if g["season"] == s]
        final, hfa = cp.fit_ratings(sg, LAM, CAP, prior)
        prior = {t: DECAY * r for t, r in final.items()}
        if s == upto:
            break
    return final, hfa


def fetch_preseason_sp(season):
    """Preseason SP+ ratings for `season` -> {team: rating} on a net-points-vs-average
    scale (the same scale as a projected neutral-field margin). Pulled live from CFBD; the
    call is preseason so the ratings are forward-looking, not hindsight. Empty on any
    failure (the caller then falls back to the last-season carryover, i.e. prior behavior)."""
    key = oc.load_env().get("CFBD_API_KEY")
    if not key:
        return {}
    try:
        st, data = cc.cfbd_get("/ratings/sp", {"year": season}, key)
    except Exception as e:  # noqa: BLE001
        print("  SP+ fetch failed: %s" % e, file=sys.stderr)
        return {}
    if st != 200 or not isinstance(data, list):
        print("  SP+ fetch HTTP %s" % st, file=sys.stderr)
        return {}
    return {d["team"]: float(d["rating"]) for d in data
            if d.get("team") and d.get("team") != "nationalAverages" and d.get("rating") is not None}


def fetch_ap_poll(season, week):
    """AP Top 25 as {team: rank} for `week`. This is the RECOGNIZABLE media poll (matches
    ESPN), distinct from our line-blind power rating — used to label which card games are
    'ranked' and to show each ranked team's poll number. Falls back to the latest available
    poll <= week, then the latest overall (early in the week the new poll may not be posted).
    Empty on any failure, so the UI degrades to 'no AP badges' rather than breaking."""
    key = oc.load_env().get("CFBD_API_KEY")
    if not key:
        return {}
    try:
        st, data = cc.cfbd_get("/rankings", {"year": season}, key)
    except Exception as e:  # noqa: BLE001
        print("  AP poll fetch failed: %s" % e, file=sys.stderr)
        return {}
    if st != 200 or not isinstance(data, list) or not data:
        print("  AP poll fetch HTTP %s" % st, file=sys.stderr)
        return {}
    weeks = {d["week"]: d for d in data if isinstance(d.get("week"), int)}
    pick = weeks.get(week)
    if pick is None and weeks:
        earlier = [w for w in weeks if w <= week]
        pick = weeks[max(earlier)] if earlier else weeks[max(weeks)]
    if not pick:
        return {}
    for poll in pick.get("polls", []):
        if "AP" in (poll.get("poll") or ""):
            return {r["school"]: r["rank"] for r in poll.get("ranks", [])
                    if r.get("school") and r.get("rank") is not None}
    return {}


def compute_risers(final, sp):
    """Per-team 'riser' score (0-100): how far preseason SP+ ranks a team ABOVE where last
    season's results-based rating did. A high value = an improved/underrated team the market
    may lag early. Zero when SP+ ranks it the same or lower. Speculative Chaos Board only."""
    if not sp:
        return {}
    def pctl(d):
        order = sorted(d.values())
        n = len(order)
        return {t: (0.0 if n < 2 else 100.0 * order.index(v) / (n - 1)) for t, v in d.items()}
    sp_p, fin_p = pctl(sp), pctl(final)
    out = {}
    for t in final:
        if t in sp_p:
            out[t] = max(0.0, sp_p[t] - fin_p.get(t, 0.0))
    return out


def seed_preseason_prior(final, sp, blend):
    """Blend last season's results-based carryover `final` (a compressed, ridge-scale team
    rating) with preseason SP+ so the forward card starts from a credible number. SP+ is on
    the de-compressed margin scale, so divide by CARD_SCALE to bring it onto `final`'s scale
    before mixing; teams SP+ doesn't cover keep their pure carryover. Returns a new dict."""
    if not sp:
        return dict(final)
    out = {}
    for t, r in final.items():
        s = sp.get(t)
        out[t] = (blend * (s / CARD_SCALE) + (1 - blend) * r) if s is not None else r
    return out


def load_fbs_fcs_games(db, start, end):
    """Completed games where BOTH sides are FBS or FCS, `start`..`end`, oldest first.

    Wider than cp.load_games on purpose: that one requires a CFBD pregame Elo, which exists only for
    FBS, so it can never rate an FCS team. This sample adds FCS-vs-FCS results plus the ~637
    FBS-vs-FCS games that provide the CROSS-DIVISION LINKAGE — without those, an FCS-only fit would
    sit on its own arbitrary scale and be useless next to an FBS rating."""
    conn = sqlite3.connect(db)
    rows = conn.execute(
        f"""SELECT g.season, {cc.board_week_expr('g')} AS bw, g.home_team, g.away_team,
                  g.home_points, g.away_points, g.neutral_site
             FROM games g
            WHERE g.home_class IN ('fbs','fcs') AND g.away_class IN ('fbs','fcs')
              AND g.home_points IS NOT NULL AND g.away_points IS NOT NULL
              AND g.season BETWEEN ? AND ?
            ORDER BY g.season, bw""", (start, end)).fetchall()
    conn.close()
    return [{"season": s, "week": w or 0, "home": h, "away": a,
             "margin": hp - ap, "neutral": 1 if neu else 0}
            for s, w, h, a, hp, ap, neu in rows]


def rate_non_fbs(db, start, end, fbs_ratings, hfa):
    """Ratings for the NON-FBS teams that appear on the board, on the same scale as `fbs_ratings`.

    Additive by construction: the wide fit is anchored by passing the FBS ratings in as the ridge
    prior, and the caller then lets the FBS values WIN on merge. So every FBS-vs-FBS projection stays
    bit-identical to the FBS-only fit and the published SU/RMSE/ATS record keeps meaning exactly what
    it did — this only fills in teams that previously had no rating at all and therefore fell back to
    the NEWCOMER_R floor (which is why those rows showed an empty model column)."""
    wide = load_fbs_fcs_games(db, start, end)
    if not wide:
        return {}
    seasons = sorted({g["season"] for g in wide})
    prior, fitted = dict(fbs_ratings), {}
    for s in seasons:
        sg = [g for g in wide if g["season"] == s]
        fitted, _ = cp.fit_ratings(sg, LAM, CAP, prior)
        prior = {t: DECAY * r for t, r in fitted.items()}
        # Re-anchor FBS teams each season so the chain can't drift away from the published rating.
        prior.update({t: DECAY * r for t, r in fbs_ratings.items()})
    out = {t: r for t, r in fitted.items() if t not in fbs_ratings}

    # DIVISION OFFSET, fitted from the cross-division results themselves.
    # Without it the fit under-projects FBS-vs-FCS games by ~23 points: the ridge (CAP margins,
    # shrinkage) compresses, and an FCS team's rating earned against other FCS teams does not place
    # it 30+ points below an FBS team, however many games it has. Measured 2025 out of sample:
    # raw MAE 24.6 -> 13.9 and bias -22.8 -> -3.3, against a market MAE of 12.4. That turns the
    # column from unpublishable into a real line-blind read that is honestly a shade worse than the
    # market — the same position the FBS model occupies. Fitted here rather than hardcoded so it
    # tracks the actual gap as seasons are added.
    # Fit the offset against the ratings the BOARD actually uses — published FBS values, wide-fit
    # non-FBS values — not against the wide fit's own FBS numbers. Using the latter measures a
    # different model than the one that ships and understated the gap (-9.6 vs -15.3 rating pts).
    board = {**out, **fbs_ratings}
    resid = []
    for g in wide:
        h, a = g["home"], g["away"]
        h_new, a_new = h in out, a in out
        if h_new == a_new or h not in board or a not in board:
            continue                                    # need exactly one non-FBS side
        # Same HFA-outside-the-scale form as anchored_margin — this offset is FITTED against the
        # published formula, so the two must not drift apart or the division offset absorbs the
        # difference and silently mis-places every FCS team.
        m = CARD_SCALE * (board[h] - board[a]) + (0.0 if g["neutral"] else hfa)
        resid.append((m - g["margin"]) * (-1 if h_new else 1))
    if resid:
        off_r = statistics.median(resid) / CARD_SCALE
        out = {t: r + off_r for t, r in out.items()}
        print("  FCS division offset: %+.1f rating pts (from %d cross-division games)"
              % (off_r, len(resid)))
    return out


def load_completed(db, season):
    """Completed FBS-vs-FBS games of `season` (scores only, no Elo needed) for the
    in-season rating fit."""
    conn = sqlite3.connect(db)
    rows = conn.execute(
        f"""SELECT {cc.board_week_expr('g')} AS bw, g.home_team, g.away_team,
                   g.home_points, g.away_points, g.neutral_site
             FROM games g WHERE g.season=? AND g.home_class='fbs' AND g.away_class='fbs'
               AND g.home_points IS NOT NULL AND g.away_points IS NOT NULL""",
        (season,)).fetchall()
    conn.close()
    return [{"season": season, "week": w or 0, "home": h, "away": a,
             "margin": hp - ap, "neutral": 1 if neu else 0} for w, h, a, hp, ap, neu in rows]


def detect_upcoming_week(db, season, fallback, now=None):
    """The board week holding the soonest KICKOFF still to come.

    🚨 Selected by DATE, not by MIN(week). MIN(week) is wrong twice over: CFBD files bowl games as
    postseason WEEK 1, so from the day the bowls were posted the minimum was 1 and the "current"
    board was the August opener merged with the whole bowl slate (140 games, four months) — and a
    regular-season game that is cancelled and never scored would pin the board to its week forever.
    The soonest unplayed kickoff cannot do either."""
    conn = sqlite3.connect(db)
    when = now or dt.datetime.now(dt.timezone.utc).isoformat()
    r = conn.execute(
        f"""SELECT {cc.board_week_expr('g')} AS bw FROM games g
             WHERE g.season=? AND g.home_class='fbs' AND g.away_class='fbs'
               AND g.home_points IS NULL AND g.start_date > ?
             ORDER BY g.start_date LIMIT 1""", (season, when)).fetchone()
    conn.close()
    return r[0] if r and r[0] else fallback


# CFBD's school name vs the sportsbook feed's nickname, where they share no leading words so no
# amount of prefix matching can bridge them. Keyed by the normalized CFBD name.
# Symptom when one is missing: the board shows "—" for a game whose line the books have had for days.
# US-licensed books only — the same list the site shows (web/lib/bookLabel.ts US_BOOKS).
US_BOOKS = {"draftkings", "fanduel", "betmgm", "williamhill_us", "fanatics", "betrivers",
            "espnbet", "hardrockbet", "ballybet", "betparx"}

_TEAM_ALIASES = {
    # The feed abbreviates where CFBD spells out. Found by analysis/slate_audit.py: LIU @
    # Duquesne was priced and off the board because no token of "LIU" prefixes "Long Island
    # University".
    "long island university": "liu",
    "liu": "long island university",
    "massachusetts": "umass",
    "umass": "massachusetts",
    "nc state": "north carolina state",
    "north carolina state": "nc state",
    "ole miss": "mississippi",
    "southern mississippi": "southern miss",
    "southern miss": "southern mississippi",
    "louisiana monroe": "ul monroe",
    "sam houston": "sam houston state",
    "app state": "appalachian state",
}


def _norm(s):
    """Normalize a team name for cross-source matching (Odds API full names vs CFBD).

    Accents and apostrophes are stripped rather than treated as separators: 'é'.isalnum() is True,
    so the old version kept "san josé state" while the feed says "san jose state", and it turned
    "Hawai'i" into the two tokens "hawai i" against the feed's "hawaii". Both silently lost their
    market line."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = s.lower().replace("'", "").replace("’", "")
    return " ".join("".join(c if c.isalnum() else " " for c in s).split())


def fetch_ncaaf_odds():
    """Current NCAAF consensus spreads + totals from The Odds API. Returns a list of
    {away_n, home_n, home_spread, total}; home_spread is the HOME line (neg = home fav).
    Empty on any failure (the Card then shows model-only, like the NFL board pre-lock)."""
    key = oc.load_env().get("ODDS_API_KEY")
    if not key:
        return []
    oc.ensure_ssl_certs()
    out = []
    for sport in NCAAF_SPORTS:
        out += _fetch_sport(sport, key)
    return out


# 🚨 FCS LIVES BEHIND ITS OWN SPORT KEY, and we never asked for it. Derek: "according to fanduel
# there are 4 games tonight. I am only seeing 3." The 4th was Montana State @ Idaho — an FCS-vs-FCS
# game the books price (MSU -14.5, O/U 56.5) that neither of our line sources carried: the
# americanfootball_ncaaf feed returned 0 of 55 FCS-vs-FCS games in week 5, and db_lines had 0 too.
# It was never a matching bug or a filter alone; we were asking the wrong endpoint.
NCAAF_SPORTS = ("americanfootball_ncaaf", "americanfootball_ncaaf_fcs")


def _fetch_sport(sport, key):
    """One sport key's spreads + totals, in the shape fetch_ncaaf_odds returns.

    A failure on one key must not take the other down with it — an FCS outage should cost the FCS
    rows, not the whole card."""
    url = ("https://api.the-odds-api.com/v4/sports/%s/odds"
           "?apiKey=%s&regions=us,us2&markets=spreads,totals&oddsFormat=american" % (sport, key))
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            data = json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        print("  odds fetch failed for %s: %s" % (sport, e), file=sys.stderr)
        return []
    out = []
    for e in data:
        hf, af = e.get("home_team"), e.get("away_team")
        # FanDuel's number first, the US-book median only where FanDuel has not posted. The card
        # used to carry a median across every book the feed returns — nobody's number, and Derek
        # caught it disagreeing with FanDuel. The live overlay (web/app/ncaaf/liveCard.ts) replaces
        # these at render anyway; this keeps the fallback honest when the capture is down.
        hsp, tot, fd_hsp, fd_tot = [], [], None, None
        for b in e.get("bookmakers", []):
            if b.get("key") not in US_BOOKS:
                continue
            for m in b.get("markets", []):
                if m["key"] == "spreads":
                    for o in m.get("outcomes", []):
                        if o.get("name") == hf and o.get("point") is not None:
                            hsp.append(o["point"])
                            if b.get("key") == "fanduel":
                                fd_hsp = o["point"]
                elif m["key"] == "totals":
                    pts = [o["point"] for o in m.get("outcomes", []) if o.get("point") is not None]
                    if pts:
                        tot.append(pts[0])
                        if b.get("key") == "fanduel":
                            fd_tot = pts[0]
        out.append({"away_n": _norm(af), "home_n": _norm(hf),
                    "commence": e.get("commence_time"),
                    "home_spread": fd_hsp if fd_hsp is not None else (round(statistics.median(hsp), 1) if hsp else None),
                    "total": fd_tot if fd_tot is not None else (round(statistics.median(tot), 1) if tot else None)})
    return out


def _toks(s):
    """Team name as comparable tokens.

    🚨 THREE SPELLING GAPS EACH DROPPED A PRICED GAME OFF THE BOARD, silently, because an
    FCS-vs-FCS game is only admitted when match_odds finds its line (see build_card). Found by
    analysis/slate_audit.py, which compares the schedule, the market and the board:

        CFBD "The Citadel"      vs feed "citadel bulldogs"        leading "The"
        CFBD "William & Mary"   vs feed "william and mary tribe"  & vs and
        CFBD "Youngstown State" vs feed "youngstown st penguins"  State vs St

    The old test was pure string prefix, so each of these read as "no such game". Tokens handle all
    three at once and keep the mascot-suffix behaviour that already worked. "st" -> "state" is done
    per-token rather than by string replace, so "St. Francis" is untouched.
    """
    # "and" is dropped rather than expanded: _norm has already turned "&" into a space by the time
    # this sees the name, so CFBD's "William & Mary" arrives as "william mary" while the feed says
    # "william and mary tribe". Dropping the word makes the two agree from either direction.
    # "Texas A&M" is unaffected — it normalises to the tokens a / m, not to "and".
    t = [w for w in _norm(s).split() if w and w != "and"]
    if t and t[0] == "the":
        t = t[1:]
    return ["state" if w == "st" else w for w in t]


CFBD_TBD = "T04:00:00.000Z"      # CFBD's "kickoff not announced yet" value: midnight ET


def _kickoff(date, away, home, odds):
    """CFBD's kickoff, unless it is the TBD placeholder and a book already has a real one."""
    if not date or not str(date).endswith(CFBD_TBD):
        return date
    od = match_odds(away, home, odds)
    return (od or {}).get("commence") or date


def match_odds(away, home, odds):
    a, h = _norm(away), _norm(home)
    def m(x, y):
        if y == x or y.startswith(x + " ") or x.startswith(y + " "):
            return True
        xt, yt = _toks(x), _toks(y)
        if xt and yt and (yt[:len(xt)] == xt or xt[:len(yt)] == yt):
            return True
        alt = _TEAM_ALIASES.get(x)
        return bool(alt) and (y == alt or y.startswith(alt + " "))
    cands = [o for o in odds if m(a, o["away_n"]) and m(h, o["home_n"])]
    return min(cands, key=lambda o: len(o["away_n"]) + len(o["home_n"])) if cands else None


def db_lines(db, season, week):
    """Consensus spread + total per game from our OWN `lines` table (CFBD, filled by cfb_lines.py),
    keyed by game_id so there is no name matching to get wrong.

    This is the safety net the board was missing. The live Odds API only serves UPCOMING events, so
    the moment a game kicks off its number vanished from the board and the row showed "—" forever
    even though we had already captured the line. It also covers any game the live feed simply
    doesn't carry. Same sign convention as the feed: negative = home favored."""
    conn = sqlite3.connect(db)
    rows = conn.execute(
        f"""SELECT l.game_id, l.spread, l.over_under FROM lines l
             JOIN games g ON g.id = l.game_id
            WHERE g.season=? AND {cc.board_week_expr('g')}=?""", (season, week)).fetchall()
    conn.close()
    sp, tot = {}, {}
    for gid, s, t in rows:
        if s is not None:
            sp.setdefault(gid, []).append(float(s))
        if t is not None:
            tot.setdefault(gid, []).append(float(t))
    out = {}
    for gid in set(sp) | set(tot):
        out[gid] = (
            round(statistics.median(sp[gid]), 1) if sp.get(gid) else None,
            round(statistics.median(tot[gid]), 1) if tot.get(gid) else None,
        )
    return out


def team_scoring(db, season, decay):
    """A light totals model: each team's regressed offensive/defensive point deviation
    from the league average, carried toward next season by `decay`. Projected total =
    2*L + off[home] + def[away] + off[away] + def[home]."""
    conn = sqlite3.connect(db)
    rows = conn.execute(
        """SELECT home_team, away_team, home_points, away_points FROM games
             WHERE season=? AND home_class='fbs' AND away_class='fbs'
               AND home_points IS NOT NULL""", (season,)).fetchall()
    conn.close()
    scored, allowed = {}, {}
    for h, a, hp, ap in rows:
        scored.setdefault(h, []).append(hp); allowed.setdefault(h, []).append(ap)
        scored.setdefault(a, []).append(ap); allowed.setdefault(a, []).append(hp)
    allpts = [p for v in scored.values() for p in v]
    L = sum(allpts) / len(allpts) if allpts else 27.0
    off, deff = {}, {}
    for t in scored:
        n = len(scored[t]); shrink = n / (n + 4)
        off[t] = decay * (sum(scored[t]) / n - L) * shrink
        deff[t] = decay * (sum(allowed[t]) / n - L) * shrink
    return L, off, deff


def current_scoring(db, season):
    """Each FBS team's points scored and allowed per game THIS season, with a national rank.

    Not the same thing as team_scoring() above, which is a regressed, decayed deviation used to
    PROJECT a total. This is the plain descriptive rate a reader wants beside a game -- the
    college counterpart of the NFL board's Scoring row -- so it is the raw per-game number with
    no shrink and no carry-over, and it is empty until the season has games.

    Falls back to LAST season while this one has no completed games, stamped so the board can say
    which year it is showing: "off/def ratings arrive with the season" is honest and useless on
    exactly the week-1 board someone is reading."""
    conn = sqlite3.connect(db)

    def pull(yr):
        return conn.execute(
            """SELECT home_team, away_team, home_points, away_points FROM games
                 WHERE season=? AND home_class='fbs' AND away_class='fbs'
                   AND home_points IS NOT NULL""", (yr,)).fetchall()

    rows, used, is_prior = pull(season), season, False
    if not rows:
        rows, used, is_prior = pull(season - 1), season - 1, True
    conn.close()
    if not rows:
        return {}, None, False
    scored, allowed = {}, {}
    for h, a, hp, ap in rows:
        scored.setdefault(h, []).append(hp); allowed.setdefault(h, []).append(ap)
        scored.setdefault(a, []).append(ap); allowed.setdefault(a, []).append(hp)
    out = {t: {"off": round(sum(scored[t]) / len(scored[t]), 1),
               "def": round(sum(allowed[t]) / len(allowed[t]), 1),
               "g": len(scored[t])} for t in scored}
    for key, rev in (("off", True), ("def", False)):
        order = sorted(out, key=lambda t: out[t][key], reverse=rev)
        for i, t in enumerate(order, start=1):
            out[t][key + "Rank"] = i
    return out, used, is_prior


WINK = 11.0  # margin -> win-prob logistic scale (a 7-pt edge ~ 65%)


def build_card(db, ratings, hfa, season, week, top_set, scoring, odds, confs=None, risers=None, ap=None):
    """Model-vs-Market card + upsets for `week`, mirroring the NFL board. Each game gets
    the market spread + total and our model's projection; `featured` flags games with a
    top-25 team (the homepage leads with those, the rest go behind a 'see all' dropdown).
    Upsets are off-consensus competitive games where the model backs the market dog."""
    L, off, deff = scoring
    conn = sqlite3.connect(db)
    # At least ONE FBS team, not both. The board used to require FBS-vs-FBS, which silently dropped
    # every FBS-vs-FCS game — 7 of the 11 games on a typical opening Thursday, all of them real games
    # the books price and members bet. The rating FIT stays FBS-vs-FBS (that is the right sample);
    # this is only about what the board DISPLAYS. Non-FBS-vs-FBS noise (D-II/D-III) is excluded by
    # requiring an FBS side.
    # ...and FCS-vs-FCS games THE MARKET PRICES. Same argument as the paragraph above, one division
    # down: Montana State @ Idaho was on the book at -14.5 and missing from our board. The test is
    # "does a book price it", not "is it FCS" — that is self-limiting (it can only ever admit games
    # members can actually bet) and it keeps D-II/D-III out without naming them, since no book
    # prices those. Requires the FCS sport key; see NCAAF_SPORTS.
    rows = conn.execute(
        f"""SELECT g.away_team, g.home_team, g.neutral_site, g.start_date, g.id,
                  g.home_class, g.away_class FROM games g
             WHERE g.season=? AND {cc.board_week_expr('g')}=?
               AND (g.home_class='fbs' OR g.away_class='fbs'
                    OR (g.home_class='fcs' AND g.away_class='fcs'))""",
        (season, week)).fetchall()
    conn.close()
    rows = [r for r in rows
            if r[5] == "fbs" or r[6] == "fbs" or match_odds(r[0], r[1], odds) is not None]
    dbl = db_lines(db, season, week)

    def market_for(away, home, gid):
        """Live feed first (freshest), then our captured CFBD line by game_id."""
        od = match_odds(away, home, odds)
        hsp = od["home_spread"] if od else None
        mtot = od["total"] if od else None
        if hsp is None or mtot is None:
            fs, ft = dbl.get(gid, (None, None))
            if hsp is None:
                hsp = fs
            if mtot is None:
                mtot = ft
        return hsp, mtot
    cards, upsets = [], []

    def anchored_margin(home, away, neu, hsp):
        """Home-perspective projected margin, de-compressed (CARD_SCALE) and spread-anchored: on big
        blowouts (where the market is efficient and our rating has no edge) it defers toward the
        market, so the board doesn't show a systematic dog-lean on every big favorite. Zero anchor
        at/below ANCHOR_LO — close/mid games stay fully ours."""
        rh, ra = ratings.get(home, NEWCOMER_R), ratings.get(away, NEWCOMER_R)
        # 🚨 HFA IS ADDED AFTER THE SCALE, NOT INSIDE IT. It used to sit inside, so CARD_SCALE
        # de-compressed the home advantage along with the rating gap and the board played a
        # 1.33 * 3.2 = 4.26 point home edge it never intended. The visible symptom: on the week-5
        # board we inflated HOME favourites by a median 4.10 points against the market while
        # leaving away favourites flat at -0.20 (EMPIRICAL_REFERENCE §13e) — an asymmetry a
        # symmetric de-compression cannot produce.
        #
        # Scaling the rating difference is the part that was wanted (our ratings are compressed by
        # the ridge); scaling a measured field advantage is not. Backtested on the published card
        # number — which nothing had ever scored, cfb_ats only scores the raw rating — with
        # analysis/cfb_card_backtest.py, walk-forward 2021-2025:
        #
        #     season   MAE in   MAE out   bias in   bias out   home-fav infl in / out
        #     2021      13.21    13.16     +2.33     +1.59       -0.36 / -0.81
        #     2022      12.57    12.43     +3.38     +2.35       +0.39 / -0.34
        #     2023      13.31    13.25     +1.64     +0.77       +0.43 / +0.00
        #     2024      12.59    12.50     +1.70     +0.72       +0.83 / +0.00
        #     2025      12.65    12.48     +2.48     +1.26       +1.16 / +0.19
        #
        # Lower MAE in 5 of 5 seasons and lower bias in 5 of 5. A residual positive bias remains
        # (we still over-predict the home margin by ~1 point), so this is a correction, not a cure.
        m = max(-DISPLAY_CAP, min(DISPLAY_CAP, CARD_SCALE * (rh - ra) + (0.0 if neu else hfa)))
        if hsp is not None:
            line = abs(float(hsp))
            w = 0.0 if line <= ANCHOR_LO else min(
                ANCHOR_MAX, ANCHOR_MAX * (line - ANCHOR_LO) / (ANCHOR_HI - ANCHOR_LO))
            if w > 0.0:
                m = max(-DISPLAY_CAP, min(DISPLAY_CAP, (1.0 - w) * m + w * (-float(hsp))))
        return m

    # De-bias pass. Our line-blind rating sits systematically a HAIR below the market on big
    # favorites, so even after the anchor ~70% of them read "dog covers" — vs the ~50% they cover in
    # reality (CFB 2020-25: 20+ favorites cover 49% ATS). Center the big-spread divergences on the
    # market (mean gap -> 0): this keeps the RELATIVE read (which teams we rate above/below Vegas)
    # but removes the one-directional level bias, so the model's cover rate matches how often big
    # favorites actually cover. Only over anchored (>ANCHOR_LO) games; close/mid games are untouched.
    # Center on the MEDIAN (not the mean): a few teams we rate well above the market skew the mean,
    # which would leave the majority still slightly under. The median puts exactly half the anchored
    # favorites above the market and half below -> ~50% projected cover, matching reality.
    _resid = []
    for away, home, neu, date, gid, _hc, _ac in rows:
        _hsp, _ = market_for(away, home, gid)
        if _hsp is not None and abs(float(_hsp)) > ANCHOR_LO:
            # 🚨 CENTRED IN FAVOURITE SPACE, NOT HOME-MARGIN SPACE. This used to take the residual
            # as (our home margin − the market's), and the correction below subtracted it from the
            # home margin — which SHRINKS a home favourite and GROWS an away one. One constant
            # therefore pushed the two groups in OPPOSITE directions on "does the favourite cover",
            # and no value of it could centre both. Measured on 2024-25 anchored games: home
            # favourites sat at a median |ours|−|market| of −0.30, away favourites at −4.43.
            #
            # The symptom is the one this whole block exists to prevent. Its own comment promises
            # "~50% projected cover"; it was delivering 18-24%, every season, against favourites
            # that actually cover 44-53%. The board was calling the dog on four of five big games.
            _resid.append(abs(anchored_margin(home, away, neu, _hsp)) - abs(float(_hsp)))
    debias = statistics.median(_resid) if _resid else 0.0

    # 🚨 AND THE SAME CORRECTION ON THE CLOSE/MID GAMES, which is 84% of a slate (92 of 109 on the
    # week-7 2026 card) and was left to whatever level its prior happened to carry.
    #
    # The block above fixed the big-spread zone and was measured only there — cfb_card_backtest's
    # report scored the anchored slice and nothing else — so the identical failure went unwatched on
    # the rest of the board. Measured on the published week-7 card: the anchored zone sat at a
    # median |ours|−|line| of +0.00 and said the favourite covers 47.1%, exactly as designed, while
    # the close/mid zone sat at +1.50 and said the favourite covers 70.1% of the games where we
    # agree with the market on who is favoured. Derek, on four games on one night: "looks like we
    # have every favorite covering."
    #
    # WHY IT IS A LEVEL CORRECTION AND NOT A SCALE CHANGE. The obvious suspect was CARD_SCALE, and
    # it is the wrong one: swept walk-forward 2021-25, LOWERING the scale makes history worse (at
    # 1.00 the close/mid zone reads "favourite covers" on 24-30% against ~48-50% actual), because
    # historically that zone leans slightly to the DOG. The live lean does not come from the scale,
    # it comes from the preseason prior — the card seeds its rating with SP+ at SP_BLEND=0.80 and
    # the seed has not washed out by week 7 the way the comment on it claims. That cannot be
    # backtested: CFBD's /ratings/sp returns a past season's FINAL ratings, so replaying production's
    # preseason seed historically would be hindsight. A median centring needs no such replay — it
    # removes whatever one-directional level the prior is carrying, whatever its cause.
    #
    # Walk-forward 2021-2025 (analysis/cfb_card_backtest.py --debias, mode `midfav`), close/mid:
    #
    #     era                 we say fav covers    median |ours|-|line|    MAE
    #     choose <=2023   40.7% -> 42.6%  (47.6% actual)   -0.36 -> +0.00   12.79 -> 12.83
    #     confirm  >2023   41.0% -> 43.4%  (50.5% actual)   -0.25 -> +0.00   12.45 -> 12.48
    #
    # Closer to reality in both eras for 0.03-0.04 of MAE, and nearly a no-op on a slate that is
    # already centred — which is the point. It is a GUARDRAIL: it costs almost nothing when the
    # board is healthy and removes the full offset when it is not. It is an improvement and not a
    # cure; a zero median does not put "favourite covers" at 50% because the gap distribution is
    # skewed, so 43% against ~48-50% actual is what this buys.
    # 🚨 ONE MEDIAN PER POPULATION, because FBS-vs-FBS and cross-division are not the same board.
    # The first version of this pooled every close/mid game into one median, and that is a
    # validator/production divergence of exactly the kind this file keeps re-learning:
    # `cfb_ats.load` — which `cfb_card_backtest` imports — selects `home_class='fbs' AND
    # away_class='fbs'`, so `midfav` was validated on FBS games ONLY, while production computed
    # its correction over a pool that is 43% cross-division.
    #
    # Those two populations have very different error distributions, so pooling lets the noisy one
    # set the correction for the one members mostly read. Measured on the published week-8 card:
    #
    #     population      n    fav covers   median |ours|-|line|   mean |error|
    #     FBS vs FBS     54      66.7%            +1.90                4.00
    #     cross-division 41      46.3%            -0.80                7.20
    #     pooled         95      57.9%            +3.40
    #
    # The pooled +3.40 applied to the FBS games overshoots them to ~43% cover; the FBS-only +2.15
    # lands them at 48.1%, agree-on-favourite 51%, median -0.25. Cross-division games are already
    # near-centred and get their own (much smaller) correction rather than one borrowed from a
    # population whose errors are half the size.
    _mres = {True: [], False: []}
    for away, home, neu, date, gid, _hc, _ac in rows:
        _hsp, _ = market_for(away, home, gid)
        if _hsp is not None and abs(float(_hsp)) <= ANCHOR_LO:
            _cd = not (_hc == "fbs" and _ac == "fbs")
            _mres[_cd].append(abs(anchored_margin(home, away, neu, _hsp)) - abs(float(_hsp)))
    # A thin population cannot set its own level — below this many games the median is noise, so
    # fall back to the other population's rather than to an arbitrary zero.
    MID_MIN_N = 8
    _med = {k: (statistics.median(v) if len(v) >= MID_MIN_N else None) for k, v in _mres.items()}
    _both = [x for v in _mres.values() for x in v]
    _fallback = statistics.median(_both) if _both else 0.0
    mid_debias = {k: (_med[k] if _med[k] is not None else _fallback) for k in (True, False)}
    print("  close/mid de-bias: FBS %+.2f (n=%d), cross-division %+.2f (n=%d)"
          % (mid_debias[False], len(_mres[False]), mid_debias[True], len(_mres[True])))

    # Totals de-bias (same idea as the spread anchor). Our projected total sits a HAIR below the
    # market on average, so the board leans UNDER on ~61% of games — vs the ~50/50 over/under the
    # closing total actually hits (CFB 2023-25: 48-52% over by season). Center the projection on the
    # market (median gap -> 0) so the over/under lean split matches reality, while keeping our
    # relative read (which games we see higher/lower than Vegas). Only games with a market total.
    _tresid = []
    for away, home, neu, date, gid, _hc, _ac in rows:
        _, _mt = market_for(away, home, gid)
        if _mt is not None:
            _pt = 2 * L + off.get(home, 0) + deff.get(away, 0) + off.get(away, 0) + deff.get(home, 0)
            _tresid.append(_pt - float(_mt))
    total_debias = statistics.median(_tresid) if _tresid else 0.0

    for away, home, neu, date, gid, hcls, acls in rows:
        cross_div = not (hcls == "fbs" and acls == "fbs")
        rated = home in ratings and away in ratings          # both have FBS rating history
        rh, ra = ratings.get(home, NEWCOMER_R), ratings.get(away, NEWCOMER_R)
        ptot = 2 * L + off.get(home, 0) + deff.get(away, 0) + off.get(away, 0) + deff.get(home, 0)
        ptot -= total_debias    # center on the market so the over/under lean split matches ~50/50
        hsp, mtot = market_for(away, home, gid)                  # home line (neg = home fav)
        margin = anchored_margin(home, away, neu, hsp)           # home perspective, market-anchored
        # De-bias big-spread games so their divergences straddle the market (~50% cover), not a
        # systematic dog-lean. Close/mid games (<=ANCHOR_LO) keep their full independent read.
        if hsp is not None and abs(float(hsp)) > ANCHOR_LO:
            # Correct the FAVOURITE's margin and keep the side we picked, so the correction means
            # the same thing whichever team is favoured. Backtested walk-forward 2021-2025
            # (analysis/cfb_card_backtest.py --debias), "we say the favourite covers" vs what
            # favourites actually did on the same anchored games:
            #
            #     season   home-space (was)   favourite-space (now)   ACTUAL
            #      2021         18.3%                 47.3%            52.7%
            #      2022         19.7%                 45.9%            50.8%
            #      2023         20.3%                 46.4%            49.3%
            #      2024         23.9%                 46.5%            43.7%
            #      2025         19.7%                 45.5%            48.5%
            #
            # Closer in 5 of 5 seasons, and MAE is a tie (12.78/12.79 choose, 12.47/12.45 confirm)
            # so this buys the calibration for nothing. max(0, …) guards a correction larger than
            # the margin; in practice the smallest anchored margin stays around 8 points.
            _mag = max(0.0, abs(margin) - debias)
            margin = _mag if margin >= 0 else -_mag
            margin = max(-DISPLAY_CAP, min(DISPLAY_CAP, margin))
        elif hsp is not None and mid_debias[cross_div]:
            # Close/mid: same favourite-space centring, same reason — see mid_debias above, and note
            # it is keyed on THIS game's population. Games with no market line are untouched, exactly
            # as in the anchored branch: there is nothing to centre on, and the pure model number is
            # the honest answer.
            #
            # 🚨 NO max(0, …) FLOOR HERE — the margin is allowed to CROSS ZERO and flip the side.
            # The anchored branch floors at zero and is right to: its comment notes the smallest
            # anchored margin stays around 8 points, so the guard never fires. Close/mid margins are
            # small and the correction is 2-3.5 points, so the floor fired on 18 of 103 games on the
            # first regenerated card and published "Marshall −0.0" against a market that had South
            # Alabama −1.5 — a meaningless number, and a favourite named by whichever sign survived.
            #
            # Crossing is what the correction MEANS. If we had the home side by 2 and this population
            # runs 3.5 points long, then our honest read is the away side by 1.5, and that is what
            # gets published. Measured on the same card: 17 "−0.0" rows → 0, 17 favourites flip, and
            # every calibration number is unchanged (ALL 43.7%, FBS 48.1%) because flipping the side
            # and flipping the sign cancel in "does the favourite cover".
            _mag = abs(margin) - mid_debias[cross_div]
            margin = _mag if margin >= 0 else -_mag
            margin = max(-DISPLAY_CAP, min(DISPLAY_CAP, margin))

        # Our read beside the market: our projected favorite + margin, an ATS pick (which
        # side of the MARKET spread our projection covers), and an over/under lean.
        our_fav = home if margin >= 0 else away
        # `+ 0.0` normalises NEGATIVE ZERO. round(-0.04, 1) is -0.0 in Python and serialises to
        # JSON as -0.0, so a genuine pick'em published as "North Dakota -0.0" — a minus sign on a
        # zero, which reads as a typo. Adding 0.0 maps -0.0 to 0.0 and leaves every other value
        # untouched. (The 18 other "-0.0" rows on the 2026-10-24 card were a different bug: the
        # close/mid de-bias flooring at zero, fixed in #23 by letting the margin cross.)
        proj_spread = {"fav": our_fav, "num": round(-abs(float(margin)), 1) + 0.0}
        market_spread = total_lean = pick = None
        off_flag = False
        if hsp is not None:
            mfav = home if hsp <= 0 else away
            market_spread = {"fav": mfav, "num": -abs(hsp)}      # the favorite's line
            off_flag = bool(mfav != our_fav)                     # off-consensus side
            # ATS lean: does our projected margin cover the market number? If our margin
            # for the favorite falls short of the line, our read is the dog +points.
            line = abs(float(hsp))
            fav_is_home = hsp <= 0
            fav_team = home if fav_is_home else away
            dog_team = away if fav_is_home else home
            fav_margin = float(margin) if fav_is_home else -float(margin)
            if fav_margin >= line:
                pick = {"side": fav_team, "num": round(-line, 1)}     # take the favorite -line
            else:
                pick = {"side": dog_team, "num": round(line, 1)}      # take the dog +line
        if mtot is not None and abs(ptot - mtot) >= 2.0:
            total_lean = {"dir": "OVER" if ptot > mtot else "UNDER", "num": mtot}

        cards.append({
            "away": away, "home": home, "neutral": 1 if neu else 0,
            # 🚨 CFBD WRITES MIDNIGHT ET WHEN A KICKOFF HAS NOT BEEN ANNOUNCED. start_date comes
            # back as exactly 04:00:00.000Z, which is 12:00 AM ET, and the board published that as
            # though it were the real time — 0% of week 5-6 games but 13% of week 9, so every slate
            # a fortnight out carried fake midnights. A book usually knows the time well before
            # CFBD fills it in, so prefer the market's kickoff for those rows and keep CFBD's
            # otherwise. Found by analysis/slate_audit.py.
            "commence": _kickoff(date, away, home, odds),

            # AP Top 25 rank per side (the recognizable media poll, null if unranked) — this
            # is what labels a game "ranked" on the board, NOT our power rating.
            "apAway": (ap or {}).get(away), "apHome": (ap or {}).get(home),
            "conf": (confs or {}).get(home) or "Other",   # HOME team's conference (for grouping)
            "marketSpread": market_spread, "marketTotal": mtot,
            "projSpread": proj_spread, "projTotal": round(float(ptot), 1),
            # "riser" = how much preseason SP+ ranks a team ABOVE where last season's results
            # did (0-100). A high-riser underdog is an improved/underrated team the market may
            # be slow to respect early -- fuel for the speculative early-season Chaos Board.
            "homeRiser": round((risers or {}).get(home, 0.0)),
            "awayRiser": round((risers or {}).get(away, 0.0)),
            "pick": pick, "totalLean": total_lean, "off": off_flag,
            # False when a side has no FBS rating history (an FCS opponent): the market numbers
            # are real, but our projection for it is a floor value, so the UI must not present
            # it as a graded line-blind read.
            "rated": bool(rated),
            # Cross-division (an FCS opponent): the non-FBS side is rated from FCS results plus a
            # fitted division offset, a thinner and differently-sourced basis than an FBS rating.
            # NOTE this is a PROVENANCE flag, not a confidence penalty -- measured 2025 out of
            # sample the displayed error band on these rows is 0.93x the FBS rows by MAE
            # (12.76 vs 13.74) and 0.90x by RMSE, i.e. at parity, not wider.
            "crossDiv": bool(cross_div),
            "featured": bool(home in top_set or away in top_set),
            "_interest": min(rh, ra),
        })

        # Potential upset — only on competitive lines (a single-digit dog our model
        # flips to win outright), never a naive blowout-dog flip, and never on a
        # newcomer we couldn't rate.
        # 🚨 ...and only where the PUBLISHED RECORD covers the claim. The validation line on this
        # page — SU 71.0%, ATS 49.3% — is computed on FBS-vs-FBS games only. FCS ratings come from
        # the secondary wide fit with a -13.0 division offset and have no measured record of their
        # own, so an upset flag on an FCS-vs-FCS game is a confident claim with nothing behind it.
        # Admitting the FCS feed put 7 of 12 upsets on FCS games and the top three, which is the
        # trust engine leading with its least verified number. The games stay ON the board (they are
        # real and the market prices them); only the upset CALL is held to the validated sample.
        # Lift this the week FCS-vs-FCS gets its own published accuracy, not before.
        # NB `hcls`/`acls` — this loop's own names. Writing `_hc`/`_ac` here (the names the two
        # earlier passes over `rows` use) is not a NameError: they are still in scope holding the
        # LAST row of the previous loop, so the guard silently evaluated True for every game and
        # filtered nothing. A stale binding from a sibling loop fails quietly, which is worse.
        validated = hcls == "fbs" and acls == "fbs"

        if hsp is not None and off_flag and abs(hsp) <= 9.5 and rated and validated:
            dog = away if hsp <= 0 else home
            dog_margin = float(margin if dog == home else -margin)
            if dog_margin > 0:
                p_dog = 1 / (1 + math.exp(-dog_margin / WINK))
                p_dog_mkt = 1 - 1 / (1 + math.exp(-abs(hsp) / WINK))
                upsets.append({
                    "dog": dog, "matchup": ("vs " + away) if dog == home else ("at " + home),
                    "spread": "+" + str(abs(hsp)),
                    "modelPct": round(100 * p_dog), "marketPct": round(100 * p_dog_mkt),
                    "byPoints": round(dog_margin, 1),
                })
    # Order the board the way a bettor reads it: by KICKOFF, earliest first, so the games
    # actually being played now lead. Within a single kickoff time, surface marquee (top-25)
    # games, then by interest. (`featured` is still emitted for styling / the homepage lead.)
    cards.sort(key=lambda g: (g["commence"] or "9999", not g["featured"], -g["_interest"]))
    for g in cards:
        del g["_interest"]
    upsets.sort(key=lambda u: u["modelPct"] - u["marketPct"], reverse=True)
    return cards, upsets


CARD_SEASON, CARD_WEEK = 2026, 1

# Card-projection calibration. The rating is fit on CAPPED margins (blowouts truncated at
# CAP=28 to kill noise), so the raw rating-diff UNDER-projects real margins — worst at the
# TAIL, where the cap bit hardest. A single linear de-compression can't fully undo that,
# but the previous 1.209 was well below the walk-forward optimum and left BIG favorites
# badly short: on 2020-2025 walk-forward (fit on prior weeks, scored vs REALIZED margins),
# the |pred|>=21 bucket came in +5.5 pts under reality at 1.209. Re-fit by OLS (raw ->
# realized) the optimum is ~1.33, which cuts that tail miss to +1.4 pts with flat MAE
# (13.08) — the middle stays within ~1.6 pts. Calibrated to REALIZED results, not to the
# market (the model is line-blind and doesn't beat the closing spread, so matching Vegas
# isn't the goal). DISPLAY_CAP guards the tail (no team projected to win by > this).
# NEWCOMER_R is the floor for a team with no FBS rating history (an FCS/independent
# call-up); such games are shown but NEVER flagged as an upset — no data to back one.
CARD_SCALE, NEWCOMER_R, DISPLAY_CAP = 1.33, -9.0, 50.0

# Spread-aware market anchor (applied in build_card). Empirically the market is EFFICIENT on big
# favorites — CFB 2020-25: 20+ favorites cover 49% ATS, 28+ actually cover 51.6% (realized margin
# within ~1 pt of the line) — and our rating doesn't beat the spread. So a systematic under-market
# lean on blowouts is noise, not signal, and reads like "take the points on every big game". The
# number stays FULLY ours at/below ANCHOR_LO (close/mid games + every Upset Watch game untouched),
# then ramps toward the market from LO->HI, capped at ANCHOR_MAX. Games without a market line keep
# the pure model number.
ANCHOR_LO, ANCHOR_HI, ANCHOR_MAX = 18.0, 30.0, 0.90


def main():
    games = cp.load_games(DB, 2020, 2025)
    if not games:
        print("No games -- run cfb_backfill.py first.", file=sys.stderr)
        return 1
    last = max(g["season"] for g in games)

    final, hfa = season_final_ratings(games, last)
    # The Card: line-blind projections for the UPCOMING week. The preseason strength
    # estimate seeds last season's UNDECAYED final rating with preseason SP+ (see SP_BLEND)
    # so the forward number is credible before any 2026 games exist; CARD_SCALE then
    # de-compresses it. As the season runs, games already played refit toward that seeded
    # prior and the SP+ portion washes out, so a scheduled refresh stays correct. Week
    # auto-advances.
    # 🚨 THE FROZEN PRESEASON VALUE, NOT TODAY'S — see the SP_BLEND block for the measurement.
    # The live endpoint updates in-season, so re-fetching it mid-season seeds the prior with the
    # very results the fit below is about to use again.
    #
    # The fallback is deliberately the OLD behaviour and not "no seed": dropping the seed costs
    # ~9% of MAE (11.5 -> 12.6 on held-out 2026 weeks), which is far worse than the calibration
    # it would fix. Degrade to today's number, say so loudly, and keep the accuracy.
    sp, sp_date = frozen_preseason_sp(CARD_SEASON)
    completed = load_completed(DB, CARD_SEASON)
    if sp:
        print("  preseason SP+: %d teams, frozen %s" % (len(sp), sp_date))
    else:
        sp = fetch_preseason_sp(CARD_SEASON)
        if completed and sp:
            print("  WARNING: no frozen preseason SP+ for %d — falling back to the LIVE endpoint, "
                  "which has updated with %d games already played. The card will lean to "
                  "favourites. Check capture-cfb-preseason.yml ran before week 1."
                  % (CARD_SEASON, len(completed)), file=sys.stderr)
        else:
            # No games played yet, so the live endpoint IS the preseason value.
            print("  preseason SP+: %d teams, live (no games played yet)" % len(sp))
    prior_pre = seed_preseason_prior(final, sp, SP_BLEND)
    # Merge the fit OVER the seeded prior: fit_ratings only returns teams that appear in the
    # completed games, so early in the season most FBS teams are missing from the fit. Without the
    # {**prior_pre, ...} merge they silently fell back to NEWCOMER_R (-9.0), throwing away their
    # SP+ seed — e.g. Miami (true ~+16) got floored to -9 and the card read "Stanford -0.7" for a
    # game the market has at Miami -24.5. Keep every seeded team; override only those that have played.
    cur_ratings = {**prior_pre, **cp.fit_ratings(completed, LAM, CAP, prior_pre)[0]} if completed else prior_pre
    # Rate the FCS opponents too, so FBS-vs-FCS games on the board get a real projection instead of
    # the NEWCOMER_R floor (an empty model column). FBS values win the merge, so nothing about the
    # graded FBS-vs-FBS model changes.
    non_fbs = rate_non_fbs(DB, 2020, last, cur_ratings, hfa)
    cur_ratings = {**non_fbs, **cur_ratings}
    print("  rated %d non-FBS opponents from their own results (FBS ratings untouched)" % len(non_fbs))
    preseason_seeded = bool(sp) and not completed
    card_week = detect_upcoming_week(DB, CARD_SEASON, CARD_WEEK)
    top_set = {t for t, _ in sorted(final.items(), key=lambda kv: kv[1], reverse=True)[:25]}
    scoring = team_scoring(DB, last, DECAY)
    odds = fetch_ncaaf_odds()
    confs = team_conferences(DB, last)
    risers = compute_risers(final, sp)
    ap_poll = fetch_ap_poll(CARD_SEASON, card_week)
    card_games, upsets = build_card(DB, cur_ratings, hfa, CARD_SEASON, card_week, top_set, scoring, odds, confs, risers, ap_poll)

    # Full-season board: build a card for EVERY scheduled week so members can browse the whole
    # season, not just the current slate. Sportsbooks only post lines + props for the near-term
    # games, so future weeks carry our line-blind projection with market fields null — they fill
    # in automatically (~2-3 days out) when books release them and the next refresh runs. We reuse
    # the current AP poll across weeks (the best available ranking for forward matchups).
    conn = sqlite3.connect(DB)
    all_weeks = [w for (w,) in conn.execute(
        f"SELECT DISTINCT {cc.board_week_expr('g')} AS bw FROM games g WHERE g.season=? "
        f"AND g.home_class='fbs' AND g.away_class='fbs' ORDER BY bw", (CARD_SEASON,))]
    conn.close()
    weeks_data = []
    for wk in all_weeks:
        if wk == card_week:
            wg, wu = card_games, upsets
        else:
            wg, wu = build_card(DB, cur_ratings, hfa, CARD_SEASON, wk, top_set, scoring, odds, confs, risers, ap_poll)
        weeks_data.append({"week": int(wk), "games": wg, "upsets": wu})

    ranked = sorted(final.items(), key=lambda kv: kv[1], reverse=True)
    top = [{"rank": i + 1, "team": t, "conf": confs.get(t, ""), "rating": round(r, 1)}
           for i, (t, r) in enumerate(ranked[:25])]

    res, se, ae = cp.walk_forward(games, LAM, CAP, FROM_WEEK, DECAY)
    n = res["n"]
    valid = {
        "games": n,
        "ourSU": round(100.0 * res["ours_su"] / n, 1),
        "eloSU": round(100.0 * res["elo_su"] / n, 1),
        "homeSU": round(100.0 * res["home_su"] / n, 1),
        "ourRMSE": round((se["ours"] / n) ** 0.5, 2),
        "eloRMSE": round((se["elo"] / n) ** 0.5, 2),
    }

    lined = ca.load(DB, 2020, 2024)
    tally = ca.backtest(lined, LAM, CAP, FROM_WEEK, DECAY)
    w, l, p = tally[0.0]
    ats = {"bets": w + l + p, "wins": w, "losses": l,
           "atsPct": round(100.0 * w / (w + l), 1), "breakeven": ca.BREAKEVEN}

    # --- Context: conference strength (avg rating of members) --------------------
    by_conf = {}
    for t, r in final.items():
        c = confs.get(t)
        if c:
            by_conf.setdefault(c, []).append(r)
    conferences = sorted(
        ({"conf": c, "avgRating": round(sum(rs) / len(rs), 1), "teams": len(rs)}
         for c, rs in by_conf.items() if len(rs) >= 3),
        key=lambda d: d["avgRating"], reverse=True)

    cur_scoring, scoring_season, scoring_is_prior = current_scoring(DB, CARD_SEASON)
    print(f"  scoring: {len(cur_scoring)} teams from {scoring_season}"
          f"{' (prior season — no games played yet)' if scoring_is_prior else ''}")

    # --- Value: CFB key numbers (margin distribution) + line-shopping spread ------
    conn = sqlite3.connect(DB)
    margins = [m for (m,) in conn.execute(
        "SELECT ABS(home_points-away_points) FROM games "
        "WHERE home_class='fbs' AND away_class='fbs' AND home_points IS NOT NULL")]
    ng = len(margins)
    from collections import Counter
    mc = Counter(margins)
    NFL_KEY = {3: 15.0, 7: 9.1, 10: 5.8, 14: 4.9}  # published NFL baseline for contrast
    key_numbers = [{"margin": m, "pct": round(100.0 * mc[m] / ng, 1),
                    "nfl": NFL_KEY.get(m)} for m in (3, 7, 10, 14)]
    ranges = [rng for (rng,) in conn.execute(
        "SELECT MAX(spread)-MIN(spread) FROM lines WHERE spread IS NOT NULL "
        "AND provider!='consensus' GROUP BY game_id HAVING COUNT(*)>=2") if rng is not None]
    conn.close()
    book_shop = {"games": len(ranges),
                 "avgRange": round(sum(ranges) / len(ranges), 2),
                 "pctGap1": round(100.0 * sum(1 for r in ranges if r >= 1) / len(ranges))}

    data = {
        "season": last, "seasons": "2020-2025", "hfa": round(hfa, 1),
        "teamsRated": len(final), "top": top, "validation": valid, "ats": ats,
        "context": {"hfa": round(hfa, 1), "conferences": conferences,
                    # Per-team scored/allowed for the Special Considerations block on the model
                    # board (see current_scoring). `scoringSeason` says WHICH season it is, so a
                    # prior-season fallback is never mistaken for this one.
                    "scoring": cur_scoring, "scoringSeason": scoring_season,
                    "scoringIsPrior": scoring_is_prior},
        "value": {"games": ng, "keyNumbers": key_numbers, "bookShop": book_shop},
        "card": {"season": CARD_SEASON, "week": card_week, "preseasonSeeded": preseason_seeded,
                 "games": card_games, "upsets": upsets,
                 # Per-week boards for the whole season (current week duplicated here too).
                 "weeks": weeks_data},
    }
    body = ("// AUTO-GENERATED by cfb_export.py -- do not edit by hand.\n"
            "// Real, out-of-sample numbers from the CFB power rating over data/cfb.db.\n"
            "export type NcaafTeam = { rank: number; team: string; conf: string; rating: number };\n"
            "export type NcaafConf = { conf: string; avgRating: number; teams: number };\n"
            "export type NcaafKeyNum = { margin: number; pct: number; nfl: number };\n"
            "export type NcaafCardGame = { away: string; home: string; neutral: number; conf: string; commence?: string;"
            " apAway?: number | null; apHome?: number | null;"
            " marketSpread: { fav: string; num: number } | null; marketTotal: number | null;"
            " projSpread: { fav: string; num: number }; projTotal: number;"
            " homeRiser: number; awayRiser: number;"
            " pick: { side: string; num: number } | null;"
            " totalLean: { dir: string; num: number } | null; off: boolean;"
            " rated: boolean; crossDiv: boolean; featured: boolean };\n"
            "export type NcaafUpset = { dog: string; matchup: string; spread: string;"
            " modelPct: number; marketPct: number; byPoints: number };\n"
            # Points scored/allowed per game with a national rank, for the Special Considerations
            # block on the model board (see current_scoring).
            "export type NcaafScoring = { off: number; def: number; g: number;"
            " offRank: number; defRank: number };\n"
            "export const NCAAF_MODEL = " + json.dumps(data, indent=2) + " as const;\n"
            # `as const` makes the literal's own team names the only indexable keys, and the board
            # looks a team up by a name off a game row — so widen it once, here.
            "export const NCAAF_SCORING: Record<string, NcaafScoring> ="
            " NCAAF_MODEL.context.scoring;\n")
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(body)
    print(f"Wrote {OUT}")
    print(f"  {last} season: {len(final)} teams rated, HFA {hfa:.1f} pts")
    print(f"  #1 {top[0]['team']} ({top[0]['rating']}), #2 {top[1]['team']} ({top[1]['rating']})")
    print(f"  validation: our SU {valid['ourSU']}% vs Elo {valid['eloSU']}%; "
          f"ATS {ats['atsPct']}% (breakeven {ca.BREAKEVEN})")
    print(f"  context: {len(conferences)} conferences ranked; top {conferences[0]['conf']} "
          f"({conferences[0]['avgRating']})")
    print(f"  value: key# 3={key_numbers[0]['pct']}% 7={key_numbers[1]['pct']}%; "
          f"book spread avg {book_shop['avgRange']} pts, {book_shop['pctGap1']}% gap>=1")
    matched = sum(1 for g in card_games if g["marketSpread"])
    seed_txt = (f"SP+-seeded (blend {SP_BLEND}, {len(sp)} teams)" if preseason_seeded
                else ("carryover (in-season)" if completed else "carryover (no SP+)"))
    print(f"  card: {CARD_SEASON} wk{card_week}, {len(card_games)} games "
          f"({matched} with market lines), {len(upsets)} upset(s); preseason prior: {seed_txt}")
    if upsets:
        u = upsets[0]
        print(f"  top upset: {u['dog']} {u['matchup']} — model {u['modelPct']}% vs market {u['marketPct']}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())

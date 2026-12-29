#!/usr/bin/env python3
"""
17_prop_odds.py -- this week's NFL player-prop prices from OddsPapi (v5 API) -> site/data/nfl_2026_prop_odds.csv

Rebuilt for OddsPapi v5 (https://docs.oddspapi.io): base https://v5.oddspapi.io/en, key sent in the X-API-Key header.
  * The API key is read from the ODDSPAPI_KEY environment variable. NEVER paste it into a file in this repo: the
    repo is public. In GitHub: Settings -> Secrets and variables -> Actions -> New repository secret, name it
    ODDSPAPI_KEY. (The workflow passes it in, see daily_refresh.yml.)
  * MAIN SOURCE (Dec 2026): SportsGameOdds, when SPORTSGAMEODDS_KEY is set. It bills one "object" per GAME however many
    props come back, so a full week costs about 16 of the free plan's 2,500 a month (shared with the NBA app's key).
    OddsPapi is the backup. If both fail, the last good CSV stays and the status file says why.
  * It runs every day (ODDS_RUN_DAYS, Monday=0) and skips if the last good pull was under 1.5 hours ago. ODDS_FORCE=1 always runs.
  * It never overwrites a good CSV with an empty result (props post late; a thin pull should not wipe the page).
  * Extra columns the dashboard reads: stat (normalized stat name), ou (over / under / yes / no), fetched.

Runs as its own workflow step (continue-on-error): if anything here fails, the rest of the refresh is unaffected.

Run it by hand:   RAPIDAPI_KEY=xxxx ODDS_FORCE=1 python3 17_prop_odds.py   (or ODDSPAPI_KEY=... for the direct oddspapi.io API)
"""
import csv
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

import requests

from nfl_common import SEASON, PROCESSED_DIR

# Two ways in. RapidAPI (RAPIDAPI_KEY set): host odds-api1.p.rapidapi.com, key in x-rapidapi-key. Direct (ODDSPAPI_KEY): v5.oddspapi.io.
RAPID_HOST = os.environ.get("ODDS_RAPIDAPI_HOST", "odds-api1.p.rapidapi.com").strip()
USE_RAPID = bool(os.environ.get("RAPIDAPI_KEY", "").strip())
BASE_URL = f"https://{RAPID_HOST}" if USE_RAPID else "https://v5.oddspapi.io/en"
WANT_BOOKS = [b.strip() for b in os.environ.get("ODDS_BOOKS", "fanduel,draftkings").split(",") if b.strip()]
DAYS_AHEAD = int(os.environ.get("ODDS_DAYS_AHEAD", "7"))
RUN_DAYS = {int(x) for x in os.environ.get("ODDS_RUN_DAYS", "0,1,2,3,4,5,6").split(",") if x.strip().isdigit()}
MIN_HOURS_BETWEEN_RUNS = 1.5
OUT_FILE = PROCESSED_DIR / f"nfl_{SEASON}_prop_odds.csv"
STATUS_FILE = PROCESSED_DIR / f"nfl_{SEASON}_prop_odds_status.csv"   # one row: what the last real attempt did and why
FIELDS = ["game", "kickoff", "player", "market", "stat", "line", "side", "ou", "decimal_odds", "american_odds",
          "book", "active", "fetched"]

calls_used = 0
_KEY = ""


def api_get(endpoint, **params):
    """GET one v5 endpoint. The key goes in a header so it never lands in a URL or a log line."""
    global calls_used
    params = {k: v for k, v in params.items() if v is not None}
    for attempt in (1, 2):
        hdrs = {"x-rapidapi-key": _KEY, "x-rapidapi-host": RAPID_HOST} if USE_RAPID else {"X-API-Key": _KEY}
        resp = requests.get(f"{BASE_URL}/{endpoint}", params=params, headers=hdrs, timeout=40)
        calls_used += 1
        print(f"[prop odds] GET /{endpoint} {({k: v for k, v in params.items() if k != 'playerIds'})} -> HTTP {resp.status_code}")
        if resp.status_code == 429 and attempt == 1:
            try:
                wait = float(resp.json().get("error", {}).get("retryAfterSec", 5))
            except Exception:
                wait = 5
            time.sleep(min(wait, 30) + 0.5)
            continue
        break
    if not resp.ok:
        raise requests.HTTPError(f"HTTP {resp.status_code} on /{endpoint}: {resp.text[:300]}", response=resp)
    time.sleep(0.3)
    return resp.json()


def to_american(dec):
    try:
        dec = float(dec)
    except (TypeError, ValueError):
        return ""
    if dec <= 1:
        return ""
    return f"+{round((dec - 1) * 100)}" if dec >= 2 else str(round(-100 / (dec - 1)))


# Market name -> the stat names the dashboard uses. Order matters: the combined markets are tested first.
STAT_PATTERNS = [
    (r"pass\w*\W+(?:\+|and|&)\W*rush", "Pass + Rush Yards"),
    (r"rush\w*\W+(?:\+|and|&)\W*rec", "Rush + Rec Yards"),
    (r"(?:any\s?time|anytime|first|last)\W+(?:td|touchdown)|to score a touchdown|touchdown scorer", "Any TD"),
    (r"pass\w*\W+(?:td|touchdown)", "Pass TD"),
    (r"rush\w*\W+(?:td|touchdown)", "Rush TD"),
    (r"rec\w*\W+(?:td|touchdown)", "Receiving TD"),
    (r"interception", "Interceptions"),
    (r"reception", "Receptions"),
    (r"pass\w*\W+y", "Pass Yards"),
    (r"rush\w*\W+y", "Rush Yards"),
    (r"rec\w*\W+y", "Receiving Yards"),
]


def normalize_stat(market_name):
    n = str(market_name or "").lower()
    for pat, stat in STAT_PATTERNS:
        if re.search(pat, n):
            if stat == "Any TD" and re.search(r"first|last", n) and not re.search(r"any\s?time|anytime", n):
                return ""  # first/last scorer is a different bet from "anytime"
            return stat
    return ""


def normalize_ou(side):
    s = str(side or "").strip().lower()
    for word in ("over", "under", "yes", "no"):
        if s.startswith(word):
            return word
    return ""


def start_epoch(v):
    """startTime comes as epoch seconds in one version and an ISO string in another."""
    if v in (None, ""):
        return 0
    try:
        n = float(v)
        return int(n / 1000) if n > 1e11 else int(n)
    except (TypeError, ValueError):
        try:
            return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())
        except ValueError:
            return 0


def normalize_odds(data):
    """Return ({book: {key: quote}}, {playerId: name}) from either response layout.
    v5: data['odds'][book][key] = {marketId, outcomeId, playerId, price, ...}
    v4: data['bookmakerOdds'][book]['markets'][marketId]['outcomes'][outcomeId]['players'][playerId] = {price, active, playerName}"""
    names = {}
    if isinstance(data, dict) and isinstance(data.get("odds"), dict):
        return data["odds"], names
    out = {}
    for book, bk in ((data or {}).get("bookmakerOdds") or {}).items():
        quotes = out.setdefault(book, {})
        for mid, md in (bk.get("markets") or {}).items():
            for oid, od in (md.get("outcomes") or {}).items():
                for pid, pl in (od.get("players") or {}).items():
                    if not isinstance(pl, dict) or str(pid) in ("0", ""):
                        continue
                    if pl.get("playerName"):
                        names[int(pid)] = pl["playerName"]
                    quotes[f"{mid}:{oid}:{pid}"] = {"marketId": int(mid), "outcomeId": int(oid), "playerId": int(pid), "price": pl.get("price"),
                                                    "priceAmerican": None, "active": pl.get("active", True), "marketActive": True}
    return out, names


def flip_name(name):
    """OddsPapi lists players as 'Last, First'; the dashboard uses 'First Last'."""
    name = str(name or "").strip()
    if "," in name:
        last, first = [x.strip() for x in name.split(",", 1)]
        return f"{first} {last}".strip()
    return name


def build_rows(fixture_odds, markets, players, fetched):
    """fixture_odds: list of (game label, kickoff iso, odds dict book -> {key -> quote})."""
    outcome_names = {}
    for m in markets.values():
        for o in m.get("outcomes", []) or []:
            outcome_names[o.get("outcomeId")] = o.get("outcomeName")
    rows = []
    for game, kickoff, odds in fixture_odds:
        for book, quotes in (odds or {}).items():
            if book not in WANT_BOOKS:      # only the books you asked for, even if the API sends more
                continue
            for _k, q in (quotes or {}).items():
                pid = q.get("playerId") or 0
                if not pid:
                    continue
                m = markets.get(q.get("marketId"))
                if not m or not m.get("playerProp"):
                    continue
                price = q.get("price")
                side = outcome_names.get(q.get("outcomeId"), "")
                am = q.get("priceAmerican")
                rows.append({
                    "game": game, "kickoff": kickoff, "player": flip_name(players.get(pid, "")), "market": m.get("marketName") or "",
                    "stat": normalize_stat(m.get("marketName")), "line": "" if m.get("handicap") in (None, 0, 0.0) else m.get("handicap"),
                    "side": side, "ou": normalize_ou(side), "decimal_odds": price,
                    "american_odds": (f"{am:+d}" if isinstance(am, int) else to_american(price)),
                    "book": book, "active": bool(q.get("active", True) and q.get("marketActive", True)), "fetched": fetched,
                    "_main": q.get("mainLine"),
                })
    for r in rows:
        r.pop("_main", None)
    return [r for r in rows if r["player"]]


def write_status(outcome, detail="", games="", rows="", calls=""):
    """The dashboard's Prop Prices tab shows this, so you can see why there are no prices without opening the Actions log."""
    detail = re.sub(r"\s+", " ", WHY_BACKUP + str(detail))[:600]
    with open(STATUS_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ran_at", "outcome", "detail", "games", "rows", "calls"])
        w.writerow([datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), outcome, detail, games, rows, calls])
    print(f"[prop odds] {outcome}: {detail}")


def should_run():
    if os.environ.get("ODDS_FORCE") == "1":
        return True
    if date.today().weekday() not in RUN_DAYS:
        print(f"Not a prop-odds day (today is weekday {date.today().weekday()}, runs on {sorted(RUN_DAYS)}). "
              f"Set ODDS_FORCE=1 to run anyway. Keeping the existing file.")
        return False
    last = last_good_pull()   # from the status file: in GitHub Actions every checkout makes the CSV look brand new
    if last is not None:
        age_h = (datetime.now(timezone.utc) - last).total_seconds() / 3600
        if age_h < MIN_HOURS_BETWEEN_RUNS:
            print(f"Prop odds were refreshed {age_h:.1f}h ago; skipping to save requests.")
            return False
    return True


def last_good_pull():
    """When the last successful pull ran (from the status file -- file dates reset on every checkout)."""
    try:
        with open(STATUS_FILE, newline="", encoding="utf-8") as f:
            row = next(csv.DictReader(f))
        if row.get("outcome") != "ok":
            return None
        return datetime.strptime(row["ran_at"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
    except Exception:
        return None


# ---------------------------------------------------------------- SportsGameOdds (one object per game, props included)
SGO_URL = os.environ.get("SGO_BASE_URL", "https://api.sportsgameodds.com/v2").rstrip("/")
SGO_STATS = {   # statID -> (the dashboard's stat name, readable market name)
    "passing_yards": ("Pass Yards", "Player Pass Yards"), "rushing_yards": ("Rush Yards", "Player Rush Yards"),
    "receiving_yards": ("Receiving Yards", "Player Receiving Yards"), "receiving_receptions": ("Receptions", "Player Receptions"),
    "passing+rushing_yards": ("Pass + Rush Yards", "Player Pass + Rush Yards"), "rushing+receiving_yards": ("Rush + Rec Yards", "Player Rush + Rec Yards"),
    "passing_touchdowns": ("Pass TD", "Player TD Passes"), "rushing_touchdowns": ("Rush TD", "Player Rush TD"),
    "receiving_touchdowns": ("Receiving TD", "Player Receiving TD"), "passing_interceptions": ("Interceptions", "Player Interceptions"),
    "touchdowns": ("Any TD", "Player To Score TD"),
}


class SGOError(Exception):
    """Something the backup source should take over for."""


def sgo_get(path, key, **params):
    global calls_used
    for attempt in (1, 2):
        try:
            resp = requests.get(f"{SGO_URL}/{path}", params=params, headers={"x-api-key": key}, timeout=60)
        except requests.RequestException as e:
            if attempt == 1:
                time.sleep(3)
                continue
            raise SGOError(f"could not reach SportsGameOdds ({type(e).__name__})")
        calls_used += 1
        print(f"[prop odds] GET SportsGameOdds /{path} -> HTTP {resp.status_code}")
        if (resp.status_code == 429 or resp.status_code >= 500) and attempt == 1:
            time.sleep(float(os.environ.get("SGO_RETRY_WAIT", "65")) if resp.status_code == 429 else 5)   # the free limit is per minute
            continue
        break
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not resp.ok or body.get("success") is False:
        err = SGOError(f"HTTP {resp.status_code}: {str(body.get('error') or resp.text)[:220]}")
        err.status = resp.status_code
        raise err
    return body


def american_to_decimal(v):
    try:
        a = float(str(v).replace("+", ""))
    except (TypeError, ValueError):
        return None
    if abs(a) < 100:
        return None
    return round(1 + (a / 100 if a > 0 else 100 / -a), 4)


def plain_name(name):
    """A name with or without accents has to match the box scores the same way as before."""
    import unicodedata
    return unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().strip()


def sgo_rows(events, fetched, books):
    """SportsGameOdds events -> the same rows build_rows() makes. Returns (rows, statIDs we don't use)."""
    rows, unknown = [], set()
    for ev in events:
        teams = ev.get("teams") or {}
        nm = lambda side: ((teams.get(side) or {}).get("names") or {}).get("long") or (teams.get(side) or {}).get("teamID") or side
        ts = start_epoch((ev.get("status") or {}).get("startsAt"))
        kickoff = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%MZ") if ts else ""
        game, people = f"{nm('home')} vs {nm('away')}", ev.get("players") or {}
        for odd in (ev.get("odds") or {}).values():
            pid = odd.get("playerID") or odd.get("statEntityID")
            if pid in (None, "", "all", "home", "away") or odd.get("periodID") != "game" or odd.get("cancelled"):
                continue
            side, bet = str(odd.get("sideID") or "").lower(), odd.get("betTypeID")
            if bet not in ("ou", "yn") or side not in ("over", "under", "yes", "no"):
                continue
            who = people.get(pid) or {}
            player = plain_name(who.get("name") or f"{who.get('firstName') or ''} {who.get('lastName') or ''}")
            if not player:   # JOSH_ALLEN_1_NFL -> Josh Allen
                player = " ".join(w.capitalize() for w in re.sub(r"_\d+_[A-Z]+$", "", str(pid)).split("_"))
            stat, market = SGO_STATS.get(odd.get("statID"), ("", ""))
            if not stat:
                unknown.add(str(odd.get("statID")))
                continue
            binary = stat == "Any TD"   # anytime scorer comes as yes/no, or as over/under 0.5 touchdowns
            if binary:
                side = {"over": "yes", "under": "no"}.get(side, side)
            elif bet != "ou":
                continue
            seen = set()
            for book, q in (odd.get("byBookmaker") or {}).items():
                if book not in books or not isinstance(q, dict):
                    continue
                alts = q.get("altLines") or []
                for one in [q] + list(alts.values() if isinstance(alts, dict) else alts):   # the main line first, then alternates
                    if not isinstance(one, dict):
                        continue
                    dec, line = american_to_decimal(one.get("odds")), one.get("overUnder")
                    if dec is None or one.get("available") is False:
                        continue
                    try:
                        line = None if line in (None, "") else float(line)
                    except (TypeError, ValueError):
                        continue
                    if binary:
                        if line not in (None, 0.5):      # over 1.5 touchdowns is "2+", a different bet from anytime
                            continue
                        line = ""
                    elif line is None:
                        continue
                    if (book, line) in seen:
                        continue
                    seen.add((book, line))
                    rows.append({"game": game, "kickoff": kickoff, "player": player, "market": ("" if binary else "Over Under ") + market, "stat": stat,
                                 "line": line, "side": side.capitalize(), "ou": side, "decimal_odds": dec, "american_odds": to_american(dec),
                                 "book": book, "active": True, "fetched": fetched})
    return rows, unknown


def pull_sgo(key):
    """One pull. Returns (rows, note, number of games). Raises SGOError when the backup should be tried."""
    now = datetime.now(timezone.utc)
    stamp = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
    base = {"leagueID": "NFL", "oddsAvailable": "true", "started": "false", "bookmakerID": ",".join(WANT_BOOKS), "limit": 25,
            "startsAfter": stamp(now), "startsBefore": stamp(now + timedelta(days=DAYS_AHEAD)), "includeAltLines": "true"}
    events, cursor, note = [], None, ""
    while True:
        prm = dict(base, **({"cursor": cursor} if cursor else {}))
        try:
            body = sgo_get("events", key, **prm)
        except SGOError as e:
            if events:                         # a later page failed: keep the games we have
                note = f" Stopped early: {e}."
                break
            if getattr(e, "status", None) in (400, 403) and "includeAltLines" in base:
                print(f"[prop odds] alternate lines refused ({e}); asking for main lines only")
                base.pop("includeAltLines")
                note = " Main lines only: the plan refused alternate lines."
                continue
            if getattr(e, "status", None) == 404:   # some plans answer an empty slate this way
                break
            raise
        page = body.get("data") or []
        events += page
        cursor = body.get("nextCursor")
        if not page or not cursor or len(events) >= 60:
            break
    rows, unknown = sgo_rows(events, now.strftime("%Y-%m-%dT%H:%MZ"), set(WANT_BOOKS))
    got = sorted({r["book"] for r in rows})
    missing = [b for b in WANT_BOOKS if b not in got]
    left = ""
    try:                                       # free to ask; tells you how much of the month is left
        m = (((sgo_get("account/usage", key).get("data") or {}).get("rateLimits") or {}).get("per-month")) or {}
        used = next((v for k, v in m.items() if re.search(r"(entit|object)", k, re.I) and re.search(r"(current|used)", k, re.I)), None)
        top = next((v for k, v in m.items() if re.search(r"(entit|object)", k, re.I) and re.search(r"max", k, re.I)), None)
        if used is not None:
            left = f" Used {used} of {top} this month."
    except Exception:
        pass
    note = (f"SportsGameOdds: {len(rows)} prices from {len(got)} books, {len(events)} games." + (f" No prices from {', '.join(missing)}." if rows and missing else "")
            + note + left + (f" Not used: {'; '.join(sorted(unknown)[:8])}." if unknown else ""))
    return rows, note, len(events)


def save(rows, note, games):
    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    write_status("ok", note, games=games, rows=len(rows), calls=calls_used)


WHY_BACKUP = ""   # why the main source was skipped, so a failing backup does not hide the real reason


def main():
    """SportsGameOdds first, OddsPapi if that can't deliver."""
    global WHY_BACKUP
    key = os.environ.get("SPORTSGAMEODDS_KEY", "").strip()
    if not key:
        return main_oddspapi()
    if not should_run():
        return 0
    try:
        rows, note, games = pull_sgo(key)
    except SGOError as e:
        why = f"SportsGameOdds failed: {e}"
    else:
        if rows:
            save(rows, note, games)
            return 0
        if not games:
            write_status("no games", "SportsGameOdds has no upcoming NFL games with odds in the next " + str(DAYS_AHEAD) + " days.", games=0, calls=calls_used)
            return 0
        why = "SportsGameOdds listed games but no player props yet"
    print(f"[prop odds] {why}")
    if not (os.environ.get("RAPIDAPI_KEY", "").strip() or os.environ.get("ODDSPAPI_KEY", "").strip()):
        write_status("api error" if "failed" in why else "no props", why + ". No backup key is set, so the last good prices stay.", calls=calls_used)
        return 1 if "failed" in why else 0
    print("[prop odds] trying the backup, OddsPapi")
    WHY_BACKUP = why + ". Backup (OddsPapi): "
    return main_oddspapi()


def main_oddspapi():
    global _KEY
    _KEY = (os.environ.get("RAPIDAPI_KEY", "") or os.environ.get("ODDSPAPI_KEY", "")).strip()
    print(f"[prop odds] starting. via {'RapidAPI ' + RAPID_HOST if USE_RAPID else 'oddspapi.io direct'}. key present: {bool(_KEY)} (length {len(_KEY)}), force: {os.environ.get('ODDS_FORCE')!r}")
    if not _KEY:
        write_status("no key", "No key reached the workflow. Add RAPIDAPI_KEY as a repository secret (Settings, Secrets and variables, Actions, Repository secrets) and make sure the NEW daily_refresh.yml is in .github/workflows/ so it is passed to the step.")
        return 0
    if not should_run():
        return 0

    # American football is sport 14 and the NFL is tournament 31 in OddsPapi. Look them up when the API offers it, else use those.
    sport_id, tournament_id = 14, 31
    try:
        sports = api_get("sports")
        sport_id = next((s["sportId"] for s in sports if "american football" in str(s.get("sportName", "")).lower()), sport_id)
        tournaments = api_get("tournaments", sportId=sport_id)
        nfl = [t for t in tournaments if str(t.get("tournamentName", "")).strip().lower() == "nfl"] or \
              [t for t in tournaments if "nfl" in str(t.get("tournamentSlug", "")).lower() and "ncaa" not in str(t.get("tournamentSlug", "")).lower()]
        if nfl:
            tournament_id = nfl[0]["tournamentId"]
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code in (401, 403, 429):
            write_status("api error", f"{e}. 401/403: the key was rejected (check it is the RapidAPI key for this API and that you are subscribed). 429: request limit used up.", calls=calls_used)
            return 1
        print(f"[prop odds] sport/tournament lookup unavailable ({e}); using sport 14, tournament 31")
    print(f"[prop odds] sport {sport_id}, tournament {tournament_id}")

    # Only ask for books that actually publish player props.
    books = []
    try:
        listed = api_get("bookmakers", playerProps="true")
        avail = {b.get("slug") for b in listed if b.get("active", True)}
        books = [b for b in WANT_BOOKS if b in avail]
        print(f"[prop odds] player-prop books available: {sorted(avail)[:40]}; using {books}")
    except Exception as e:
        print(f"[prop odds] couldn't list bookmakers ({e}); asking for the default list")
        books = WANT_BOOKS
    if not books:
        write_status("no books", "None of the wanted books offer player props on your plan. Available: " + ", ".join(sorted(avail)[:30]) + ". Set ODDS_BOOKS to pick others.", calls=calls_used)
        return 0
    book_param = ",".join(books)

    now = int(time.time())
    iso_from, iso_to = date.today().isoformat(), (date.today() + timedelta(days=DAYS_AHEAD + 1)).isoformat()
    fixtures = None
    errors = []
    styles = [("fixtures", {"sportId": sport_id, "tournamentId": tournament_id, "startTimeFrom": now - 3600, "startTimeTo": now + DAYS_AHEAD * 86400}),
              ("fixtures", {"sportId": sport_id, "tournamentId": tournament_id, "from": iso_from, "to": iso_to}),
              ("fixtures", {"sportId": sport_id, "tournamentId": tournament_id}),
              ("fixtures", {"tournamentId": tournament_id}),
              ("fixtures", {"sportId": sport_id}),
              ("fixtures", {})]
    for path, prm in styles:
        try:
            fixtures = api_get(path, **prm)
            if isinstance(fixtures, dict):   # some wrappers nest the list
                fixtures = next((v for v in fixtures.values() if isinstance(v, list)), [])
            break
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code in (401, 403, 429):
                write_status("api error", f"/fixtures -> {e}", calls=calls_used)
                return 1
            errors.append(f"{sorted(prm)} -> {str(e)[:160]}")
            print(f"[prop odds] /fixtures rejected {sorted(prm)} ({e}); trying the next style")
    if fixtures is None:
        write_status("api error", "/fixtures rejected every request. Errors: " + " | ".join(errors[:3]) + f" (host {RAPID_HOST if USE_RAPID else 'direct'}, sport {sport_id}, tournament {tournament_id})", calls=calls_used)
        return 1
    window_end = now + DAYS_AHEAD * 86400
    games = []
    for f in fixtures:
        ts = start_epoch(f.get("startTime"))
        st = (f.get("status") or {}).get("statusId", 0)
        if st not in (0, 1):
            continue
        if ts and not (now - 3600 <= ts <= window_end):
            continue
        games.append(f)
    print(f"{len(games)} NFL fixtures in the next {DAYS_AHEAD} days")
    if not games:
        write_status("no games", f"{len(fixtures)} fixtures came back for the NFL (tournament {tournament_id}), none upcoming in the next {DAYS_AHEAD} days.", games=0, calls=calls_used)
        return 0

    fixture_odds = []
    players = {}   # playerId -> name, filled from the odds when they carry names, else from /players
    for g in games:
        parts = g.get("participants") or {}
        label = f"{parts.get('participant1Name')} vs {parts.get('participant2Name')}"
        ts = start_epoch(g.get("startTime"))
        kickoff = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%MZ") if ts else ""
        try:
            data = api_get("fixtures/odds", fixtureId=g["fixtureId"], bookmakers=book_param)   # all lines; the dashboard hides alternates
        except requests.HTTPError as e:
            print(f"  skipped {label} ({e})")
            continue
        odds, names = normalize_odds(data)
        players.update(names)
        fixture_odds.append((label, kickoff, odds))

    mk = api_get("markets", sportId=sport_id)
    markets = {m["marketId"]: m for m in mk}

    needed = sorted({q.get("playerId") for _, _, o in fixture_odds for qs in o.values() for q in qs.values() if q.get("playerId")})
    for i in range(0, len(needed), 150):
        chunk = [n for n in needed[i:i + 150] if n not in players]
        if not chunk:
            continue
        try:
            for pl in api_get("players", playerIds=",".join(map(str, chunk))):
                players[pl["playerId"]] = pl.get("playerName")
        except requests.HTTPError as e:
            print(f"  player lookup failed for a chunk ({e})")

    fetched = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    rows = build_rows(fixture_odds, markets, players, fetched)
    if not rows:
        total = sum(len(qs) for _, _, o in fixture_odds for qs in o.values())
        pp = sum(1 for _, _, o in fixture_odds for qs in o.values() for q in qs.values() if q.get("playerId"))
        write_status("no props", f"{len(games)} games, {total} prices came back, {pp} were player prices, none usable. Props often post later in the week (try again closer to game day). Books asked: {book_param}.", games=len(games), rows=0, calls=calls_used)
        return 0
    with open(OUT_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    unknown = sorted({r["market"] for r in rows if not r["stat"]})
    print(f"Saved {len(rows)} prop lines to {OUT_FILE.name} ({calls_used} API calls)")
    write_status("ok", f"{len(rows)} prices from {len({r['book'] for r in rows})} books. {len(unknown)} market types not mapped to a stat." + (" Unmapped: " + "; ".join(map(str, unknown[:8])) if unknown else ""), games=len(games), rows=len(rows), calls=calls_used)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # non-critical step: report and move on
        try:
            write_status("crashed", f"{type(exc).__name__}: {exc}", calls=calls_used)
        except Exception:
            pass
        print(f"Prop odds step failed: {exc}", file=sys.stderr)
        sys.exit(1)

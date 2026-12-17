"""The Yahoo read path, from the website with Will's login cookie.

Yahoo gated the Fantasy Sports API behind an approval queue in 2026 (verified 2026-09-15:
sports.yahoo.com/developer/access; even approved access is read-only). So every league
fact comes from the HTML pages below, parsed with `yhtml`. `yahoo_api.py` stays on disk,
retired, in case the application is approved.

Secrets (2026-12-16 rework, because every pasted cookie died in 6 to 9 days):
  `.secrets/yahoo_cookie.txt`   the SEED: the raw `Cookie:` header Will copies from a logged-in
                                browser request to football.fantasysports.yahoo.com.
  `.secrets/yahoo_cookies.json` the LIVE JAR, written by this module. Every Set-Cookie Yahoo
                                returns on a good page (rotated T/Y/A1S/GUC...) is saved here,
                                so the session refreshes itself instead of aging out.
A seed newer than the jar wins (Will pasted a fresh one): the jar is rebuilt from it.
`python -m nfl.yahoo_web keepalive` (launchd `nfl-keepalive`, daily) touches the league page,
saves the jar and writes a `runs` row, so /status knows the cookie state every day.
A dead cookie raises CookieDead. Values are never logged; only cookie names.

Pages (all under https://football.fantasysports.yahoo.com/f1/{league}):
  /                          standings table: team_id + name for every team; current week
  /settings                  league name, scoring modifiers, roster positions
  /{team}/team?week=N        one roster for one week: slot, player, bye, actual, projected
  /players?status=ALL&pos=P&stat1=S_PW_N   every player, projected points for week N
  /players?status=ALL&pos=P&stat1=S_W_N    every player, actual points for week N

player_key is `p.{yahoo_id}`; the API game-key prefix is not on the site and not needed.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from http.cookiejar import Cookie

import requests
from requests.cookies import RequestsCookieJar, create_cookie

from .common import LEAGUE_ID, REPO, SECRETS, log, now_utc, read_secret_text
from . import yhtml

COOKIE_FILE = "yahoo_cookie.txt"   # the seed Will pastes
JAR_FILE = "yahoo_cookies.json"    # the live jar this module keeps current
BASE = f"https://football.fantasysports.yahoo.com/f1/{LEAGUE_ID}"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
PAGE = 25
# players-list depth per position group: rostered players in an 8-team league plus a
# free-agent tail deep enough for waiver questions
DEPTH = {"O": 400, "K": 40, "DEF": 32}
PAUSE_S = 1.0  # between page fetches; be a polite browser

_pid = re.compile(r'data-ys-playerid="(\d+)"')
_name = re.compile(r'<a[^>]*class="[^"]*\bname\b[^"]*"[^>]*title="([^"]*)"')
_teampos = re.compile(r'<span class="Fz-xxs">([^<]*)</span>')
_status = re.compile(r'class="ysf-game-status[^"]*"[^>]*>(.*?)</div>', re.S)
_num = re.compile(r"-?\d+(?:\.\d+)?")
_team_link = re.compile(rf'href="/f1/{LEAGUE_ID}/(\d+)"')
_cur_week = re.compile(r"week=(\d+)[^']*'\s+selected\s*>\s*Week\s+\d+\s*<")


class CookieDead(RuntimeError):
    fatal = True  # common.retry raises it at once instead of retrying


COOKIE_ERROR = "cookie dead"  # every job's runs.error starts with this when the cookie is the cause


# ------------------------------------------------------------ cookie jar

def _seed_jar() -> RequestsCookieJar:
    raw = read_secret_text(COOKIE_FILE)
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()
    if not raw or raw.startswith("["):
        raise CookieDead("cookie file is empty or still the placeholder")
    jar = RequestsCookieJar()
    for part in raw.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name:
            jar.set_cookie(create_cookie(name, value, domain=".yahoo.com", path="/"))
    if not len(jar):
        raise CookieDead("cookie file holds no name=value pairs")
    return jar


def _cookie_to_dict(c: Cookie) -> dict:
    return {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
            "expires": c.expires, "secure": c.secure,
            "rest": {k: v for k, v in getattr(c, "_rest", {}).items() if isinstance(v, (str, type(None)))}}


def load_jar():
    """(jar, seed_mtime). The jar file wins unless the seed file is newer than its seed."""
    seed = SECRETS / COOKIE_FILE
    jp = SECRETS / JAR_FILE
    seed_mtime = seed.stat().st_mtime if seed.exists() else 0.0
    if jp.exists():
        try:
            d = json.loads(jp.read_text(encoding="utf-8"))
            if float(d.get("seed_mtime", 0)) >= seed_mtime:
                jar = RequestsCookieJar()
                for c in d.get("cookies", []):
                    jar.set_cookie(create_cookie(
                        c["name"], c["value"], domain=c["domain"], path=c.get("path") or "/",
                        expires=c.get("expires"), secure=bool(c.get("secure")), rest=c.get("rest") or {}))
                jar.clear_expired_cookies()
                if len(jar):
                    return jar, float(d.get("seed_mtime", 0))
        except (ValueError, KeyError, TypeError) as e:
            log.warning("yahoo_web: jar file unreadable (%s); reseeding from %s", e, COOKIE_FILE)
    return _seed_jar(), seed_mtime


def save_jar(jar, seed_mtime: float) -> None:
    """Atomic, 0600. Called only after a page that was NOT a login redirect, so a hiccup at
    Yahoo can never overwrite a good session with a logged-out one."""
    jp = SECRETS / JAR_FILE
    tmp = jp.with_suffix(".json.tmp")
    data = {"seed_mtime": seed_mtime, "saved_at": now_utc(),
            "cookies": [_cookie_to_dict(c) for c in jar]}
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, jp)


def _snapshot(jar) -> dict:
    return {(c.domain, c.path, c.name): (c.value, c.expires) for c in jar}


def player_key(yahoo_id) -> str:
    return f"p.{int(yahoo_id)}"


def _float(t: str):
    m = _num.search(t or "")
    return float(m.group(0)) if m else None


def _dump(body: str, why: str) -> None:
    p = REPO / "cache"
    p.mkdir(exist_ok=True)
    (p / "yahoo_web_fail.html").write_text(body, encoding="utf-8")
    log.error("yahoo_web: %s; page saved to %s", why, p / "yahoo_web_fail.html")


def parse_player_cell(cell) -> dict:
    """The player cell shared by roster and players-list tables."""
    h = cell.html
    m = _pid.search(h)
    if not m:
        return {}
    name = _name.search(h)
    tp = _teampos.search(h)
    team = pos = None
    if tp:
        parts = [x.strip() for x in tp.group(1).split(" - ")]
        if len(parts) == 2:
            team, pos = parts[0].upper(), parts[1]
    st = _status.search(h)
    return {
        "yahoo_id": int(m.group(1)), "player_key": player_key(m.group(1)),
        "name": name.group(1).strip() if name else None,
        "team": team, "pos": pos,
        "game_status": yhtml.text_of(st.group(1)) if st else None,
    }


class YahooWeb:
    def __init__(self, league_id: int = None):
        self.base = f"https://football.fantasysports.yahoo.com/f1/{league_id or LEAGUE_ID}"
        # The cookies ride in the session jar, never a static Cookie header: a static header
        # overrides the jar, so every Set-Cookie Yahoo sent was dropped and the session aged
        # out in about a week (root cause found 2026-12-16).
        jar, self._seed_mtime = load_jar()
        self.s = requests.Session()
        self.s.cookies = jar
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
                               "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        self._n = 0
        self.refreshed = set()  # cookie names Yahoo rotated during this process

    def get(self, path: str, params: dict = None) -> str:
        if self._n:
            time.sleep(PAUSE_S)
        self._n += 1
        before = _snapshot(self.s.cookies)
        r = self.s.get(f"{self.base}{path}", params=params, timeout=60, allow_redirects=True)
        if "login.yahoo.com" in r.url or "guce.yahoo.com" in r.url or r.status_code in (401, 403):
            raise CookieDead(f"redirected to login ({r.url[:60]}); cookie is dead")
        r.raise_for_status()
        after = _snapshot(self.s.cookies)
        changed = {k[2] for k, v in after.items() if before.get(k) != v}
        if changed or self._n == 1:
            self.refreshed |= changed
            try:
                save_jar(self.s.cookies, self._seed_mtime)
            except OSError as e:  # never fail a data pull over the jar write
                log.warning("yahoo_web: could not save cookie jar: %s", e)
            if changed:
                log.info("yahoo_web: Yahoo refreshed cookies %s; jar saved", ",".join(sorted(changed)))
        return r.text

    # ------------------------------------------------------------ league

    def standings(self) -> dict:
        """{'current_week': N, 'teams': [{team_id, team_name}]}"""
        body = self.get("")
        t = yhtml.find_table(yhtml.tables(body), id="standingstable")
        if not t:
            _dump(body, "no standingstable")
            raise RuntimeError("standings table not found")
        teams = []
        for row in t["rows"]:
            if row[0].tag != "td" or len(row) < 2:
                continue
            m = _team_link.search(row[1].html)
            if m:
                teams.append({"team_id": int(m.group(1)), "team_name": row[1].text})
        m = _cur_week.search(body)
        return {"current_week": int(m.group(1)) if m else None, "teams": teams}

    def current_week(self) -> int:
        body = self.get("/1")
        m = _cur_week.search(body)
        if not m:
            _dump(body, "no selected week option")
            raise RuntimeError("current week not found")
        return int(m.group(1))

    def settings(self) -> dict:
        body = self.get("/settings")
        ts = yhtml.tables(body)
        st = yhtml.find_table(ts, id="settings-table")
        mod = yhtml.find_table(ts, id="settings-stat-mod-table")
        if not st or not mod:
            _dump(body, "settings tables missing")
            raise RuntimeError("settings tables not found")
        kv = {r[0].text.rstrip(":"): r[1].text for r in st["rows"] if len(r) >= 2 and r[0].tag == "td"}
        scoring, group = {}, None
        for r in mod["rows"]:
            if len(r) < 2:
                continue
            if r[0].tag == "th":
                group = r[0].text
                continue
            scoring[f"{group}: {r[0].text.replace(' Yahoo Default', '')}"] = r[1].text
        slots = [x.strip() for x in kv.get("Roster Positions", "").split(",") if x.strip()]
        return {"name": kv.get("League Name"), "settings": kv, "scoring": scoring, "roster_slots": slots}

    # ------------------------------------------------------------ rosters

    def roster(self, team_id: int, week: int) -> list:
        """One team, one week: slot, player, bye, act_pts (Fan Pts), proj_pts, game_status."""
        body = self.get(f"/{team_id}/team", {"week": week})
        ts = yhtml.tables(body)
        out = []
        for tid in ("statTable0", "statTable1", "statTable2"):
            t = yhtml.find_table(ts, id=tid)
            if not t:
                continue
            hi = yhtml.header_index(t["rows"], "Pos", "Bye", "Fan Pts", "Proj Pts")
            if "Fan Pts" not in hi:
                _dump(body, f"{tid}: no Fan Pts header")
                raise RuntimeError(f"roster table {tid} layout changed")
            for row in t["rows"]:
                if row[0].tag != "td" or len(row) <= hi["Proj Pts"]:
                    continue
                p = {}
                for c in row[:4]:  # the current week adds an "Edit" column before the player
                    p = parse_player_cell(c)
                    if p:
                        break
                if not p:
                    continue  # empty slot
                bye = _float(row[hi["Bye"]].text)
                p.update({
                    "slot": row[hi["Pos"]].text,
                    "bye_week": int(bye) if bye else None,
                    "act_pts": _float(row[hi["Fan Pts"]].text),
                    "proj_pts": _float(row[hi["Proj Pts"]].text),
                })
                out.append(p)
        if not out:
            _dump(body, f"team {team_id} week {week}: no roster rows")
            raise RuntimeError(f"no roster rows for team {team_id} week {week}")
        return out

    # ------------------------------------------------------------ players list

    def players(self, week: int, kind: str = "proj", groups=("O", "K", "DEF"), depth=DEPTH) -> dict:
        """yahoo_id -> {name, team, pos, bye_week, pts, roster_status} for week N.
        kind='proj' reads S_PW_N (projected), kind='act' reads S_W_N (actual)."""
        stat1 = f"S_PW_{week}" if kind == "proj" else f"S_W_{week}"
        out = {}
        for g in groups:
            got = 0
            for offset in range(0, depth.get(g, 50), PAGE):
                body = self.get("/players", {"status": "ALL", "pos": g, "stat1": stat1,
                                             "sort": "PTS", "sdir": "1", "count": offset})
                t = yhtml.find_table(yhtml.tables(body), cls="Table-interactive")
                if not t:
                    _dump(body, f"players {g} {stat1} offset {offset}: no table")
                    break
                hi = yhtml.header_index(t["rows"], "Roster Status", "Bye", "Fan Pts")
                rows = [r for r in t["rows"] if r and r[0].tag == "td"]
                n = 0
                for row in rows:
                    for c in row[:4]:
                        p = parse_player_cell(c)
                        if p:
                            break
                    if not p or len(row) <= hi.get("Fan Pts", 99):
                        continue
                    bye = _float(row[hi["Bye"]].text) if "Bye" in hi else None
                    p.update({"bye_week": int(bye) if bye else None,
                              "pts": _float(row[hi["Fan Pts"]].text),
                              "roster_status": row[hi["Roster Status"]].text if "Roster Status" in hi else None})
                    out.setdefault(p["yahoo_id"], p)
                    n += 1
                got += n
                if n < PAGE:
                    break
            log.info("yahoo_web players %s week %s %s: %d rows", kind, week, g, got)
        if not out:
            raise RuntimeError(f"yahoo_web: zero players parsed for {stat1}")
        return out


def keepalive() -> int:
    """One light page load so Yahoo keeps rotating the session; writes a `runs` row
    (job 'keepalive') that /status reads. Exit 1 when the cookie is dead."""
    from .common import Run
    from .db import init
    conn = init()
    with Run(conn, "keepalive") as r:
        try:
            y = YahooWeb()
            y.get("")
        except CookieDead as e:
            r.fail(f"{COOKIE_ERROR}: keep-alive page load failed ({e})")
            return 1
        r.rows = 1
        r.note("refreshed: " + (",".join(sorted(y.refreshed)) or "none"))
    return 0


def cookie_report() -> None:
    """Names, domains and expiry of the live jar. Never values."""
    jar, seed_mtime = load_jar()
    now = time.time()
    print(f"seed mtime {time.strftime('%Y-%m-%d %H:%M', time.localtime(seed_mtime))}, {len(jar)} cookies")
    for c in sorted(jar, key=lambda c: (c.expires or 0)):
        left = f"{(c.expires - now) / 86400:7.1f} d" if c.expires else "session"
        print(f"  {c.name:28} {c.domain:24} {left}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "standings"
    if cmd == "keepalive":
        sys.exit(keepalive())
    if cmd == "cookies":
        cookie_report()
        sys.exit(0)
    y = YahooWeb()
    if cmd == "standings":
        print(y.standings())
    elif cmd == "settings":
        s = y.settings()
        print(s["name"], s["roster_slots"])
        for k, v in s["scoring"].items():
            print(f"  {k}: {v}")
    elif cmd == "roster":
        for p in y.roster(int(sys.argv[2]), int(sys.argv[3])):
            print(f"  {p['slot']:8} {p['name']:24} {p['team']}-{p['pos']} bye={p['bye_week']} "
                  f"act={p['act_pts']} proj={p['proj_pts']} {p['game_status']}")
    elif cmd == "players":
        d = y.players(int(sys.argv[2]), sys.argv[3] if len(sys.argv) > 3 else "proj")
        top = sorted(d.values(), key=lambda p: -(p["pts"] or 0))[:10]
        print(len(d), "players; top:")
        for p in top:
            print(f"  {p['name']:24} {p['team']}-{p['pos']} {p['pts']} [{p['roster_status']}]")

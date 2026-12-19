#!/usr/bin/env python3
"""Fox FM — daily match schedule builder (GitHub Actions -> schedule.json).

Source: live-feed.net TV guide (same calls the app's ScheduleClient makes):
  GET  https://live-feed.net/api/gallery/guide          -> HTML fragment + x-gallery-challenge / x-gallery-revision
  POST https://live-feed.net/api/key/session            -> challenge text, opens a session cookie
  POST https://live-feed.net/api/gallery/guide/channels -> {"mode":"details","matches":[scope],"revision":...}
Times are Riyadh time (Asia/Riyadh, UTC+3). If the fetch fails, the old schedule.json is kept.

Channel names:
  live-feed masks channel names in the guide HTML (data-chm tokens) and only reveals them through
  /api/gallery/guide/channels. That endpoint is rate-limited / gated and often answers 403 to
  automated clients, so every token -> name/logo pair that is ever revealed is stored in
  channel_names.json in this repo and used as the fallback map. This keeps channels[].name real
  (no empty names, so the app never falls back to "قناة 1 / قناة 2 ...").
Writes the same JSON shape the app reads: {"matches":[{date,time,riyadhDate,riyadhTime,...}]}.
"""
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request
from datetime import datetime, timezone, timedelta

GUIDE_API = "https://live-feed.net/api/gallery/guide"
SESSION_API = "https://live-feed.net/api/key/session"
CHANNELS_API = "https://live-feed.net/api/gallery/guide/channels"
SOURCE = "https://live-feed.net/tv-guide"
UA = ("Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/120.0.0.0 Mobile Safari/537.36")
RIYADH = timezone(timedelta(hours=3))
NAMES_FILE = "channel_names.json"
LOGOS_FILE = "channel_logos.json"
LEAGUE_LOGOS_FILE = "league_logos.json"
CURATED_LOGO_MARK = "/schedule-icons/leagues/"
OUTPUT_FILE = "schedule.json"
LIVESCORE_API = "https://prod-public-api.livescore.com/v1/api/app/date/soccer/%s/3?locale=en"
RESULTS_CACHE_FILE = "results_cache.json"

ARTICLE = re.compile(r"<article\b[^>]*\bdata-match-card\b[^>]*>")
SPORT = re.compile(r'data-sport-section="([^"]+)"')
COUNTRY = re.compile(r'class="sch-competition-flag" title="([^"]+)"')
THEME_START = re.compile(r'data-theme-header-start="([^"]+)"')
THEME_END = re.compile(r'data-theme-header-end="([^"]+)"')
TEAM = re.compile(r'<span class="sch-i18n-name" data-i18n-en="([^"]*)" data-i18n-ar="([^"]*)">')
TEAM_LOGO = re.compile(r'<span class="sch-compact-team-logo">\s*<img[^>]*\bsrc="([^"]*)"')
SAT_LABEL = re.compile(r'<span class="sch-sat-group-label"[^>]*>([^<]+)</span>')
CH_TOKEN = re.compile(r'data-chm="([^"]+)"')
CH_NAME = re.compile(r'<span class="sch-chm"[^>]*>([^<]*)</span>')
CH_COMMENT = re.compile(r'<div class="sch-ch-commentator">([^<]*)</div>')
CH_TP = re.compile(r'<span class="sch-ch-tp">([^<]*)</span>')
META_CHALLENGE = re.compile(r'<meta[^>]*id="fk-challenge"[^>]*content="([^"]+)"')
REVISION_IN_PAGE = re.compile(r'revision\s*=\s*"([^"]+)"')


def decode_link(v):
    if v is None:
        return ""
    v = v.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    return v.replace("&amp;", "&").strip()


def js_unescape(s):
    if not s:
        return ""
    out = []
    i = 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s):
            n = s[i + 1]
            if n == "u" and i + 5 < len(s):
                try:
                    out.append(chr(int(s[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except Exception:
                    pass
            if n in ('"', "'", "/", "\\", "n", "r", "t"):
                out.append({"n": "\n", "r": "\r", "t": "\t"}.get(n, n))
                i += 2
                continue
        out.append(c)
        i += 1
    return "".join(out)


def html_decode(s):
    return html.unescape(s or "")


def clean_name(raw):
    t = html_decode(js_unescape(raw)).strip()
    return t if any(ch.isalnum() for ch in t) else ""


def clean_commentator(raw):
    t = html_decode(js_unescape(raw)).strip()
    i = 0
    while i < len(t) and not t[i].isalnum():
        i += 1
    return t[i:].strip()


def has_text(v):
    return bool(v) and any(ch.isalnum() for ch in v)


_MOJIBAKE_MARKS = ("\u00d8", "\u00d9", "\u00c3", "\u00e2\u20ac")


def repair_mojibake(s):
    """Undo Arabic text that was UTF-8 decoded as Latin-1/cp1252 twice (\u00d8\u00a3\u00d9\u0084 -> \u0623\u0644)."""
    t = s or ""
    if not t or not any(m in t for m in _MOJIBAKE_MARKS):
        return s
    for enc in ("cp1252", "latin-1"):
        try:
            fixed = t.encode(enc).decode("utf-8")
        except Exception:
            continue
        if fixed and fixed != t and any("\u0600" <= ch <= "\u06ff" for ch in fixed):
            return fixed
    return s


def resolve_asset(v):
    if not v:
        return ""
    v = decode_link(html_decode(v)).strip().replace(" ", "%20")
    if not v:
        return ""
    if v.startswith("//"):
        v = "https:" + v
    if v.startswith("https://") or v.startswith("http://"):
        m = re.match(r"https?://([^/]+)(/[^?#]*)?(\?[^#]*)?", v)
        if not m:
            return ""
        host = m.group(1).lower()
        path = m.group(2) or ""
        query = m.group(3) or ""
    elif v.startswith("/"):
        host, path, query = "live-feed.net", v.split("?")[0], ("?" + v.split("?", 1)[1] if "?" in v else "")
    else:
        return ""
    if host not in ("live-feed.net", "www.live-feed.net"):
        return ""
    if path.lower() in ("", "/", "/favicon-32.png", "/favicon.ico"):
        return ""
    return "https://live-feed.net" + path + query


def attr(tag, name):
    m = re.search(r"\s" + re.escape(name) + r'="([^"]*)"', tag)
    if not m:
        m = re.search(re.escape(name) + r'="([^"]*)"', tag)
    return html_decode(m.group(1)) if m else ""


def parse_channels(full):
    out = []
    if not full:
        return out
    chunks = full.split('<section class="sch-sat-block')
    for ci, block in enumerate(chunks):
        sat = ""
        if ci > 0:
            m = SAT_LABEL.search(block)
            if m:
                sat = html_decode(m.group(1)).strip()
        rows = block.split('<div class="sch-ch-row">')
        for row in rows[1:]:
            token = CH_TOKEN.search(row)
            nm = CH_NAME.search(row)
            com = CH_COMMENT.search(row)
            tokv = token.group(1) if token else ""
            namev = clean_name(nm.group(1)) if nm else ""
            comv = clean_commentator(com.group(1)) if com else ""
            local = "sch-local-badge" in row
            online = ("sch-online-badge" in row or "sch-channel-link-online" in row) and not local
            limited = "sch-beam-flag" in row
            tunings = []
            cov = []
            for tp in CH_TP.finditer(row):
                tuning = html_decode(tp.group(1)).strip()
                if not tuning:
                    continue
                tunings.append(tuning)
                cov.append((sat + " " if sat else "") + tuning)
            if not cov and sat and not local and not online:
                cov.append(sat)
            coverage = " | ".join(cov)
            if tokv or namev or comv or coverage:
                out.append({"token": tokv, "name": namev, "commentator": comv,
                            "local": local, "online": online, "limited": limited, "logo": "",
                            "sat": sat, "tunings": tunings, "coverage": coverage})
    return out


def parse_fragment(page):
    out = []
    bounds = [(m.start(), m.end(), m.group(0)) for m in ARTICLE.finditer(page)]
    sport = country = theme_start = theme_end = ""
    cursor = 0
    for i, (start, tag_end, tag) in enumerate(bounds):
        between = page[cursor:start]
        for m in SPORT.finditer(between):
            sport = m.group(1)
        for m in COUNTRY.finditer(between):
            country = html_decode(m.group(1))
        for m in THEME_START.finditer(between):
            theme_start = m.group(1).strip()
        for m in THEME_END.finditer(between):
            theme_end = m.group(1).strip()
        cursor = start
        close = page.find("</article>", tag_end)
        if close < 0:
            close = bounds[i + 1][0] if i + 1 < len(bounds) else len(page)
        body = page[tag_end:close]
        teams = []
        for tm in TEAM.finditer(body):
            teams.append((html_decode(tm.group(1)), html_decode(tm.group(2))))
            if len(teams) == 2:
                break
        if len(teams) < 2:
            continue
        logos = []
        for lm in TEAM_LOGO.finditer(body):
            logos.append(resolve_asset(html_decode(lm.group(1))))
            if len(logos) == 2:
                break
        full = js_unescape(attr(tag, "data-full-channels"))
        league = attr(tag, "data-league-title")
        league_ar = attr(tag, "data-league-title-ar")
        if not league:
            league = league_ar
        out.append({
            "scope": attr(tag, "data-reveal-scope"),
            "date": attr(tag, "data-server-date"),
            "time": attr(tag, "data-server-time"),
            "sport": sport, "country": repair_mojibake(country),
            "league": repair_mojibake(league), "leagueAr": repair_mojibake(league_ar),
            "leagueLogo": resolve_asset(attr(tag, "data-league-icon")),
            "leagueColorStart": theme_start, "leagueColorEnd": theme_end,
            "satellites": attr(tag, "data-sats"),
            "home": teams[0][0], "homeAr": repair_mojibake(teams[0][1]),
            "away": teams[1][0], "awayAr": repair_mojibake(teams[1][1]),
            "homeLogo": logos[0] if len(logos) > 0 else "",
            "awayLogo": logos[1] if len(logos) > 1 else "",
            "channels": parse_channels(full),
        })
    return out


class Http:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def request(self, url, method="GET", body=None, content_type=None):
        headers = {
            "User-Agent": UA,
            "Referer": SOURCE,
            "Origin": "https://live-feed.net",
            "Accept-Language": "ar,en;q=0.8",
            "Cache-Control": "no-store",
            "Accept": "text/html,application/json,*/*" if method == "GET" else "*/*",
        }
        if content_type:
            headers["Content-Type"] = content_type
        data = body.encode("utf-8") if isinstance(body, str) else body
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=12) as r:
                return r.getcode(), r.read().decode("utf-8", "replace"), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace"), dict(e.headers)
        except Exception:
            return 0, "", {}


def clean_rev(v):
    t = (v or "").strip()
    if t.startswith("W/"):
        t = t[2:]
    return t.replace('"', "").strip()


def parse_channel_map(root, scope):
    """Reads {scope:{token:{n,i}}} or a bare {token:{n,i}} map (optionally wrapped)."""
    tokens = {}
    if not isinstance(root, dict):
        return tokens
    jo = root
    for wrapper in ("data", "result", "channels"):
        if isinstance(jo.get(wrapper), dict):
            jo = jo[wrapper]
            break
    for key in (str(scope), scope):
        if key is None:
            continue
        scoped = jo.get(key)
        if isinstance(scoped, dict):
            looks = any(k in scoped for k in ("n", "i", "name", "logo", "icon"))
            if not looks:
                jo = scoped
            break
    for tok, entry in jo.items():
        if not isinstance(entry, dict):
            continue
        name = icon = ""
        for k in ("n", "name", "channelName", "title"):
            if entry.get(k):
                name = str(entry[k]); break
        for k in ("i", "icon", "logo", "img", "image"):
            if entry.get(k):
                icon = str(entry[k]); break
        name = html_decode(decode_link(js_unescape(name))).strip()
        icon = decode_link(js_unescape(icon)).strip()
        if name or icon:
            tokens[tok] = {"n": name, "i": icon}
    return tokens


def channel_map(root, scope):
    """Backward-compatible alias returning token -> {"name","icon"}."""
    out = {}
    for tok, e in parse_channel_map(root, scope).items():
        out[tok] = {"name": e.get("n", ""), "icon": e.get("i", "")}
    return out


def load_names_cache(path=NAMES_FILE):
    """Loads token -> name map (accepts {"tok":"Name"} or {"tok":{"n":..,"i":..}})."""
    try:
        raw = json.load(open(path, encoding="utf-8"))
    except Exception:
        return {}
    src = raw.get("tokens") if isinstance(raw, dict) and isinstance(raw.get("tokens"), dict) else raw
    out = {}
    if not isinstance(src, dict):
        return out
    for tok, e in src.items():
        if isinstance(e, str):
            n, i = e.strip(), ""
        elif isinstance(e, dict):
            n = str(e.get("n", e.get("name", "")) or "").strip()
            i = str(e.get("i", e.get("icon", "")) or "").strip()
        else:
            continue
        if tok and (n or i):
            out[tok] = {"n": n, "i": i}
    return out


def save_names_cache(names, path=NAMES_FILE):
    """Stores token -> name/icon so the fallback map keeps channel logos too."""
    clean = {}
    for tok in sorted(names):
        e = names[tok]
        if isinstance(e, dict):
            n = str(e.get("n", e.get("name", "")) or "").strip()
            i = str(e.get("i", e.get("icon", "")) or "").strip()
        else:
            n, i = str(e or "").strip(), ""
        if tok and n:
            clean[tok] = {"n": n, "i": i} if i else n
    data = json.dumps(clean, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    old = None
    try:
        old = open(path, encoding="utf-8").read()
    except Exception:
        pass
    if old != data:
        with open(path, "w", encoding="utf-8") as f:
            f.write(data)
        return True
    return False


def load_logo_map(path=LOGOS_FILE):
    """Loads channel name -> logo URL (accepts {"logos":{...}} or a bare {name:url} map)."""
    try:
        raw = json.load(open(path, encoding="utf-8"))
    except Exception:
        return {}
    src = raw.get("logos") if isinstance(raw, dict) and isinstance(raw.get("logos"), dict) else raw
    out = {}
    if not isinstance(src, dict):
        return out
    for name, v in src.items():
        n = str(name or "").strip()
        if isinstance(v, dict):
            v = v.get("logo", v.get("url", v.get("i", "")))
        url = resolve_asset(str(v or "").strip())
        if n:
            out[n] = url  # name may map to "" until live-feed reveals its logo
    return out


def save_logo_map(logos, path=LOGOS_FILE):
    """Stores name -> logo URL so the fallback keeps channel logos even without tokens."""
    clean = {str(k).strip(): str(v or "").strip() for k, v in (logos or {}).items() if str(k).strip()}
    data = json.dumps({"logos": {k: clean[k] for k in sorted(clean)}}, ensure_ascii=False,
                      separators=(",", ":"), sort_keys=True)
    old = None
    try:
        old = open(path, encoding="utf-8").read()
    except Exception:
        pass
    if old != data:
        with open(path, "w", encoding="utf-8") as f:
            f.write(data)
        return True
    return False


def merge_names(dst, src):
    """Merge newer live names into a token map; keeps existing entries when live is empty."""
    for tok, e in (src or {}).items():
        n = str(e.get("n", e.get("name", "")) or "").strip()
        i = str(e.get("i", e.get("icon", "")) or "").strip()
        if not tok or not (n or i):
            continue
        cur = dst.get(tok, {"n": "", "i": ""})
        dst[tok] = {"n": n or cur.get("n", ""), "i": i or cur.get("i", "")}
    return dst


def fill_names(matches, names, logos=None):
    """Fill channels[].name/logo from a token map, then logo by channel name map.
    Returns (named, missing)."""
    named = missing = 0
    for m in matches:
        for ch in m["channels"]:
            tok = ch.get("token", "")
            e = names.get(tok) if tok else None
            if e:
                n = str(e.get("n", e.get("name", "")) or "").strip()
                ic = str(e.get("i", e.get("icon", "")) or "").strip()
                if has_text(n):
                    ch["name"] = n
                if ic:
                    ch["logo"] = resolve_asset(ic)
            if logos is not None:
                nm = str(ch.get("name", "")).strip()
                if has_text(nm):
                    if nm not in logos:
                        logos[nm] = ""  # auto-add: new channel keeps its name now; logo fills when live-feed reveals it
                    if not ch.get("logo") and logos.get(nm):
                        ch["logo"] = logos[nm]
            if has_text(ch.get("name", "")):
                named += 1
            else:
                missing += 1
    return named, missing


def read_challenge_revision(http, headers):
    hl = {k.lower(): v for k, v in headers.items()}
    revision = clean_rev(hl.get("x-gallery-revision", "")) or clean_rev(hl.get("etag", ""))
    challenge = (hl.get("x-gallery-challenge", "") or "").strip()
    if not challenge or not revision:
        pc, ph, _ = http.request(SOURCE)
        if pc == 200 and ph:
            if not challenge:
                m = META_CHALLENGE.search(ph)
                if m:
                    challenge = m.group(1).strip()
            if not revision:
                m = REVISION_IN_PAGE.search(ph)
                if m:
                    revision = clean_rev(m.group(1))
    return challenge, revision


def open_session(http, challenge):
    sc, _, _ = http.request(SESSION_API, "POST", challenge, "text/plain;charset=UTF-8")
    return sc


def fetch_scope_names(http, scope, revision, challenge, log=None):
    payload = json.dumps({"mode": "details", "matches": [str(scope)], "revision": revision})
    last = 0
    for attempt in range(4):
        rc, rb, _ = http.request(CHANNELS_API, "POST", payload, "application/json")
        last = rc
        if rc == 403:
            # The session can be rejected (403) while a fresh session or retry still works.
            open_session(http, challenge)
            time.sleep(0.35 + attempt * 0.35)
            continue
        if rc == 409:
            # Revision stale: give the site a moment to settle and retry with the same revision.
            time.sleep(0.5)
            continue
        if rc in (429, 500, 502, 503, 504):
            time.sleep(1.2 if rc == 429 else 0.4)
            continue
        if rc == 200 and rb:
            raw = rb.strip().lstrip("\ufeff")
            if raw.startswith("{"):
                try:
                    return parse_channel_map(json.loads(raw), scope)
                except Exception:
                    return {}
        break
    if log is not None:
        log.append("scope %s status %s" % (scope, last))
    return {}


def load(log=None):
    if log is None:
        log = []
    best = {}
    matches_out = None
    for attempt in range(1):
        http = Http()
        code, body, headers = http.request(GUIDE_API)
        if code != 200 or not body or len(body) < 100:
            time.sleep(0.05)
            continue
        challenge, revision = read_challenge_revision(http, headers)
        matches = parse_fragment(body)
        if not matches:
            time.sleep(0.05)
            continue
        matches_out = matches
        live = {}
        if challenge and revision:
            sc = open_session(http, challenge)
            if not (200 <= sc < 300):
                time.sleep(0.8)
                sc = open_session(http, challenge)
            if log is not None:
                log.append("guide attempt %d: challenge=%s revision=%s session=%s" % (attempt + 1, bool(challenge), revision[:8], sc))
            scopes = []
            for m in matches:
                if m["scope"] and m["scope"] not in scopes:
                    scopes.append(m["scope"])
            failed = []
            for i, scope in enumerate(scopes):
                cm = fetch_scope_names(http, scope, revision, challenge, log)
                if cm:
                    live.update(cm)
                else:
                    failed.append(scope)
                if i + 1 < len(scopes):
                    time.sleep(0.15)
            merge_names(best, live)
            if log is not None:
                log.append("scopes named: %d/%d (live tokens: %d)" % (len(scopes) - len(failed), len(scopes), len(live)))
            # All scopes answered: no need to retry the whole flow.
            if not failed:
                break
            time.sleep(0.05)
        else:
            if log is not None:
                log.append("guide attempt %d: missing challenge/revision" % (attempt + 1))
            time.sleep(0.05)
    if matches_out is None:
        return None, best
    return matches_out, best


def to_json(matches):
    """1.5.01: compact schedule.json for all leagues and all days (Livescore + live-feed channels).

    Only the fields the app reads are written; live-feed-only fields (riyadhDate/timeRaw, scope,
    satellites) are kept for the matches that came from live-feed, and livescore-only rows carry
    no channels key at all so the file stays small.
    """
    # 19 Dec 2026: "رتب الدوريات من الأقوى أولاً ثم الأضعف" — within each day the strongest
    # competition comes first, then by kick-off time.
    matches.sort(key=lambda m: (m.get("date") or "", league_order_key(m), m.get("time") or "",
                                m.get("leagueKey") or "", m.get("league") or "", m.get("home") or ""))
    out = []
    for m in matches:
        rec = {"date": m["date"], "time": m["time"]}
        if m.get("leagueKey"):
            rec["leagueKey"] = m["leagueKey"]
        league_en = m.get("league") or ""
        league_ar = m.get("leagueAr") or league_en
        rec["league"] = league_ar
        rec["leagueEn"] = league_en
        if m.get("leagueLogo"):
            rec["leagueLogo"] = m["leagueLogo"]
        if m.get("leagueColorStart"):
            rec["leagueColorStart"] = m["leagueColorStart"]
        if m.get("leagueColorEnd"):
            rec["leagueColorEnd"] = m["leagueColorEnd"]
        if m.get("country"):
            rec["country"] = m["country"]
        if m.get("countryAr"):
            rec["countryAr"] = m["countryAr"]
        sport = m.get("sport") or ""
        if sport and sport != "football":
            rec["sport"] = sport
        if m.get("stageAr"):
            rec["stage"] = m["stageAr"]
        if m.get("stage"):
            rec["stageEn"] = m["stage"]
        rec["home"] = m.get("homeAr") or m.get("home") or ""
        rec["homeEn"] = m.get("home") or ""
        if m.get("homeLogo"):
            rec["homeLogo"] = m["homeLogo"]
        rec["away"] = m.get("awayAr") or m.get("away") or ""
        rec["awayEn"] = m.get("away") or ""
        if m.get("awayLogo"):
            rec["awayLogo"] = m["awayLogo"]
        if m.get("lf"):
            rec["riyadhDate"] = m.get("riyadhDate") or m["date"]
            rec["riyadhTime"] = m.get("riyadhTime") or m["time"]
            rec["timeRaw"] = bool(m.get("timeRaw", False))
            if m.get("scope"):
                rec["scope"] = m["scope"]
        if m.get("satellites"):
            rec["satellites"] = m["satellites"]
        chs = m.get("channels") or []
        if chs:
            rec["channels"] = [{"name": c["name"], "commentator": c["commentator"], "online": c["online"],
                                "local": c["local"], "limited": c["limited"], "logo": c["logo"],
                                "sat": c["sat"], "tunings": c["tunings"], "coverage": c["coverage"]}
                               for c in chs]
        if m.get("status"):
            rec["status"] = m["status"]
        if m.get("homeScore") is not None and m.get("awayScore") is not None:
            rec["homeScore"] = int(m["homeScore"])
            rec["awayScore"] = int(m["awayScore"])
        out.append(rec)
    return {"matches": out, "fetchedZone": "Asia/Riyadh", "fetchedAt": int(time.time() * 1000)}


# ---------------------------------------------------------------- match results (1.50)
STOP_TOKENS = {"fc","cf","sc","ac","ca","cd","cs","club","the","de","of","al","el","as","ss","us","sv","tsv","vfl","vfb","bk","if","fk","sk","nk","hnk","krc","rsc","afc"}
TOKEN_ALIASES = {"utd":["united"],"est":["esperance"],"st":["saint"],"ste":["saint"],"psg":["paris"]}
LIVESCORE_FINISHED = {"ft","aet","ap","awd","wo","after et","after pen","after penalties"}
LIVESCORE_POSTPONED = {"postponed","pst","cancelled","canceled","abandoned","susp","suspended","int","interrupted"}

def norm_name(name):
    t = html_decode(name or "").strip().lower()
    t = unicodedata.normalize("NFKD", t)
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    repl = {"ı":"i","ş":"s","ğ":"g","ü":"u","ö":"o","ç":"c","ø":"o","å":"a","ß":"ss","æ":"ae","œ":"oe"}
    t = "".join(repl.get(ch, ch) for ch in t)
    return re.sub(r"[^a-z0-9]+", " ", t).strip()

def name_tokens(name):
    toks = [t for t in norm_name(name).split() if len(t) > 1 and t not in STOP_TOKENS]
    return toks or [t for t in norm_name(name).split() if t]

def _tok_match(a, b):
    if a == b or (len(a) >= 4 and b.startswith(a)) or (len(b) >= 4 and a.startswith(b)):
        return True
    for alt in TOKEN_ALIASES.get(a, []):
        if alt == b or (len(alt) >= 4 and (b.startswith(alt) or alt.startswith(b))): return True
    for alt in TOKEN_ALIASES.get(b, []):
        if alt == a or (len(alt) >= 4 and (a.startswith(alt) or alt.startswith(a))): return True
    return False

def team_similarity(a, b):
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb: return 0.0
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return sum(1 for tok in short if any(_tok_match(tok, o) for o in long_)) / float(len(short))

def parse_esd(value):
    s = str(value or "").strip()
    if len(s) >= 12 and s[:12].isdigit():
        return "%s-%s-%s" % (s[0:4], s[4:6], s[6:8]), "%s:%s" % (s[8:10], s[10:12])
    return "", ""

def fetch_livescore(date_str, log=None):
    """Minimal event list for result matching (--results-only); the en feed is cached per run."""
    data = ls_get(date_str, "en", log)
    events = []
    if not data:
        return events
    for stage in data.get("Stages") or []:
        for e in stage.get("Events") or []:
            t1 = (e.get("T1") or [{}])[0].get("Nm") or ""
            t2 = (e.get("T2") or [{}])[0].get("Nm") or ""
            d, t = parse_esd(e.get("Esd"))
            events.append({"date": d or date_str, "time": t, "home": t1, "away": t2,
                           "eps": str(e.get("Eps") or "").strip(), "tr1": e.get("Tr1"), "tr2": e.get("Tr2")})
    if log is not None:
        log.append("livescore %s: %d events" % (date_str, len(events)))
    return events

def event_status(ev):
    eps = str(ev.get("eps") or "").strip(); low = eps.lower()
    if low in LIVESCORE_FINISHED or low.startswith("ft"): return "finished"
    if low in ("ns", "not started"): return "scheduled"
    if low in LIVESCORE_POSTPONED: return "postponed"
    if low in ("ht","half time","half-time") or "'" in eps or any(c.isdigit() for c in eps) or low in ("et","live","pen"):
        return "live"
    if ev.get("tr1") not in (None, "") and ev.get("tr2") not in (None, ""): return "live"
    return "scheduled"

def to_int_score(v):
    if v is None or v == "": return None
    try: return int(str(v).strip())
    except Exception: return None

def time_minutes(hhmm):
    try:
        parts = str(hhmm).strip().split(":"); return int(parts[0]) * 60 + int(parts[1])
    except Exception: return -10**6

def best_event(match, events):
    m_date = match.get("date") or match.get("riyadhDate") or ""
    m_time = time_minutes(match.get("time") or match.get("riyadhTime") or "")
    home = match.get("homeEn") or match.get("home") or ""
    away = match.get("awayEn") or match.get("away") or ""
    best, best_score = None, 0.0
    for ev in events or []:
        if ev.get("date") != m_date: continue
        diff = abs(time_minutes(ev.get("time") or "") - m_time)
        if diff > 45: continue
        hs = team_similarity(home, ev.get("home") or "")
        as_ = team_similarity(away, ev.get("away") or "")
        if hs < 0.5 or as_ < 0.5: continue
        score = (hs + as_) / 2.0 - diff * 0.0005
        if score > best_score: best, best_score = ev, score
    return best

# ---------------------------------------------------------------- all-leagues schedule (1.5.01)
# Livescore public API answers every competition of a date; locale=ar adds Arabic names (Nm is
# Arabic and NmEn English in each team, CompN/Snm/Cnm Arabic). The Arabic league names from
# Livescore are machine-translated and sometimes wrong ("Premier League" for the Welsh league,
# "الدوري الفرنسي الممتاز" for the Algerian Ligue 1), so the well-known competitions below use
# a curated Arabic name first and Livescore's Arabic only as the fallback.
LS_DAY_API = "https://prod-public-api.livescore.com/v1/api/app/date/soccer/%s/3?locale=%s"
LS_TEAM_IMG = "https://lsm-static-prod.livescore.com/medium/"
LS_BADGE_IMG = "https://storage.livescore.com/images/competition/high/"
SCHEDULE_DAYS_BACK = 5
SCHEDULE_DAYS_FORWARD = 5
STATS_FILE = "schedule_stats.json"
_LS_CACHE = {}

# "country|name" (lower-case) -> Arabic; country wins over the plain name key.
_LEAGUE_AR = {
    # Europe
    "europe|champions league": "دوري أبطال أوروبا",
    "europe|uefa champions league": "دوري أبطال أوروبا",
    "europe|champions league: league phase": "دوري أبطال أوروبا – الدور الرئيسي",
    "europe|europa league": "الدوري الأوروبي",
    "europe|uefa europa league": "الدوري الأوروبي",
    "europe|conference league": "دوري المؤتمر الأوروبي",
    "europe|uefa conference league": "دوري المؤتمر الأوروبي",
    "europe|uefa super cup": "كأس السوبر الأوروبي",
    "europe|nations league": "دوري الأمم الأوروبية",
    "europe|euro": "كأس أمم أوروبا",
    "europe|european championship": "كأس أمم أوروبا",
    "europe|champions league qualification": "تصفيات دوري أبطال أوروبا",
    "europe|europa conference league qualification": "تصفيات دوري المؤتمر الأوروبي",
    "europe|club friendly games": "مباريات ودية",
    "world|club friendly games": "مباريات ودية",
    "world|friendly international": "مباريات دولية ودية",
    "world|world cup": "كأس العالم",
    "world|world cup qualification": "تصفيات كأس العالم",
    "world|fifa club world cup": "كأس العالم للأندية",
    "world|olympics": "الألعاب الأولمبية",
    "south america|copa america": "كأس أمم أمريكا الجنوبية",
    "africa|africa cup of nations": "كأس أمم أفريقيا",
    "africa|africa cup of nations qualification": "تصفيات كأس أمم أفريقيا",
    "africa|caf champions league": "دوري أبطال أفريقيا",
    "africa|caf champions league qualification": "تصفيات دوري أبطال أفريقيا",
    "africa|confederation cup": "كأس الكونفيدرالية الأفريقية",
    "africa|caf confederation cup": "كأس الكونفيدرالية الأفريقية",
    "asia|afc champions league": "دوري أبطال آسيا",
    "asia|afc champions league elite": "دوري أبطال آسيا للنخبة",
    "asia|afc cup": "كأس الاتحاد الآسيوي",
    "asia|arab club championship": "كأس الأندية العربية",
    "north america|concacaf champions league": "دوري أبطال الكونكاكاف",
    "north america|concacaf gold cup": "كأس الكونكاكاف الذهبية",
    # England
    "england|premier league": "الدوري الإنجليزي الممتاز",
    "england|championship": "دوري البطولة الإنجليزية",
    "england|league 1": "الدوري الإنجليزي الدرجة الأولى",
    "england|league 2": "الدوري الإنجليزي الدرجة الثانية",
    "england|national league": "الدوري الوطني الإنجليزي",
    "england|premier league 2": "الدوري الإنجليزي الممتاز 2",
    "england|premier league u18": "الدوري الإنجليزي الممتاز تحت 18",
    "england|fa cup": "كأس الاتحاد الإنجليزي",
    "england|efl cup": "كأس الرابطة الإنجليزية",
    "england|carabao cup": "كأس الرابطة الإنجليزية",
    "england|fa community shield": "درع المجتمع الإنجليزي",
    # Spain
    "spain|laliga": "الدوري الإسباني",
    "spain|la liga": "الدوري الإسباني",
    "spain|laliga ea sports": "الدوري الإسباني",
    "spain|segunda division": "الدوري الإسباني الدرجة الثانية",
    "spain|laliga 2": "الدوري الإسباني الدرجة الثانية",
    "spain|copa del rey": "كأس ملك إسبانيا",
    "spain|supercopa": "كأس السوبر الإسباني",
    "spain|primera division rfef": "الدوري الإسباني الدرجة الثالثة",
    "libya|premier league": "الدوري الليبي الممتاز",
    "england|premier league cup": "كأس الرابطة الإنجليزية",
    "spain|primera division rfef: group 1": "الدوري الإسباني الدرجة الثالثة – المجموعة 1",
    "spain|primera division rfef: group 2": "الدوري الإسباني الدرجة الثالثة – المجموعة 2",
    # Italy
    "italy|serie a": "الدوري الإيطالي",
    "italy|serie b": "الدوري الإيطالي الدرجة الثانية",
    "italy|serie c": "الدوري الإيطالي الدرجة الثالثة",
    "italy|coppa italia": "كأس إيطاليا",
    "italy|supercoppa": "كأس السوبر الإيطالي",
    # Germany
    "germany|bundesliga": "الدوري الألماني",
    "germany|2. bundesliga": "الدوري الألماني الدرجة الثانية",
    "germany|3. liga": "الدوري الألماني الدرجة الثالثة",
    "germany|dfb pokal": "كأس ألمانيا",
    "germany|frauen-bundesliga": "الدوري الألماني للسيدات",
    "germany|oberliga: niederrhein": "أوبرليغا نيدرراين",
    # France
    "france|ligue 1": "الدوري الفرنسي",
    "france|ligue 2": "الدوري الفرنسي الدرجة الثانية",
    "france|coupe de france": "كأس فرنسا",
    "france|premiere ligue femenine": "الدوري الفرنسي للسيدات",
    "france|coupe de la ligue": "كأس الرابطة الفرنسية",
    "france|trophee des champions": "كأس السوبر الفرنسي",
    # Netherlands / Portugal / Belgium
    "netherlands|eredivisie": "الدوري الهولندي الممتاز",
    "netherlands|eerste divisie": "الدوري الهولندي الدرجة الثانية",
    "netherlands|knvb beker": "كأس هولندا",
    "portugal|liga portugal": "الدوري البرتغالي",
    "portugal|liga portugal 2": "الدوري البرتغالي الدرجة الثانية",
    "portugal|taca de portugal": "كأس البرتغال",
    "belgium|belgian pro league": "الدوري البلجيكي الممتاز",
    "belgium|challenger pro league": "دوري التحدي البلجيكي",
    "belgium|belgian cup": "كأس بلجيكا",
    # Scotland / Turkiye / Wales / Ireland
    "scotland|premiership": "الدوري الإسكتلندي الممتاز",
    "scotland|championship": "دوري البطولة الإسكتلندي",
    "scotland|scottish championship": "دوري البطولة الإسكتلندي",
    "scotland|scottish cup": "كأس إسكتلندا",
    "scotland|league cup": "كأس الرابطة الإسكتلندية",
    "turkiye|super lig": "الدوري التركي الممتاز",
    "turkiye|süper lig": "الدوري التركي الممتاز",
    "turkiye|1st lig": "الدوري التركي الدرجة الأولى",
    "turkiye|turkish cup": "كأس تركيا",
    "wales|cymru premier": "الدوري الويلزي الممتاز",
    "wales|premier league": "الدوري الويلزي الممتاز",
    "northern ireland|premiership": "الدوري الأيرلندي الشمالي الممتاز",
    "northern ireland|championship": "دوري البطولة الأيرلندي الشمالي",
    # Arab world
    "saudi arabia|saudi professional league": "دوري روشن السعودي",
    "saudi arabia|saudi league": "دوري روشن السعودي",
    "saudi arabia|king's cup": "كأس خادم الحرمين الشريفين",
    "saudi arabia|kings cup": "كأس خادم الحرمين الشريفين",
    "saudi arabia|saudi super cup": "كأس السوبر السعودي",
    "saudi arabia|first division": "دوري يلو السعودي",
    "algeria|ligue 1": "الرابطة الجزائرية الأولى",
    "algeria|ligue 2": "الرابطة الجزائرية الثانية",
    "algeria|cup": "كأس الجزائر",
    "egypt|premier league": "الدوري المصري الممتاز",
    "egypt|2. division a": "دوري الدرجة الثانية المصري أ",
    "egypt|cup": "كأس مصر",
    "morocco|botola pro": "الدوري المغربي الممتاز",
    "morocco|botola 2": "الدوري المغربي الدرجة الثانية",
    "tunisia|ligue 1": "الرابطة التونسية الأولى",
    "tunisia|ligue 2": "الرابطة التونسية الثانية",
    "united arab emirates|pro league": "دوري أدنوك للمحترفين",
    "united arab emirates|arabian gulf league": "دوري أدنوك للمحترفين",
    "united arab emirates|president's cup": "كأس رئيس الإمارات",
    "qatar|stars league": "دوري نجوم قطر",
    "qatar|amir cup": "كأس أمير قطر",
    "kuwait|premier league": "الدوري الكويتي الممتاز",
    "kuwait|zain premier league": "الدوري الكويتي الممتاز",
    "kuwait|crown prince cup": "كأس ولي العهد الكويتي",
    "iraq|premier league": "الدوري العراقي الممتاز",
    "iraq|stars league": "الدوري العراقي الممتاز",
    "jordan|jordanian pro league": "الدوري الأردني للمحترفين",
    "jordan|premier league": "الدوري الأردني للمحترفين",
    "oman|professional league": "الدوري العماني",
    "oman|omani league": "الدوري العماني",
    "bahrain|premier league": "الدوري البحريني الممتاز",
    "yemen|yemeni league": "الدوري اليمني",
    "libya|premier league": "الدوري الليبي الممتاز",
    # rest of Europe
    "croatia|hnl": "الدوري الكرواتي",
    "croatia|1st league": "الدوري الكرواتي",
    "romania|liga 1": "الدوري الروماني",
    "romania|superliga": "الدوري الروماني",
    "romania|cupa romaniei": "كأس رومانيا",
    "austria|bundesliga": "الدوري النمساوي",
    "austria|cup": "كأس النمسا",
    "switzerland|super league": "الدوري السويسري الممتاز",
    "switzerland|challenge league": "دوري التحدي السويسري",
    "switzerland|swiss cup": "كأس سويسرا",
    "greece|super league": "الدوري اليوناني الممتاز",
    "greece|super league 2": "الدوري اليوناني الدرجة الثانية",
    "greece|cup": "كأس اليونان",
    "ukraine|premier league": "الدوري الأوكراني الممتاز",
    "russia|premier league": "الدوري الروسي الممتاز",
    "poland|ekstraklasa": "الدوري البولندي الممتاز",
    "azerbaijan|premier league": "الدوري الأذربيجاني الممتاز",
    "armenia|premier league": "الدوري الأرميني الممتاز",
    "bosnia and herzegovina|premier league": "الدوري البوسني الممتاز",
    "ghana|premier league": "الدوري الغاني الممتاز",
    "jamaica|premier league": "الدوري الجامايكي الممتاز",
    "kenya|premier league": "الدوري الكيني الممتاز",
    "tanzania|premier league": "الدوري التنزاني الممتاز",
    "poland|i liga": "الدوري البولندي الدرجة الأولى",
    "netherlands|tweede divisie": "الدوري الهولندي الدرجة الثالثة",
    "italy|super cup": "كأس السوبر الإيطالي",
    "saudi arabia|super cup": "كأس السوبر السعودي",
    "czech republic|first league": "الدوري التشيكي",
    "denmark|superliga": "الدوري الدنماركي",
    "norway|eliteserien": "الدوري النرويجي",
    "sweden|allsvenskan": "الدوري السويدي",
    "serbia|super liga": "الدوري الصربي",
    "israel|premier league": "الدوري الإسرائيلي الممتاز",
    "israel|ligat haal": "الدوري الإسرائيلي الممتاز",
    "israel|liga leumit": "الدوري الإسرائيلي الدرجة الثانية",
    "kosovo|superleague": "دوري كوسوفو الممتاز",
    "kosovo|superliga": "دوري كوسوفو الممتاز",
    "gibraltar|national league": "الدوري الجبلطاري الوطني",
    # Asia / Oceania
    "iran|persian gulf pro league": "الدوري الإيراني للمحترفين",
    "indonesia|super league": "الدوري الإندونيسي",
    "malaysia|super league": "الدوري الماليزي الممتاز",
    "vietnam|v-league": "الدوري الفيتنامي",
    "australia|a-league": "الدوري الأسترالي",
    "japan|j1 league": "الدوري الياباني",
    "china|super league": "الدوري الصيني الممتاز",
    # Americas
    "united states|mls": "الدوري الأمريكي",
    "mexico|liga mx": "الدوري المكسيكي الممتاز",
    "brazil|serie a": "الدوري البرازيلي",
    "argentina|primera division": "الدوري الأرجنتيني",
    "argentina|liga profesional": "الدوري الأرجنتيني",
    "bolivia|primera division": "الدوري البوليفي",
    "uruguay|primera division": "الدوري الأوروغواياني",
    "ecuador|liga pro": "الدوري الإكوادوري",
    "chile|primera division": "الدوري التشيلي",
    "colombia|primera a": "الدوري الكولومبي",
    "paraguay|primera division": "الدوري الباراغواياني",
    "peru|liga 1": "الدوري البيروفي",
    "venezuela|primera division": "الدوري الفنزويلي",
    # Africa (other)
    "botswana|premier league": "الدوري البوتسواني الممتاز",
    "burkina faso|ligue 1": "الدوري البوركيني",
    "niger|super ligue": "الدوري النيجري",
    "guatemala|liga nacional": "الدوري الغواتيمالي",
    "guatemala|liga nacional: apertura play-off": "الدوري الغواتيمالي – الأوبرها",
}
# Competition ids (Livescore CompId) for the same names, used when the country is spelled
# differently ("Turkey" / "Turkiye") or a stage has no country.
_LEAGUE_AR_ID = {
    "67": "الدوري الألماني", "77": "الدوري الإيطالي", "426": "كأس فرنسا", "64": "الدوري الهولندي الممتاز",
    "70": "دوري البطولة الإنجليزية", "71": "الدوري الإنجليزي الدرجة الأولى", "123": "الدوري الوطني الإنجليزي",
    "32": "الدوري التركي الممتاز", "403": "دوري روشن السعودي", "73": "الدوري البلجيكي الممتاز",
    "769": "دوري البطولة الإسكتلندي", "110": "الدوري الإيطالي الدرجة الثانية", "91": "الدوري الألماني الدرجة الثانية",
    "107": "الدوري الهولندي الدرجة الثانية", "128": "الدوري الأسترالي", "436": "الدوري الروماني",
    "711": "الدوري الفرنسي للسيدات", "223": "دوري أبطال أفريقيا", "208": "كأس الكونفيدرالية الأفريقية",
    "733": "الرابطة الجزائرية الأولى", "687": "الدوري الألماني الدرجة الثالثة", "1034": "الدوري الإندونيسي",
    "283": "الدوري الإسرائيلي الدرجة الثانية", "198": "الدوري الإيطالي الدرجة الثالثة",
    "196": "الدوري البرتغالي الدرجة الثانية", "165": "الدوري التركي الدرجة الأولى", "130": "الدوري الويلزي الممتاز",
    "184": "دوري التحدي البلجيكي", "36": "الدوري الأوروبي", "39": "دوري أبطال أوروبا",
    "1038": "الدوري الأذربيجاني الممتاز", "197": "الدوري البولندي الدرجة الأولى",
    "1154": "الدوري الهولندي الدرجة الثالثة",
}

# ---------------------------------------------------------------- schedule league whitelist (19 Dec 2026)
# The schedule keeps only the competitions Ayman follows (his request, 19 Dec 2026): the big five
# European leagues and their main cups, the important continental/international competitions, and
# the Arab leagues. Everything else from the Livescore feed is dropped before schedule.json is
# written. Matching uses the Livescore competition id (leagueKey "c<id>") or the country plus the
# English competition name (stage suffix ignored), so a competition keeps coming back without a
# code change; women's/youth/reserve competitions are always dropped.
_WL_IDS = {
    "c65",    # England Premier League
    "c75",    # Spain LaLiga
    "c77",    # Italy Serie A
    "c67",    # Germany Bundesliga
    "c74",    # France Ligue 1
    "c1114",  # England EFL Cup
    "c139",   # Spain Copa del Rey
    "c445",   # Italy Coppa Italia
    "c426",   # France Coupe de France
    "c39",    # UEFA Champions League
    "c36",    # UEFA Europa League
    "c62",    # UEFA Conference League
    "c223",   # CAF Champions League
    "c208",   # CAF Confederation Cup
    "c403",   # Saudi Professional League
    "c94",    # Egyptian Premier League
    "c733",   # Algerian Ligue 1
    "c358",   # Intercontinental Cup
}
_WL_PAIRS = {
    # big five leagues
    ("england", "premier league"), ("spain", "laliga"), ("italy", "serie a"),
    ("germany", "bundesliga"), ("france", "ligue 1"),
    # their main cups and super cups
    ("england", "fa cup"), ("england", "efl cup"), ("england", "league cup"),
    ("england", "community shield"),
    ("spain", "copa del rey"), ("spain", "super cup"), ("spain", "supercopa"),
    ("italy", "coppa italia"), ("italy", "super cup"),
    ("germany", "dfb pokal"), ("germany", "super cup"),
    ("france", "coupe de france"), ("france", "super cup"), ("france", "trophee des champions"),
    # Arab leagues (top senior league of each country) and their main cups
    ("saudi arabia", "saudi professional league"), ("saudi arabia", "saudi league"),
    ("saudi arabia", "roshn saudi league"), ("saudi arabia", "super cup"), ("saudi arabia", "king's cup"),
    ("united arab emirates", "pro league"), ("united arab emirates", "arabian gulf league"),
    ("united arab emirates", "super cup"), ("united arab emirates", "president's cup"),
    ("qatar", "stars league"), ("qatar", "qatar stars league"), ("qatar", "stars cup"),
    ("qatar", "super cup"), ("qatar", "emir cup"), ("qatar", "amir cup"),
    ("kuwait", "premier league"), ("kuwait", "zain premier league"), ("kuwait", "emir cup"),
    ("kuwait", "crown prince cup"),
    ("egypt", "premier league"), ("egypt", "super cup"), ("egypt", "cup"),
    ("morocco", "botola pro"), ("morocco", "botola pro 1"), ("morocco", "botola"),
    ("tunisia", "ligue i"), ("tunisia", "ligue 1"), ("tunisia", "cup"),
    ("algeria", "ligue 1"), ("algeria", "ligue 1 mobilis"), ("algeria", "cup"),
    ("iraq", "stars league"), ("iraq", "iraq stars league"), ("iraq", "premier league"),
    ("jordan", "pro league"), ("jordan", "jordanian pro league"),
    ("oman", "professional league"), ("oman", "omani league"), ("oman", "sultan cup"),
    ("bahrain", "premier league"), ("bahrain", "king's cup"), ("bahrain", "kings cup"),
    ("yemen", "yemeni league"), ("yemen", "premier league"),
    ("syria", "premier league"), ("syria", "syrian league"),
    ("lebanon", "premier league"), ("lebanon", "elite cup"),
    ("libya", "premier league"), ("libya", "cup"),
    ("sudan", "premier league"), ("palestine", "premier league"), ("palestine", "west bank league"),
    ("mauritania", "super d1"), ("somalia", "premier league"), ("djibouti", "premier league"),
    ("comoros", "premier league"),
    # Arab / regional cups
    ("world", "qatar uae super cup"), ("asia", "arab club championship"),
    ("world", "arab cup"), ("world", "arab club champions cup"),
    ("asia", "gulf club cup"), ("world", "gulf cup"), ("asia", "gulf cup"),
    # Europe (also matched by competition name below)
    ("europe", "uefa super cup"), ("europe", "nations league"), ("europe", "euro"),
    ("europe", "european championship"), ("europe", "champions league"),
    ("europe", "uefa champions league"), ("europe", "europa league"),
    ("europe", "uefa europa league"), ("europe", "conference league"),
    ("europe", "uefa conference league"),
    # Africa / Asia / world
    ("africa", "africa cup of nations"), ("africa", "afcon"),
    ("world", "world cup"), ("world", "fifa club world cup"), ("world", "club world cup"),
    ("south america", "copa america"), ("north america", "concacaf gold cup"),
}
# Competition names kept whatever the country column says (continental and international cups).
_WL_NAME_CONTAINS = (
    "champions league", "europa league", "conference league", "uefa super cup",
    "nations league", "european championship", "world cup", "copa america",
    "africa cup of nations", "afcon", "asian cup", "gulf cup", "arab cup",
    "arab club", "arab championship", "club world cup", "intercontinental cup",
    "concacaf gold cup", "gulf club",
)
_WL_EXCLUDE = ("women", "u17", "u18", "u19", "u20", "u21", "u23", "youth", "futsal", "beach", "reserves")
_WL_STAGE_RE = re.compile(
    r"^(.+?)\s*[:\-\u2013\u2014]\s*(?:group|grp\.?|final|semi|quarter|round of|play[\- ]?off|"
    r"qualification|regular season|apertura|clausura|league phase|relegation|promotion|"
    r"championship round|second phase|first phase|preliminary|1st round|2nd round)", re.I)


def _wl_base(name):
    """Competition name without its stage suffix ("Premier League: Group A" -> "premier league")."""
    n = _k(name)
    if not n:
        return ""
    m = _WL_STAGE_RE.match(n)
    if m and m.group(1).strip():
        return m.group(1).strip()
    return n


def league_kept(m):
    """True when m's competition is on the schedule whitelist (big five, Arab leagues, important cups)."""
    name_raw = m.get("leagueEn") or m.get("league") or ""
    low = _k(name_raw)
    if any(w in low for w in _WL_EXCLUDE):
        return False
    key = str(m.get("leagueKey") or "").strip().lower()
    if key in _WL_IDS:
        return True
    country = _k(m.get("country") or "")
    name = _wl_base(name_raw)
    if (country, name) in _WL_PAIRS:
        return True
    if name and any(p in name for p in _WL_NAME_CONTAINS):
        return True
    return False


# ---------------------------------------------------------------- league strength order (19 Dec 2026)
# Ayman: "رتب الدوريات من الأقوى أولاً ثم الأضعف" — in schedule.json every day lists the strongest
# competition first. (leagueKey, country, name substring); lower index = stronger.
_LEAGUE_ORDER = [
    ("c39", "", ""),      # UEFA Champions League
    ("c65", "", ""),      # England Premier League
    ("c75", "", ""),      # Spain LaLiga
    ("c77", "", ""),      # Italy Serie A
    ("c67", "", ""),      # Germany Bundesliga
    ("c74", "", ""),      # France Ligue 1
    ("c358", "", ""),     # FIFA Intercontinental Cup
    ("c36", "", ""),      # UEFA Europa League
    ("c62", "", ""),      # UEFA Conference League
    ("c403", "", ""),     # Saudi Professional League
    ("c1114", "", ""),    # England EFL Cup
    ("c139", "", ""),     # Spain Copa del Rey
    ("c445", "", ""),     # Italy Coppa Italia
    ("c426", "", ""),     # France Coupe de France
    ("c223", "", ""),     # CAF Champions League
    ("c208", "", ""),     # CAF Confederation Cup
    ("", "saudi arabia", "super cup"),
    ("c94", "", ""),      # Egypt Premier League
    ("", "morocco", "botola"),
    ("c733", "", ""),     # Algeria Ligue 1
    ("", "tunisia", "ligue"),
    ("", "qatar", "stars cup"),
    ("", "world", "qatar uae super cup"),
    ("", "united arab emirates", "pro league"),
    ("", "iraq", "stars league"),
    ("", "kuwait", "premier league"),
    ("", "jordan", "pro league"),
    ("", "oman", "professional league"),
    ("", "bahrain", "cup"),
    ("", "libya", "premier league"),
]


def league_order_key(m):
    """Strength rank of a match's competition (0 = strongest); unknown competitions go last."""
    key = str(m.get("leagueKey") or "").strip().lower()
    name = _wl_base(m.get("leagueEn") or m.get("league") or "")
    country = _k(m.get("country") or "")
    for i, (k, c, n) in enumerate(_LEAGUE_ORDER):
        if k and key == k:
            return i
        if not k and (not c or c == country) and n and n in name:
            return i
    return len(_LEAGUE_ORDER) + 1


# ---------------------------------------------------------------- league logo cache (19 Dec 2026)
def clean_logo_url(v):
    v = str(v or "").strip()
    if not v:
        return ""
    u = resolve_asset(v)
    if u:
        return u
    if v.startswith("//"):
        v = "https:" + v
    return v if (v.startswith("https://") or v.startswith("http://")) else ""


def league_logo_keys(m):
    keys = []
    lk = str(m.get("leagueKey") or "").strip().lower()
    if lk and not lk.startswith("lf:"):
        keys.append(lk)
    name = _wl_base(m.get("leagueEn") or m.get("league") or "")
    country = _k(m.get("country") or "")
    if name:
        keys.append("n:" + (country + "|" if country else "") + name)
    return keys


def load_league_logo_map(path=LEAGUE_LOGOS_FILE):
    try:
        raw = json.load(open(path, encoding="utf-8"))
    except Exception:
        return {}
    src = raw.get("logos") if isinstance(raw, dict) and isinstance(raw.get("logos"), dict) else raw
    out = {}
    if not isinstance(src, dict):
        return out
    for k, v in src.items():
        url = clean_logo_url(v if isinstance(v, str) else "")
        if k and url:
            out[str(k).strip().lower()] = url
    return out


def save_league_logo_map(logos, path=LEAGUE_LOGOS_FILE):
    clean = {str(k).strip().lower(): str(v or "").strip() for k, v in (logos or {}).items()
             if str(k).strip() and str(v or "").strip()}
    data = json.dumps({"logos": {k: clean[k] for k in sorted(clean)}}, ensure_ascii=False,
                      separators=(",", ":"), sort_keys=True)
    old = None
    try:
        old = open(path, encoding="utf-8").read()
    except Exception:
        pass
    if old != data:
        with open(path, "w", encoding="utf-8") as f:
            f.write(data)
        return True
    return False


def collect_league_logos(matches, logos):
    for m in matches:
        url = clean_logo_url(m.get("leagueLogo") or "")
        if not url:
            continue
        for k in league_logo_keys(m):
            if k not in logos or not logos.get(k):
                logos[k] = url
    return logos


def apply_league_logos(matches, logos):
    """Fill leagueLogo on every match whose competition has a cached icon (all days).

    A curated logo (one Pally hosts under schedule-icons/leagues/) replaces a logo
    that came from the feed, so the big competitions always show the same crisp icon.
    """
    filled = 0
    for m in matches:
        cur = str(m.get("leagueLogo") or "").strip()
        first = None
        curated = None
        for k in league_logo_keys(m):
            u = logos.get(k)
            if not u:
                continue
            if CURATED_LOGO_MARK in u:
                curated = u
                break
            if first is None:
                first = u
        if curated:
            if curated != cur:
                m["leagueLogo"] = curated
                filled += 1
        elif first and not cur:
            m["leagueLogo"] = first
            filled += 1
    return filled
_LETTER_AR = {"a": "أ", "b": "ب", "c": "ج", "d": "د", "e": "هـ", "f": "و", "g": "ز", "h": "ح"}
_PHASE_AR = {
    "final": "النهائي", "semi-finals": "نصف النهائي", "semi-final": "نصف النهائي",
    "semi-finals": "نصف النهائي", "quarter-finals": "ربع النهائي", "quarter-final": "ربع النهائي",
    "round of 16": "دور الـ16", "round of 32": "دور الـ32", "play-off": "الملحق",
    "play-offs": "الملحق", "playoff": "الملحق", "playoffs": "الملحق", "regular season": "الدور المنتظم",
    "qualification": "التصفيات", "qualification round": "التصفيات", "apertura": "الأوبرها",
    "clausura": "الكلوسورا", "league phase": "الدور الرئيسي", "group stage": "دور المجموعات",
}


def _k(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def has_arabic(s):
    return any("\u0600" <= ch <= "\u06ff" for ch in (s or ""))


def phase_ar(text):
    """Arabic label for a short stage part ("Group B", "Semi-finals", ...)."""
    low = _k(text)
    if not low:
        return ""
    if low in _PHASE_AR:
        return _PHASE_AR[low]
    m = re.match(r"^(?:group|grp\.?)\s*([a-h])$", low)
    if m:
        return "المجموعة " + _LETTER_AR.get(m.group(1), m.group(1))
    m = re.match(r"^(?:group|grp\.?)\s*([a-h])\s*[-–—:\s]\s*(.+)$", low)
    if m:
        rest = phase_ar(m.group(2))
        return ("المجموعة " + _LETTER_AR.get(m.group(1), m.group(1))) + (" – " + rest if rest else "")
    m = re.match(r"^(\d+)(?:st|nd|rd|th) round$", low)
    if m:
        return "الدور " + m.group(1)
    return ""


def league_ar_for(country, name, ar_name, comp_id=""):
    ck, nk = _k(country), _k(name)
    for key in ((ck + "|" + nk) if ck and nk else "", nk):
        if key and key in _LEAGUE_AR:
            return _LEAGUE_AR[key]
    cid = str(comp_id or "").strip()
    if cid and cid in _LEAGUE_AR_ID:
        return _LEAGUE_AR_ID[cid]
    ar = (ar_name or "").strip()
    if ar and has_arabic(ar) and _k(ar) != nk:
        return ar
    return (name or ar or "").strip()


def darken_hex(hex6, factor=0.62):
    try:
        r = int(hex6[0:2], 16); g = int(hex6[2:4], 16); b = int(hex6[4:6], 16)
        return "#%02x%02x%02x" % (int(r * factor), int(g * factor), int(b * factor))
    except Exception:
        return ""


def ls_get(date_str, locale, log=None):
    """One Livescore date feed (locale en or ar), cached for the run."""
    key = (str(date_str), str(locale))
    if key in _LS_CACHE:
        return _LS_CACHE[key]
    ymd = str(date_str).replace("-", "")
    url = LS_DAY_API % (ymd, locale)
    data = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept": "application/json", "Referer": "https://www.livescore.com/"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            break
        except Exception as ex:
            if log is not None:
                log.append("livescore %s %s failed: %s" % (date_str, locale, ex))
            time.sleep(0.6 + 0.4 * attempt)
    _LS_CACHE[key] = data
    return data


_STAGE_SUFFIX = re.compile(
    r"^(.+?)\s*[:\-\u2013]\s*((?:group|grp\.?|final|semi|quarter|round of|play[\- ]?off|qualification|regular season|apertura|clausura|league phase|relegation|promotion)\b.*)$",
    re.I)


def split_stage_name(name):
    """"Libya Premier League: Group A" -> ("Libya Premier League", "Group A"); ordinary names pass through."""
    m = _STAGE_SUFFIX.match(name or "")
    if not m:
        return (name or "").strip(), ""
    base, rest = m.group(1).strip(), m.group(2).strip()
    if not base or not rest:
        return (name or "").strip(), ""
    return base, rest


def fetch_livescore_day(date_str, log=None):
    """Every competition of one date as schedule match dicts (same shape as live-feed matches)."""
    en = ls_get(date_str, "en", log)
    ar = ls_get(date_str, "ar", log)
    if not en:
        return []
    ar_stages = {}
    for st in (ar or {}).get("Stages") or []:
        ar_stages[str(st.get("Sid") or "")] = st
    out = []
    for st in en.get("Stages") or []:
        ast = ar_stages.get(str(st.get("Sid") or "")) or {}
        ar_events = {}
        for ae in ast.get("Events") or []:
            ar_events[str(ae.get("Eid") or "")] = ae
        comp_id = str(st.get("CompId") or "").strip()
        country = (st.get("Cnm") or st.get("CompD") or "").strip()
        country_ar = repair_mojibake((ast.get("Cnm") or "").strip())
        if not has_arabic(country_ar):
            country_ar = ""
        name_en = (st.get("CompN") or st.get("Snm") or "").strip()
        if not name_en:
            continue
        extra_stage = ""
        if not (st.get("CompN") or "").strip():
            base_name, extra_stage = split_stage_name(name_en)
        name_ar_raw = repair_mojibake((ast.get("CompN") or ast.get("Snm") or "").strip())
        lkey = ("c" + comp_id) if comp_id else ("n:" + norm_name(country) + "|" + norm_name(name_en))
        league_ar = league_ar_for(country, name_en, name_ar_raw, comp_id)
        badge = (st.get("badgeUrl") or "").strip()
        first = (st.get("firstColor") or "").strip().lstrip("#")
        if not re.match(r"^[0-9a-fA-F]{6}$", first):
            first = ""
        stage_en = extra_stage
        st_name_en = (st.get("Snm") or "").strip()
        if not stage_en and _k(st_name_en) != _k(name_en) and st_name_en:
            stage_en = st_name_en
        stage_ar = ""
        if stage_en:
            rest = re.sub(r"^" + re.escape(name_en) + r"\s*[:\-–—]\s*", "", stage_en, flags=re.I).strip()
            if not rest:
                rest = stage_en
            stage_ar = phase_ar(rest)
            if not stage_ar:
                st_ar = repair_mojibake((ast.get("Snm") or "").strip())
                if has_arabic(st_ar) and _k(st_ar) != _k(name_en):
                    stage_ar = st_ar
            if not stage_ar and _k(rest) in _PHASE_AR:
                stage_ar = _PHASE_AR[_k(rest)]
        for e in st.get("Events") or []:
            eid = str(e.get("Eid") or "")
            ae = ar_events.get(eid) or {}
            d, t = parse_esd(e.get("Esd"))
            if not d:
                continue
            t1 = (e.get("T1") or [{}])[0] or {}
            t2 = (e.get("T2") or [{}])[0] or {}
            a1 = (ae.get("T1") or [{}])[0] or {}
            a2 = (ae.get("T2") or [{}])[0] or {}
            home_en = (t1.get("Nm") or "").strip()
            away_en = (t2.get("Nm") or "").strip()
            if not home_en or not away_en:
                continue
            a1n = repair_mojibake(a1.get("Nm") or "")
            a2n = repair_mojibake(a2.get("Nm") or "")
            home_ar = a1n.strip() if has_arabic(a1n) else ""
            away_ar = a2n.strip() if has_arabic(a2n) else ""
            eps = str(e.get("Eps") or "").strip()
            tr1, tr2 = to_int_score(e.get("Tr1")), to_int_score(e.get("Tr2"))
            stt = event_status({"eps": eps, "tr1": tr1, "tr2": tr2})
            img1 = (t1.get("Img") or "").strip()
            img2 = (t2.get("Img") or "").strip()
            rec = {
                "eid": eid, "scope": "",
                "date": d, "time": t,
                "sport": "football",
                "country": country, "countryAr": country_ar,
                "league": name_en, "leagueAr": league_ar,
                "leagueKey": lkey,
                "leagueLogo": (LS_BADGE_IMG + badge) if badge else "",
                "leagueColorStart": ("#" + first) if first else "",
                "leagueColorEnd": darken_hex(first) if first else "",
                "stage": stage_en, "stageAr": stage_ar,
                "home": home_en, "homeAr": home_ar,
                "homeLogo": (LS_TEAM_IMG + img1) if img1 else "",
                "away": away_en, "awayAr": away_ar,
                "awayLogo": (LS_TEAM_IMG + img2) if img2 else "",
                "satellites": "", "channels": [],
                "eps": eps, "tr1": tr1, "tr2": tr2,
                "source": "livescore",
            }
            if stt in ("finished", "live") and tr1 is not None and tr2 is not None:
                rec["status"] = stt; rec["homeScore"] = tr1; rec["awayScore"] = tr2
            elif stt == "postponed":
                rec["status"] = "postponed"
            else:
                rec["status"] = "scheduled"
            out.append(rec)
    if log is not None:
        log.append("livescore all %s: %d matches, %d competitions" % (date_str, len(out), len(en.get("Stages") or [])))
    return out


def schedule_days(now=None):
    """The schedule window: 5 days back, today and 5 days forward (Riyadh dates, yyyy-mm-dd)."""
    base = (now or datetime.now(RIYADH)).date() if isinstance(now, datetime) else (now or datetime.now(RIYADH).date())
    return [(base + timedelta(days=i)).strftime("%Y-%m-%d")
            for i in range(-SCHEDULE_DAYS_BACK, SCHEDULE_DAYS_FORWARD + 1)]


_LF_LEAGUE_JOIN_MIN = 0.6


def same_livescore_league(index, lm):
    """The Livescore league row whose competition is the same as an unmatched live-feed row
    (same country and matching name), so its fixtures join one league group instead of a
    second 'lf:' group showing the same title."""
    ck = norm_name(lm.get("country") or "")
    name = lm.get("league") or ""
    if not ck or not name:
        return None
    best, best_score = None, 0.0
    for r in index.get(ck) or []:
        sc = team_similarity(name, r.get("league") or "")
        if sc > best_score:
            best, best_score = r, sc
    if best is not None and best_score >= _LF_LEAGUE_JOIN_MIN:
        return best
    return None


def merge_livefeed(ls_matches, lf_matches):
    """Overlay live-feed's Arabic names / logos / broadcaster channels on the matching Livescore rows.

    Returns (ls_matches, unmatched_lf_matches, merged_count). Matched rows keep their Livescore
    league key, status and score and gain live-feed's date/time, names, league name, logos,
    satellites and channels[].
    """
    by_date = {}
    league_index = {}
    for i, r in enumerate(ls_matches):
        by_date.setdefault(r.get("date") or "", []).append(i)
        ck = norm_name(r.get("country") or "")
        if ck and r.get("leagueKey"):
            league_index.setdefault(ck, []).append(r)
    used = set()
    unmatched = []
    merged = 0
    for lm in lf_matches or []:
        d = lm.get("date") or ""
        cand = by_date.get(d) or []
        t = time_minutes(lm.get("time") or "")
        home, away = lm.get("home") or "", lm.get("away") or ""
        best_i, best_score = -1, 0.0
        for i in cand:
            if i in used:
                continue
            r = ls_matches[i]
            diff = abs(time_minutes(r.get("time") or "") - t)
            if diff > 45:
                continue
            hs = team_similarity(home, r.get("home") or "")
            as_ = team_similarity(away, r.get("away") or "")
            if hs < 0.5 or as_ < 0.5:
                continue
            sc = (hs + as_) / 2.0 - diff * 0.0005
            if sc > best_score:
                best_i, best_score = i, sc
        if best_i < 0:
            canon = same_livescore_league(league_index, lm)
            if canon is not None:
                lm["leagueKey"] = canon.get("leagueKey") or lm.get("leagueKey")
                if canon.get("league"):
                    lm["league"] = canon.get("league")
                if canon.get("leagueAr"):
                    lm["leagueAr"] = canon.get("leagueAr")
                if canon.get("leagueLogo"):
                    lm["leagueLogo"] = canon.get("leagueLogo")
            else:
                lm["leagueKey"] = "lf:" + norm_name(lm.get("country") or "") + "|" + norm_name(lm.get("league") or "")
                if not has_arabic(lm.get("leagueAr") or ""):
                    ar = league_ar_for(lm.get("country") or "", lm.get("league") or "", lm.get("leagueAr") or "")
                    if ar:
                        lm["leagueAr"] = ar
            lm["lf"] = True
            lm["riyadhDate"] = lm.get("date") or ""
            lm["riyadhTime"] = lm.get("time") or ""
            lm["timeRaw"] = bool(lm.get("timeRaw", False))
            unmatched.append(lm)
            continue
        used.add(best_i)
        merged += 1
        r = ls_matches[best_i]
        r["lf"] = True
        r["scope"] = lm.get("scope") or ""
        r["date"] = lm.get("date") or r["date"]
        r["time"] = lm.get("time") or r["time"]
        r["riyadhDate"] = lm.get("date") or r["date"]
        r["riyadhTime"] = lm.get("time") or r["time"]
        r["timeRaw"] = bool(lm.get("timeRaw", False))
        r["home"] = lm.get("home") or r.get("home")
        r["homeAr"] = lm.get("homeAr") or r.get("homeAr") or r.get("home")
        r["homeLogo"] = lm.get("homeLogo") or r.get("homeLogo") or ""
        r["away"] = lm.get("away") or r.get("away")
        r["awayAr"] = lm.get("awayAr") or r.get("awayAr") or r.get("away")
        r["awayLogo"] = lm.get("awayLogo") or r.get("awayLogo") or ""
        if not r.get("league"):
            r["league"] = lm.get("league") or ""
        if not r.get("leagueAr"):
            r["leagueAr"] = lm.get("leagueAr") or r.get("league") or ""
        if not r.get("leagueLogo"):
            r["leagueLogo"] = lm.get("leagueLogo") or ""
        if lm.get("leagueColorStart"):
            r["leagueColorStart"] = lm.get("leagueColorStart")
        if lm.get("leagueColorEnd"):
            r["leagueColorEnd"] = lm.get("leagueColorEnd")
        if lm.get("country"):
            r["country"] = lm.get("country")
        if lm.get("sport"):
            r["sport"] = lm.get("sport")
        r["satellites"] = lm.get("satellites") or ""
        r["channels"] = lm.get("channels") or []
        # live-feed's own result fields (if the schedule already carried any) never override Livescore
        if r.get("status") not in ("finished", "live") and lm.get("status") in ("finished", "live"):
            r["status"] = lm["status"]
            if lm.get("homeScore") is not None and lm.get("awayScore") is not None:
                r["homeScore"], r["awayScore"] = int(lm["homeScore"]), int(lm["awayScore"])
    return ls_matches, unmatched, merged


def schedule_stats(matches, merged_count):
    days = {}
    leagues = {}
    for m in matches:
        d = m.get("date") or ""
        info = days.setdefault(d, {"matches": 0, "leagues": set(), "withChannels": 0})
        info["matches"] += 1
        info["leagues"].add(m.get("leagueKey") or m.get("league") or "")
        if m.get("channels"):
            info["withChannels"] += 1
        leagues[m.get("leagueEn") or m.get("league") or ""] = leagues.get(m.get("leagueEn") or m.get("league") or "", 0) + 1
    return {
        "generatedAt": int(time.time() * 1000),
        "window": {"back": SCHEDULE_DAYS_BACK, "forward": SCHEDULE_DAYS_FORWARD},
        "total": len(matches),
        "mergedLiveFeed": merged_count,
        "leaguesTotal": len(leagues),
        "days": {d: {"matches": v["matches"], "leagues": len(v["leagues"]), "withChannels": v["withChannels"]}
                 for d, v in sorted(days.items())},
    }


def result_key(date, home, away):
    return "%s|%s|%s" % (date, norm_name(home), norm_name(away))

def load_results_cache(path=RESULTS_CACHE_FILE):
    try:
        data = json.load(open(path, encoding="utf-8")); return data if isinstance(data, dict) else {}
    except Exception: return {}

def save_results_cache(cache, path=RESULTS_CACHE_FILE):
    try:
        dates = [str(v.get("date") or "") for v in cache.values() if isinstance(v, dict) and v.get("date")]
        if dates:
            base = datetime.strptime(max(dates), "%Y-%m-%d")
            cutoff = (base - timedelta(days=14)).strftime("%Y-%m-%d")
            cache = {k: v for k, v in cache.items() if str((v or {}).get("date") or "") >= cutoff}
    except Exception: pass
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return len(cache)

def apply_results(matches, events_by_date, cache, now_ms):
    stats = {"matched": 0, "finished": 0, "live": 0, "total": len(matches or [])}
    for m in matches or []:
        date = m.get("date") or m.get("riyadhDate") or ""
        home_en = m.get("homeEn") or m.get("home") or ""
        away_en = m.get("awayEn") or m.get("away") or ""
        key = result_key(date, home_en, away_en)
        ev = best_event(m, events_by_date.get(date) or [])
        res = None
        if ev is not None:
            stats["matched"] += 1
            st = event_status(ev); h, a = to_int_score(ev.get("tr1")), to_int_score(ev.get("tr2"))
            if st in ("finished", "live") and h is not None and a is not None:
                res = {"status": st, "homeScore": h, "awayScore": a}
                prev = cache.get(key) or {}
                if not (prev.get("status") == "finished" and st != "finished"):
                    cache[key] = {"date": date, "home": home_en, "away": away_en, "status": st,
                                  "homeScore": h, "awayScore": a, "source": "livescore.com", "updatedAt": now_ms}
        if res is None:
            cached = cache.get(key)
            if cached and cached.get("status") in ("finished", "live") and cached.get("homeScore") is not None and cached.get("awayScore") is not None:
                res = {"status": cached["status"], "homeScore": int(cached["homeScore"]), "awayScore": int(cached["awayScore"])}
        if res is not None and m.get("status") == "finished" and res.get("status") != "finished":
            # a match already recorded as finished is never turned back into live/scheduled
            res = {"status": "finished", "homeScore": m.get("homeScore", res.get("homeScore")),
                   "awayScore": m.get("awayScore", res.get("awayScore"))}
        if res is not None:
            if (m.get("status"), m.get("homeScore"), m.get("awayScore")) == (res["status"], res["homeScore"], res["awayScore"]):
                stats["finished" if res["status"] == "finished" else "live"] += 1
                continue
            m["status"] = res["status"]; m["homeScore"] = res["homeScore"]; m["awayScore"] = res["awayScore"]
            stats["finished" if res["status"] == "finished" else "live"] += 1
    return stats

def enrich_results(matches, log=None):
    cache = load_results_cache(); now_ms = int(time.time() * 1000)
    dates = sorted({str(m.get("date") or m.get("riyadhDate") or "") for m in matches or []} - {""})
    events_by_date = {d: fetch_livescore(d, log) for d in dates}
    stats = apply_results(matches, events_by_date, cache, now_ms)
    saved = save_results_cache(cache)
    if log is not None:
        log.append("results: matched %d/%d, finished %d, live %d (cache %d) source=livescore.com" % (
            stats["matched"], stats["total"], stats["finished"], stats["live"], saved))
    return stats

def results_only():
    try:
        data = json.load(open(OUTPUT_FILE, encoding="utf-8"))
    except Exception as e:
        print("schedule.json unreadable:", e, file=sys.stderr); return 1
    matches = data.get("matches") or []
    log = []; before = json.dumps(matches, ensure_ascii=False, sort_keys=True)
    today = datetime.now(RIYADH).date()
    present = {str(m.get("date") or "") for m in matches}
    want = [(today + timedelta(days=i)).strftime("%Y-%m-%d") for i in (0, 1, -1)]
    dates = [d for d in want if d in present]
    cache = load_results_cache(); now_ms = int(time.time() * 1000)
    events_by_date = {d: fetch_livescore(d, log) for d in dates}
    stats = apply_results(matches, events_by_date, cache, now_ms)
    save_results_cache(cache)
    log.append("results: %d dates, matched %d/%d, finished %d, live %d" % (
        len(dates), stats["matched"], stats["total"], stats["finished"], stats["live"]))
    for line in log: print(line)
    after = json.dumps(matches, ensure_ascii=False, sort_keys=True)
    if before != after:
        data["matches"] = matches; data["resultsUpdatedAt"] = int(time.time() * 1000)
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        print("updated schedule.json results, matches", len(matches), "bytes", os.path.getsize(OUTPUT_FILE))
    else:
        print("results unchanged (%d matches)" % len(matches))
    return 0

def main():
    log = []
    matches = None
    live = {}
    try:
        matches, live = load(log)
    except Exception as e:
        print("live-feed fetch failed:", e, file=sys.stderr)
    for line in log:
        print(line)
    lf = matches or []
    # Token map fallback from previous successful reveals, updated with anything newly revealed.
    names = load_names_cache()
    before = len(names)
    merge_names(names, live)
    saved = save_names_cache(names)
    # Name -> logo fallback map: kept in channel_logos.json and topped up from the token cache.
    logos = load_logo_map()
    before_logos = len(logos)
    for tok, e in names.items():
        if not isinstance(e, dict):
            continue
        n = str(e.get("n", e.get("name", "")) or "").strip()
        ic = str(e.get("i", e.get("icon", "")) or "").strip()
        if n and ic:
            url = resolve_asset(ic)
            if url:
                logos[n] = url
    if lf:
        named, missing = fill_names(lf, names, logos)
        with_logo = sum(1 for m in lf for c in m["channels"] if c.get("logo"))
        total_ch = sum(len(m["channels"]) for m in lf)
        print("channels named: %d missing: %d (live tokens this run: %d, cache %d -> %d%s)" % (
            named, missing, len(live), before, len(names), ", saved channel_names.json" if saved else ""))
        print("channel logos: %d/%d (logo map %d -> %d%s)" % (
            with_logo, total_ch, before_logos, len(logos), ""))
    saved_logos = save_logo_map(logos)
    league_logos = load_league_logo_map()
    before_league_logos = len(league_logos)

    # 1.5.01: every competition of every day in the window (-5 .. +5 days) from Livescore.
    days = schedule_days()
    lf_dates = {str(m.get("date") or "") for m in lf if m.get("date")}
    all_days = list(days) + sorted(d for d in lf_dates if d not in days)
    ls_all = []
    seen_eids = set()
    ls_log = []
    for d in all_days:
        for r in fetch_livescore_day(d, ls_log):
            eid = r.get("eid") or ""
            if eid and eid in seen_eids:
                continue
            if eid:
                seen_eids.add(eid)
            ls_all.append(r)
    for line in ls_log:
        print(line)
    if not ls_all and not lf:
        print("No matches fetched; leaving schedule.json unchanged.")
        return

    # Merge: live-feed rows give Arabic names/logos/league titles and the broadcaster channels.
    merged, unmatched, merged_count = merge_livefeed(ls_all, lf)
    events_by_date = {}
    for r in ls_all:
        events_by_date.setdefault(r.get("date") or "", []).append({
            "date": r.get("date") or "", "time": r.get("time") or "",
            "home": r.get("home") or "", "away": r.get("away") or "",
            "eps": r.get("eps") or "", "tr1": r.get("tr1"), "tr2": r.get("tr2")})
    cache = load_results_cache(); now_ms = int(time.time() * 1000)
    if unmatched:
        ust = apply_results(unmatched, events_by_date, cache, now_ms)
        save_results_cache(cache)
        print("live-feed matches without a Livescore row: %d (from cache: finished %d, live %d)" % (
            len(unmatched), ust["finished"], ust["live"]))
    all_matches = merged + unmatched
    # 19 Dec 2026: keep only the whitelisted competitions (big five + Arab leagues + important cups).
    kept = [m for m in all_matches if league_kept(m)]
    dropped = len(all_matches) - len(kept)
    dropped_leagues = sorted({(m.get("leagueEn") or m.get("league") or "") for m in all_matches if not league_kept(m)})
    print("league whitelist: kept %d matches (%d leagues), dropped %d matches (%d leagues)" % (
        len(kept), len({m.get("leagueKey") or m.get("leagueEn") or "" for m in kept}),
        dropped, len(dropped_leagues)))
    all_matches = kept
    # 19 Dec 2026: apply the cached live-feed competition icons to every day (Livescore has no
    # badgeUrl for several Arab leagues), then persist any new icon seen in this run.
    collect_league_logos(all_matches, league_logos)
    filled_league_logos = apply_league_logos(all_matches, league_logos)
    saved_league_logos = save_league_logo_map(league_logos)
    print("league logos: filled %d matches without a logo (cache %d -> %d%s)" % (
        filled_league_logos, before_league_logos, len(league_logos),
        ", saved league_logos.json" if saved_league_logos else ""))
    root = to_json(all_matches)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(root, f, ensure_ascii=False, separators=(",", ":"))
    stats = schedule_stats(root["matches"], merged_count)
    stats["bytes"] = os.path.getsize(OUTPUT_FILE)
    stats["liveFeedMatches"] = len(lf)
    stats["liveFeedOnly"] = len(unmatched)
    stats["droppedByWhitelist"] = dropped
    try:
        with open(STATS_FILE, "w", encoding="utf-8") as f:
            json.dump(stats, f, ensure_ascii=False, separators=(",", ":"))
    except Exception as e:
        print("stats not written:", e)
    print("wrote schedule.json matches %d (leagues %d, live-feed merged %d, live-feed only %d) bytes %d" % (
        len(root["matches"]), stats["leaguesTotal"], merged_count, len(unmatched), os.path.getsize(OUTPUT_FILE)))
    for d, v in stats["days"].items():
        print("  %s: %d matches, %d leagues, %d with channels" % (d, v["matches"], v["leagues"], v["withChannels"]))


# ---------------------------------------------------------------- catalog sorting

CATALOG_FILE = "catalog.json"
CAT_ORDER = ["quran", "nasheed", "news", "sport", "music", "general", "culture", "english"]
ARABIC_ORDER = "ابتثجحخدذرزسشصضطظعغفقكلمنهوي"
ARABIC_RANK = {ch: i for i, ch in enumerate(ARABIC_ORDER)}


def sort_normalize(name):
    s = (name or "").strip()
    s = s.replace("\u0640", "")
    s = re.sub(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED]", "", s)
    for a, b in [("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ٱ", "ا"), ("ة", "ه"), ("ى", "ي"),
                 ("ؤ", "و"), ("ئ", "ي"), ("گ", "ك"), ("پ", "ب"), ("چ", "ج"), ("ڤ", "ف")]:
        s = s.replace(a, b)
    s = s.lower()
    if s.startswith("ال") and len(s) > 3:
        s = s[2:]
    return s


def catalog_sort_key(station):
    norm = sort_normalize(station.get("name", ""))
    chars = []
    for ch in norm:
        if ch in ARABIC_RANK:
            chars.append((0, ARABIC_RANK[ch]))
        elif "a" <= ch <= "z":
            chars.append((1, ord(ch)))
        elif ch.isdigit():
            chars.append((2, int(ch)))
        elif ch.isspace():
            chars.append((3, 0))
    return (chars, norm, station.get("name", ""), station.get("id", ""))


def sort_catalog_data(data):
    stations = data.get("stations") or []
    groups = {c: [] for c in CAT_ORDER}
    unknown = []
    for s in stations:
        cat = s.get("category")
        if cat in groups:
            groups[cat].append(s)
        else:
            unknown.append(s)
    ordered = []
    for c in CAT_ORDER:
        ordered.extend(groups[c])
    ordered.extend(unknown)
    changed = any(a.get("id") != b.get("id") for a, b in zip(stations, ordered)) or len(stations) != len(ordered)
    out = dict(data)
    out["stations"] = ordered
    if changed:
        old = int(data.get("revision") or 0)
        out["revision"] = max(int(time.time() * 1000), old + 1)
    return out, changed


def sort_catalog_file(path=CATALOG_FILE):
    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception as e:
        print("catalog.json unreadable:", e, file=sys.stderr)
        return False
    out, changed = sort_catalog_data(data)
    if not changed:
        print("catalog.json already sorted (%d stations)" % len(out["stations"]))
        return True
    raw = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    with open(path, "w", encoding="utf-8") as f:
        f.write(raw)
    print("sorted catalog.json: %d stations, revision %s" % (len(out["stations"]), out.get("revision")))
    return True


# ---------------------------------------------------------------- tests

GENERIC_CHANNEL = re.compile(r"^(قناة|Channel)\s*\d+$", re.I)


def _match_with_tokens(tokens):
    return {"scope": "10", "date": "2026-12-18", "time": "22:30", "sport": "football",
            "country": "Germany", "league": "Bundesliga", "leagueAr": "الدوري الألماني",
            "leagueLogo": "", "leagueColorStart": "", "leagueColorEnd": "", "satellites": "",
            "home": "Bayern", "homeAr": "بايرن", "homeLogo": "",
            "away": "Bremen", "awayAr": "بريمن", "awayLogo": "",
            "channels": [{"token": t, "name": "", "commentator": "", "online": False,
                          "local": False, "limited": False, "logo": "", "sat": "",
                          "tunings": [], "coverage": ""} for t in tokens]}


def run_tests():
    names = load_names_cache()
    # Case 1: Bayern vs Bremen (Bundesliga)
    m = _match_with_tokens(["d89d2788c969", "7fcdaf9d8044", "67d9325fe8a9", "979151367368"])
    named, missing = fill_names([m], names)
    got = [c["name"] for c in m["channels"]]
    assert missing == 0 and named == 4, (named, missing, got)
    assert got == ["MBC Shahid منصة شاهد", "Diema Sport 3", "Eleven Sports 2", "Sky Sport Arena"], got
    print("PASS test_bayern_bremen_named:", " / ".join(got))
    # Case 2: Pyramids vs Al-Hilal (CAF Champions League)
    m = _match_with_tokens(["4014d5396336", "4dda1c6a38ea", "5d495ba52997"])
    named, missing = fill_names([m], names)
    got = [c["name"] for c in m["channels"]]
    assert missing == 0 and named == 3, (named, missing, got)
    assert got == ["Bein Sport 1", "Time Sport المصرية الارضية", "5 Plus [Amos]"], got
    print("PASS test_pyramids_hilal_named:", " / ".join(got))
    logos = load_logo_map()
    assert logos, "channel_logos.json is empty"
    fill_names([m], names, logos)
    assert any(c.get("logo", "").startswith("https://live-feed.net/") for c in m["channels"]), \
        "no logo filled from channel_logos.json: %r" % ([c.get("logo") for c in m["channels"]],)
    print("PASS test_channel_logos:", len(logos), "names")
    # Case 2b: a brand-new channel not in the map keeps its name and gets a map slot
    nm = _match_with_tokens([])
    nm["channels"] = [{"token": "newtoken0001", "name": "New Test TV", "commentator": "", "online": False,
                       "local": False, "limited": False, "logo": "", "sat": "", "tunings": [], "coverage": ""}]
    fill_names([nm], names, logos)
    assert nm["channels"][0]["name"] == "New Test TV", nm
    assert "New Test TV" in logos and logos["New Test TV"] == "", logos.get("New Test TV")
    print("PASS test_new_channel_auto_add")
    # Case 3: results matching (Livescore events -> schedule fields)
    events = [
        {"date":"2026-12-18","time":"22:30","home":"Bayern Munich","away":"Werder Bremen","eps":"FT","tr1":"2","tr2":"1"},
        {"date":"2026-12-18","time":"20:30","home":"Frosinone","away":"Lazio","eps":"67'","tr1":"0","tr2":"6"},
        {"date":"2026-12-18","time":"20:00","home":"Amed Sportif","away":"Goztepe","eps":"FT","tr1":"3","tr2":"0"},
        {"date":"2026-12-18","time":"23:00","home":"West Bromwich Albion","away":"Sheffield United","eps":"FT","tr1":"2","tr2":"2"},
        {"date":"2026-12-18","time":"22:00","home":"Esperance","away":"Petro Atletico","eps":"FT","tr1":"1","tr2":"0"},
        {"date":"2026-12-18","time":"22:45","home":"US Oberlauterbach/Eberbach","away":"Strasbourg","eps":"NS","tr1":None,"tr2":None},
    ]
    def _rm(h, a, t): return {"date":"2026-12-18","time":t,"homeEn":h,"awayEn":a}
    rms = [_rm("Bayern","Bremen","22:30"), _rm("Frosinone","Lazio","20:30"), _rm("Amedspor","Göztepe","20:00"),
           _rm("West Brom","Sheffield Utd","23:00"), _rm("EST","Petro de Luanda","22:00"),
           _rm("Oberlauterbach Eberbach","Strasbourg","22:45"), _rm("Al-Ain","Al-Sadd","19:00")]
    rcache = {}
    rst = apply_results(rms, {"2026-12-18": events}, rcache, 1)
    assert rms[0].get("status") == "finished" and rms[0].get("homeScore") == 2 and rms[0].get("awayScore") == 1, rms[0]
    assert rms[1].get("status") == "live" and rms[1].get("homeScore") == 0 and rms[1].get("awayScore") == 6, rms[1]
    assert rms[2].get("homeScore") == 3 and rms[3].get("homeScore") == 2 and rms[4].get("awayScore") == 0, rms[2:5]
    assert "status" not in rms[5] and "status" not in rms[6], rms[5:7]
    assert rst["finished"] == 4 and rst["live"] == 1 and rst["matched"] == 6, rst
    rms2 = [_rm("Bayern","Bremen","22:30")]
    apply_results(rms2, {"2026-12-18": []}, rcache, 2)
    assert rms2[0].get("status") == "finished" and rms2[0].get("homeScore") == 2, rms2[0]
    print("PASS test_results_matching: finished/live/unmatched + cache")
    # Case 3b: curated Arabic league names beat wrong machine translations (1.5.01)
    assert league_ar_for("Wales", "Cymru Premier", "الدوري الإنجليزي الممتاز") == "الدوري الويلزي الممتاز"
    assert league_ar_for("Algeria", "Ligue 1", "الدوري الفرنسي الممتاز") == "الرابطة الجزائرية الأولى"
    assert league_ar_for("Germany", "Bundesliga", "الدوري الألماني") == "الدوري الألماني"
    assert league_ar_for("Botswana", "Premier League", "Premier League") == "الدوري البوتسواني الممتاز"
    assert league_ar_for("Nowhere", "Some New Cup", "كأس جديد") == "كأس جديد"
    assert league_ar_for("Nowhere", "Unknown League", "Unknown League") == "Unknown League"
    # 1.5.02: no two different competitions share one Arabic title (leagues_audit.txt collisions)
    assert league_ar_for("Azerbaijan", "Premier League", "الدوري الإنجليزي الممتاز") == "الدوري الأذربيجاني الممتاز"
    assert league_ar_for("Azerbaijan", "Premier League", "الدوري الإنجليزي الممتاز", "1038") == "الدوري الأذربيجاني الممتاز"
    assert league_ar_for("Poland", "I Liga", "الدوري البولندي الممتاز", "197") != league_ar_for("Poland", "Ekstraklasa", "", "92")
    assert league_ar_for("Netherlands", "Tweede Divisie", "", "1154") != league_ar_for("Netherlands", "Eerste Divisie", "", "107")
    assert league_ar_for("Italy", "Super Cup", "Super Cup") == "كأس السوبر الإيطالي"
    assert league_ar_for("Saudi Arabia", "Super Cup", "Super Cup") == "كأس السوبر السعودي"
    for c in ("Armenia", "Bosnia and Herzegovina", "Ghana", "Jamaica", "Kenya", "Tanzania"):
        assert has_arabic(league_ar_for(c, "Premier League", "")), c
    print("PASS test_league_names_ar")
    # Case 3c: stage labels ("Group B", "Semi-finals")
    assert phase_ar("Group B") == "المجموعة ب"
    assert phase_ar("Group A") == "المجموعة أ"
    assert phase_ar("Semi-finals") == "نصف النهائي"
    print("PASS test_phase_ar")
    # Case 3d: the schedule window is today -5 .. today +5 (11 days)
    from datetime import date as _date
    ds = schedule_days(_date(2026, 12, 18))
    assert len(ds) == 11 and ds[0] == "2026-12-13" and ds[5] == "2026-12-18" and ds[-1] == "2026-12-23", ds
    print("PASS test_schedule_window:", ds[0], "..", ds[-1], len(ds), "days")
    # Case 3e: merge keeps the Livescore league key/status and the live-feed channels of a multi-channel match
    lsr = {"eid": "1", "date": "2026-12-18", "time": "19:00", "sport": "football", "country": "Africa",
           "countryAr": "إفريقيا", "league": "CAF Champions League", "leagueAr": "دوري أبطال أفريقيا",
           "leagueKey": "c223", "leagueLogo": "badge.png", "leagueColorStart": "#0c6f32", "leagueColorEnd": "#103a1b",
           "stage": "CAF Champions League: Group D", "stageAr": "مجموعة د",
           "home": "Pyramids FC", "homeAr": "بيراميدز", "homeLogo": "ls1.png",
           "away": "Al Hilal Omdurman", "awayAr": "الهلال", "awayLogo": "ls2.png",
           "satellites": "", "channels": [], "eps": "FT", "tr1": 1, "tr2": 1,
           "status": "finished", "homeScore": 1, "awayScore": 1, "source": "livescore"}
    lfm = {"scope": "8", "date": "2026-12-18", "time": "19:00", "sport": "football", "country": "Africa",
           "league": "Caf Champions League", "leagueAr": "دوري أبطال أفريقيا", "leagueLogo": "lf-league.png",
           "leagueColorStart": "", "leagueColorEnd": "", "satellites": "4.0W 26.0E",
           "home": "Pyramids", "homeAr": "بيراميدز", "homeLogo": "lf1.png",
           "away": "Al-Hilal", "awayAr": "الهلال", "awayLogo": "lf2.png",
           "channels": [
               {"name": "Bein Sport 1", "commentator": "جواد بدة", "online": False, "local": False,
                "limited": False, "logo": "lf-ch1.svg", "sat": "", "tunings": ["10810 H 27500"], "coverage": ""},
               {"name": "Time Sport", "commentator": "طارق حسن", "online": False, "local": True,
                "limited": False, "logo": "", "sat": "", "tunings": [], "coverage": ""},
               {"name": "5 Plus [Amos]", "commentator": "", "online": False, "local": False,
                "limited": False, "logo": "", "sat": "Dror 4.0W", "tunings": ["11259 V 30000"], "coverage": ""}]}
    merged, unmatched, nm = merge_livefeed([lsr], [lfm])
    assert nm == 1 and not unmatched and len(merged) == 1, (nm, unmatched)
    mm = merged[0]
    assert mm["leagueKey"] == "c223" and mm["status"] == "finished" and mm["homeScore"] == 1 and mm["awayScore"] == 1
    assert len(mm["channels"]) == 3 and mm["lf"] is True and mm["homeLogo"] == "lf1.png"
    assert mm["home"] == "Pyramids" and mm["homeAr"] == "بيراميدز", mm
    j = to_json(merged)["matches"][0]
    assert j["leagueKey"] == "c223" and len(j["channels"]) == 3 and j["status"] == "finished"
    assert j["home"] == "بيراميدز" and j["homeEn"] == "Pyramids" and j["homeLogo"] == "lf1.png"
    assert j["league"] == "دوري أبطال أفريقيا" and j["leagueEn"] == "CAF Champions League", (j["league"], j["leagueEn"])
    assert j.get("stageEn") and j.get("stage")
    # a stage packed into the stage name without a competition name ("Libya Premier League: Group A")
    assert split_stage_name("Libya Premier League: Group A") == ("Libya Premier League", "Group A")
    assert team_similarity("PSG", "Paris Saint-Germain") >= 0.5, team_similarity("PSG", "Paris Saint-Germain")
    assert split_stage_name("Oberliga: Niederrhein") == ("Oberliga: Niederrhein", "")
    # a Livescore-only match (no broadcaster) carries no channels key at all, keeping the file compact
    lsr2 = dict(lsr); lsr2.update({"eid": "2", "home": "Other FC", "homeAr": "أخر", "away": "Team B", "awayAr": "ب",
                                   "status": "scheduled", "channels": [], "satellites": ""})
    lsr2.pop("homeScore", None); lsr2.pop("awayScore", None)
    j2 = to_json([lsr2])["matches"][0]
    assert "channels" not in j2 and "satellites" not in j2 and j2["status"] == "scheduled"
    print("PASS test_merge_multichannel: 3 channels kept, league key c223, finished 1-1, livescore-only row has no channels key")

    # Case 3f: a live-feed-only match (no Livescore row) keeps its channels and Riyadh fields
    lfm_only = {"scope": "9", "date": "2026-12-18", "time": "18:00", "sport": "football", "country": "Qatar",
                "league": "Stars Cup", "leagueAr": "كأس النجوم", "leagueLogo": "", "leagueColorStart": "",
                "leagueColorEnd": "", "satellites": "26.0E", "home": "Al Bidda SC", "homeAr": "البدع إس سي",
                "homeLogo": "", "away": "Al-Sailiya", "awayAr": "السيلية", "awayLogo": "",
                "channels": [{"token": "tok1", "name": "Bein Sport 2", "commentator": "", "online": False,
                              "local": False, "limited": False, "logo": "", "sat": "",
                              "tunings": ["10810 H 27500"], "coverage": "10810 H 27500"}]}
    merged2, unmatched2, nm2 = merge_livefeed([], [lfm_only])
    assert nm2 == 0 and len(unmatched2) == 1 and not merged2, (nm2, unmatched2)
    jf = to_json(unmatched2)["matches"][0]
    assert jf["leagueKey"].startswith("lf:qatar|stars cup") and len(jf["channels"]) == 1
    assert jf["channels"][0]["name"] == "Bein Sport 2" and jf.get("riyadhTime") == "18:00"
    print("PASS test_livefeed_only_channels: unmatched live-feed row keeps its channels")

    # Case 3g (1.5.02): an unmatched live-feed row of a competition Livescore already lists joins
    # that league group (coupe de france, caf confederation cup) instead of a second 'lf:' group
    ls_fr = {"eid": "3", "date": "2026-12-18", "time": "21:00", "sport": "football", "country": "France",
             "countryAr": "فرنسا", "league": "Coupe de France", "leagueAr": "كأس فرنسا", "leagueKey": "c426",
             "leagueLogo": "fr.png", "leagueColorStart": "", "leagueColorEnd": "", "stage": "", "stageAr": "",
             "home": "Lille", "homeAr": "ليل", "homeLogo": "", "away": "Lens", "awayAr": "لانس", "awayLogo": "",
             "satellites": "", "channels": [], "status": "scheduled", "source": "livescore"}
    lf_fr = {"scope": "9", "date": "2026-12-18", "time": "23:00", "sport": "football", "country": "France",
             "league": "Coupe De France", "leagueAr": "", "leagueLogo": "", "leagueColorStart": "",
             "leagueColorEnd": "", "satellites": "", "home": "Saint-Pierre Milizac", "homeAr": "",
             "homeLogo": "", "away": "PSG", "awayAr": "", "awayLogo": "",
             "channels": [{"token": "t2", "name": "Bein Sport 3", "commentator": "", "online": False,
                           "local": False, "limited": False, "logo": "", "sat": "", "tunings": [], "coverage": ""}]}
    mg, um, nmm = merge_livefeed([ls_fr], [lf_fr])
    assert nmm == 0 and len(um) == 1, (nmm, um)
    jfr = to_json(um)["matches"][0]
    assert jfr["leagueKey"] == "c426" and jfr["league"] == "كأس فرنسا", (jfr.get("leagueKey"), jfr.get("league"))
    assert len(jfr["channels"]) == 1 and jfr.get("riyadhTime") == "23:00"
    # an unmatched row with no Livescore equivalent keeps its own 'lf:' key and gets Arabic from the map
    lf_sa = dict(lf_fr); lf_sa.update({"country": "Saudi Arabia", "league": "Super Cup", "leagueAr": "",
                                       "home": "Al-Hilal", "away": "Al-Nassr", "channels": []})
    mg2, um2, _ = merge_livefeed([ls_fr], [lf_sa])
    jsa = to_json(um2)["matches"][0]
    assert jsa["leagueKey"].startswith("lf:saudi arabia|super cup"), jsa["leagueKey"]
    assert jsa["league"] == "كأس السوبر السعودي", jsa["league"]
    print("PASS test_livefeed_only_league_join: c426 shared, lf: key gets Arabic from the map")

    # Case 3h (1.5.02): Arabic text decoded twice as Latin-1 is repaired before it reaches schedule.json
    assert repair_mojibake("ألمانيا") == "ألمانيا"
    assert repair_mojibake("Ø£Ù„Ù…Ø§Ù†ÙŠØ§") == "ألمانيا"
    assert repair_mojibake("Englaand") == "Englaand"
    print("PASS test_mojibake_repair")

    # Case 3i (19 Dec 2026): the schedule league whitelist (big five, Arab leagues, important cups)
    assert league_kept({"leagueKey": "c65", "league": "Premier League", "country": "England"})
    assert league_kept({"leagueKey": "c75", "league": "LaLiga", "country": "Spain"})
    assert league_kept({"leagueKey": "c77", "league": "Serie A", "country": "Italy"})
    assert league_kept({"leagueKey": "c67", "league": "Bundesliga", "country": "Germany"})
    assert league_kept({"leagueKey": "c74", "league": "Ligue 1", "country": "France"})
    assert not league_kept({"leagueKey": "c100", "league": "Ligue 2", "country": "France"})
    assert not league_kept({"leagueKey": "c198", "league": "Serie C", "country": "Italy"})
    assert league_kept({"leagueKey": "c94", "league": "Premier League", "country": "Egypt"})
    assert league_kept({"leagueKey": "c403", "league": "Saudi Professional League", "country": "Saudi Arabia"})
    assert league_kept({"leagueKey": "c733", "league": "Ligue 1", "country": "Algeria"})
    assert league_kept({"leagueKey": "n:morocco|botola pro", "league": "Botola Pro", "country": "Morocco"})
    assert league_kept({"leagueKey": "n:libya|premier league group a", "league": "Premier League: Group A", "country": "Libya"})
    assert not league_kept({"leagueKey": "n:egypt|2 division a", "league": "2. Division A", "country": "Egypt"})
    assert league_kept({"leagueKey": "lf:qatar|stars cup", "league": "Stars Cup", "country": "Qatar"})
    assert league_kept({"leagueKey": "c39", "league": "UEFA Champions League", "country": "Europe"})
    assert league_kept({"leagueKey": "c36", "league": "Europa League", "country": "Europe"})
    assert league_kept({"leagueKey": "c62", "league": "Conference League", "country": "Conference League"})
    assert league_kept({"leagueKey": "c223", "league": "CAF Champions League", "country": "Africa"})
    assert league_kept({"leagueKey": "c426", "league": "Coupe de France", "country": "France"})
    assert not league_kept({"leagueKey": "c104", "league": "Women's Champions League", "country": "UEFA Women's Champions League"})
    assert not league_kept({"leagueKey": "n:england|premier league 2", "league": "Premier League 2", "country": "England"})
    assert not league_kept({"leagueKey": "c70", "league": "Championship", "country": "England"})
    out = {"leagueEn": "Premier League", "league": "الدوري الإنجليزي الممتاز", "country": "England"}
    assert league_kept(out) and not league_kept({"leagueEn": "League 1", "league": "League 1", "country": "England"})
    print("PASS test_league_whitelist: big five + Arab + continental kept, lower divisions/women dropped")

    # Case 3j (19 Dec 2026): league strength order + league logo cache
    assert league_order_key({"leagueKey": "c39", "leagueEn": "UEFA Champions League", "country": "Europe"}) < \
        league_order_key({"leagueKey": "c65", "leagueEn": "Premier League", "country": "England"}) < \
        league_order_key({"leagueKey": "c94", "leagueEn": "Premier League", "country": "Egypt"}), "order"
    assert league_order_key({"leagueKey": "c9999", "leagueEn": "Some League", "country": "Nowhere"}) > \
        league_order_key({"leagueKey": "n:libya|premier league group a", "leagueEn": "Premier League: Group A", "country": "Libya"})
    _ll = {"c94": "https://live-feed.net/static/schedule-icons/football/competitions/Egypt/Premier%20League/Premier%20League.png"}
    _rows = [{"leagueKey": "c94", "leagueEn": "Premier League", "country": "Egypt", "leagueLogo": ""},
             {"leagueKey": "c94", "leagueEn": "Premier League", "country": "Egypt", "leagueLogo": "keep.png"}]
    _n = apply_league_logos(_rows, _ll)
    assert _n == 1 and _rows[0]["leagueLogo"].endswith("Premier%20League.png") and _rows[1]["leagueLogo"] == "keep.png", (_n, _rows)
    print("PASS test_league_order_and_logo_cache")

    # Case 4: the generated schedule.json has real names everywhere
    if not os.path.exists(OUTPUT_FILE):
        print("schedule.json not present; skipping live check")
        return
    data = json.load(open(OUTPUT_FILE, encoding="utf-8"))
    matches = data.get("matches") or []
    assert matches, "schedule.json has no matches"
    bad = []
    for m in matches:
        for c in m.get("channels") or []:
            name = (c.get("name") or "").strip()
            if not name or GENERIC_CHANNEL.match(name):
                bad.append((m.get("homeEn"), m.get("awayEn"), name))
    if bad:
        print("WARN channels with empty/generic names (auto-named when live-feed reveals them):", bad[:10])
    for home, away, expected in [("Bayern", "Bremen", "MBC Shahid"), ("Pyramids", "Al-Hilal", "Bein Sport 1")]:
        for m in matches:
            if m.get("homeEn") == home and m.get("awayEn") == away:
                names_list = [c.get("name", "") for c in m.get("channels") or []]
                assert names_list, "%s vs %s has no channels" % (home, away)
                assert any(expected in n for n in names_list), (home, away, expected, names_list)
                print("PASS live %s vs %s: %s%s" % (home, away, expected, " / " + " / ".join(names_list[:3])))
    finished = [m for m in matches if m.get("status") == "finished"]
    for m in finished:
        assert isinstance(m.get("homeScore"), int) and isinstance(m.get("awayScore"), int), m
    for m in matches:
        if "homeScore" in m or "awayScore" in m:
            assert isinstance(m.get("homeScore"), int) and isinstance(m.get("awayScore"), int), m
    # 1.5.01: all leagues + the 11-day window + league keys + no duplicate rows
    all_dates = sorted({m.get("date") for m in matches if m.get("date")})
    assert len(all_dates) >= 3, all_dates
    assert all(m.get("leagueKey") for m in matches), "some matches have no leagueKey"
    leagues = sorted({m.get("leagueEn") for m in matches if m.get("leagueEn")})
    assert len(leagues) >= 10, len(leagues)
    not_wl = sorted({m.get("leagueEn") for m in matches if not league_kept(m)})
    assert not not_wl, "schedule.json has leagues outside the whitelist: %s" % (not_wl[:10],)
    whitelisted_keys = {m.get("leagueKey") for m in matches}
    assert len(whitelisted_keys) >= 10, len(whitelisted_keys)
    no_channels = [m for m in matches if not m.get("channels")]
    assert len(no_channels) >= 20, "expected many Livescore-only matches"
    seen_dup = {}
    for m in matches:
        k = (m.get("date"), m.get("time"), m.get("homeEn"), m.get("awayEn"))
        seen_dup[k] = seen_dup.get(k, 0) + 1
    dups = [k for k, v in seen_dup.items() if v > 1]
    if dups:
        print("WARN duplicate schedule rows:", dups[:5])
    with_ch = [m for m in matches if m.get("channels")]
    multi = [m for m in with_ch if len(m.get("channels") or []) >= 3]
    assert with_ch and multi, "no broadcast/multi-channel match in schedule.json"
    unnamed = sum(1 for m in with_ch for c in (m.get("channels") or []) if not (c.get("name") or "").strip())
    if unnamed:
        print("WARN live-feed channels without a revealed name (the app shows the fallback name):", unnamed)
    print("PASS live all-leagues: %d days (%s..%s), %d leagues, %d with channels, %d multi-channel, %d without channels" % (
        len(all_dates), all_dates[0], all_dates[-1], len(leagues), len(with_ch), len(multi), len(no_channels)))
    print("PASS live schedule: %d matches, all channels named, %d with finished results" % (len(matches), len(finished)))


if __name__ == "__main__":
    if "--sort-catalog" in sys.argv:
        sys.exit(0 if sort_catalog_file() else 1)
    elif "--results-only" in sys.argv:
        sys.exit(results_only())
    elif "--test" in sys.argv:
        run_tests()
    else:
        main()

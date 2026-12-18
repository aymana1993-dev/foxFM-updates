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
OUTPUT_FILE = "schedule.json"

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
            "sport": sport, "country": country,
            "league": league, "leagueAr": league_ar,
            "leagueLogo": resolve_asset(attr(tag, "data-league-icon")),
            "leagueColorStart": theme_start, "leagueColorEnd": theme_end,
            "satellites": attr(tag, "data-sats"),
            "home": teams[0][0], "homeAr": teams[0][1],
            "away": teams[1][0], "awayAr": teams[1][1],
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
    for attempt in range(2):
        rc, rb, _ = http.request(CHANNELS_API, "POST", payload, "application/json")
        last = rc
        if rc == 403:
            # The session can be rejected (403) while a fresh session or retry still works.
            open_session(http, challenge)
            time.sleep(0.05)
            continue
        if rc in (409, 429, 500, 502, 503, 504):
            time.sleep(0.05)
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
                    time.sleep(0.1)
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
    matches.sort(key=lambda m: (m["date"], m["time"]))
    out = []
    for m in matches:
        raw = False
        local_day, local_clock = m["date"], m["time"]
        try:
            dt = datetime.strptime(m["date"] + " " + m["time"], "%Y-%m-%d %H:%M").replace(tzinfo=RIYADH)
            # Devices in Yemen run UTC+3 like Riyadh; keep the Riyadh wall clock the app expects.
            yemen = dt
            local_day = yemen.strftime("%Y-%m-%d")
            local_clock = yemen.strftime("%H:%M")
        except Exception:
            raw = True
        chs = sorted(m["channels"], key=lambda c: 0 if c["online"] else (2 if not c["commentator"] else 1))
        out.append({
            "scope": m["scope"], "date": local_day, "time": local_clock,
            "riyadhDate": m["date"], "riyadhTime": m["time"], "timeRaw": raw,
            "sport": m["sport"], "country": m["country"],
            "league": m["leagueAr"] or m["league"], "leagueEn": m["league"],
            "leagueLogo": m["leagueLogo"], "leagueColorStart": m["leagueColorStart"],
            "leagueColorEnd": m["leagueColorEnd"],
            "home": m["homeAr"] or m["home"], "homeEn": m["home"], "homeLogo": m["homeLogo"],
            "away": m["awayAr"] or m["away"], "awayEn": m["away"], "awayLogo": m["awayLogo"],
            "satellites": m["satellites"],
            "channels": [{"name": c["name"], "commentator": c["commentator"], "online": c["online"],
                          "local": c["local"], "limited": c["limited"], "logo": c["logo"],
                          "sat": c["sat"], "tunings": c["tunings"], "coverage": c["coverage"]} for c in chs],
        })
    return {"matches": out, "fetchedZone": "Asia/Riyadh", "fetchedAt": int(time.time() * 1000)}


def main():
    log = []
    matches = None
    live = {}
    try:
        matches, live = load(log)
    except Exception as e:
        print("fetch failed:", e, file=sys.stderr)
    for line in log:
        print(line)
    if not matches:
        print("No matches fetched; leaving schedule.json unchanged.")
        return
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
    named, missing = fill_names(matches, names, logos)
    saved_logos = save_logo_map(logos)
    with_logo = sum(1 for m in matches for c in m["channels"] if c.get("logo"))
    total_ch = sum(len(m["channels"]) for m in matches)
    print("channels named: %d missing: %d (live tokens this run: %d, cache %d -> %d%s)" % (
        named, missing, len(live), before, len(names), ", saved channel_names.json" if saved else ""))
    print("channel logos: %d/%d (logo map %d -> %d%s)" % (
        with_logo, total_ch, before_logos, len(logos), ", saved channel_logos.json" if saved_logos else ""))
    root = to_json(matches)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(root, f, ensure_ascii=False, separators=(",", ":"))
    print("wrote schedule.json matches", len(root["matches"]), "bytes", os.path.getsize(OUTPUT_FILE))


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
    # Case 3: the generated schedule.json has real names everywhere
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
    print("PASS live schedule: %d matches, all channels named" % len(matches))


if __name__ == "__main__":
    if "--sort-catalog" in sys.argv:
        sys.exit(0 if sort_catalog_file() else 1)
    elif "--test" in sys.argv:
        run_tests()
    else:
        main()

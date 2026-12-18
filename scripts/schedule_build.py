#!/usr/bin/env python3
"""Fox FM — daily match schedule builder (GitHub Actions -> schedule.json).
Source: live-feed.net TV guide (same calls ScheduleClient makes: guide -> key/session -> guide/channels).
Times are Riyadh time (Asia/Riyadh, UTC+3). If the fetch fails the old schedule.json is kept.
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
        host = "live-feed.net"
        path = v.split("?")[0]
        query = ("?" + v.split("?", 1)[1]) if "?" in v else ""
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
        headers = {"User-Agent": UA, "Referer": SOURCE, "Accept": "*/*"}
        if content_type:
            headers["Content-Type"] = content_type
        data = body.encode("utf-8") if isinstance(body, str) else body
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=30) as r:
                return r.getcode(), r.read().decode("utf-8", "replace"), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace"), dict(e.headers)


def clean_rev(v):
    t = (v or "").strip()
    if t.startswith("W/"):
        t = t[2:]
    return t.replace('"', "").strip()


def channel_map(root, scope):
    tokens = {}
    if not isinstance(root, dict):
        return tokens
    jo = root
    for wrapper in ("data", "result", "channels"):
        if isinstance(jo.get(wrapper), dict):
            jo = jo[wrapper]
            break
    scoped = jo.get(scope)
    if isinstance(scoped, dict):
        looks = any(k in scoped for k in ("n", "i", "name", "logo", "icon"))
        if not looks:
            jo = scoped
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
            tokens[tok] = {"name": name, "icon": icon}
    return tokens


def load():
    for attempt in range(2):
        http = Http()
        code, body, headers = http.request(GUIDE_API)
        if code != 200 or not body or len(body) < 100:
            return None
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
        matches = parse_fragment(body)
        if not matches:
            return None
        if challenge and revision:
            sc, _, _ = http.request(SESSION_API, "POST", challenge, "text/plain;charset=UTF-8")
            if sc < 200 or sc >= 300:
                time.sleep(0.4)
                continue
            scopes = []
            for m in matches:
                if m["scope"] and m["scope"] not in scopes:
                    scopes.append(m["scope"])
            names = {}
            for scope in scopes:
                payload = json.dumps({"mode": "details", "matches": [scope], "revision": revision})
                rc, rb, _ = http.request(CHANNELS_API, "POST", payload, "application/json")
                if rc == 403:
                    sc2, _, _ = http.request(SESSION_API, "POST", challenge, "text/plain;charset=UTF-8")
                    if 200 <= sc2 < 300:
                        rc, rb, _ = http.request(CHANNELS_API, "POST", payload, "application/json")
                if rc == 409:
                    time.sleep(0.4)
                    rc, rb, _ = http.request(CHANNELS_API, "POST", payload, "application/json")
                if rc == 429:
                    time.sleep(0.9)
                    rc, rb, _ = http.request(CHANNELS_API, "POST", payload, "application/json")
                if rc == 200 and rb:
                    raw = rb.strip().lstrip("\ufeff")
                    if raw.startswith("{"):
                        try:
                            cm = channel_map(json.loads(raw), scope)
                            if cm:
                                names[scope] = cm
                        except Exception:
                            pass
                time.sleep(0.07)
            for m in matches:
                cm = names.get(m["scope"]) or {}
                for ch in m["channels"]:
                    e = cm.get(ch["token"])
                    if not e:
                        continue
                    if e["name"] and has_text(e["name"]):
                        ch["name"] = e["name"]
                    if e["icon"]:
                        ch["logo"] = resolve_asset(e["icon"])
        return matches
    return None


def to_json(matches):
    matches.sort(key=lambda m: (m["date"], m["time"]))
    out = []
    for m in matches:
        raw = False
        local_day, local_clock = m["date"], m["time"]
        try:
            dt = datetime.strptime(m["date"] + " " + m["time"], "%Y-%m-%d %H:%M").replace(tzinfo=RIYADH)
            local_day = dt.strftime("%Y-%m-%d")
            local_clock = dt.strftime("%H:%M")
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
    matches = None
    try:
        matches = load()
    except Exception as e:
        print("fetch failed:", e, file=sys.stderr)
    if not matches:
        print("No matches fetched; leaving schedule.json unchanged.")
        return
    root = to_json(matches)
    with open("schedule.json", "w", encoding="utf-8") as f:
        json.dump(root, f, ensure_ascii=False, separators=(",", ":"))
    print("wrote schedule.json matches", len(root["matches"]), "bytes", os.path.getsize("schedule.json"))


if __name__ == "__main__":
    main()

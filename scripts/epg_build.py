#!/usr/bin/env python3
"""Fox FM — daily EPG builder (runs in GitHub Actions, writes epg.json).

1.44 (18 Dec 2026):
  * 4 days only (the guide sources offer 4 days; the 5th/last day was removed).
  * Two languages, each with its own days map: "ar" and "en".
      - beIN official EPG page endpoint (same one FoxFM 1.6.1 uses):
          English: /en/epg-ajax-template/?...&language=EN...&postid=25356
          Arabic : /ar/epg-ajax-template/?...&language=AR...&postid=25344
        Covers Fox FM 1-9 (= beIN SPORTS 1-9), Fox FM Xtra 1-3, Fox FM EN 1-2,
        Fox FM FR 1-2 and Fox FM Alkass 5-8 (channel names from the data-img logo file).
      - StarzPlay 1-2 (= STARZPLAY Sports 1-2, formerly Abu Dhabi Sports 1-2):
        epgshare01 AE1 XMLTV. English ids: en:.STARZPLAY.Sports.1.ae / .2.ae
        Arabic ids: ar:.1.أبوظبي.الرياضية.ae / ar:.2.أبوظبي.الرياضية.ae
        (and ar:.ستارز.بلاي.سبورتس.1.ae for channel 1).
  * Channels with no reliable public guide were searched and documented in REPORT.md
    and are not produced here: Shasha 1-2, Shahid 1-2, Thmanyah 1-3.

Output schema (read by the app's EpgClient v2):
  {"fetchedAt": ms, "sourceZone": "GMT+03:00", "sources": {...},
   "langs": {
     "ar": {"YYYY-MM-DD": {"date": "YYYY-MM-DD", "items": [
        {"channel": "beIN SPORTS 1", "title": "...", "live": false,
         "category": "...", "start": ms, "end": ms}]}},
     "en": {...}
   }}

If every source fails for a language, that language keeps its previous days
(stale-while-revalidate); if nothing at all succeeds, epg.json is left untouched.
"""
import gzip
import html
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

BEIN_API = ("https://www.bein.com/{path}/epg-ajax-template/?action=epg_fetch&category=sports"
            "&serviceidentity=bein.net&offset=0&mins=00&cdate={date}&language={lang}"
            "&postid={postid}&loadindex=0")
SRC_TZ = timezone(timedelta(hours=3))  # beIN page times are GMT+03:00
DAYS = 4
UA = "Mozilla/5.0 (Linux; Android) FoxFM"
ITEM = re.compile(
    r"<li live='(\d)'[^>]*?data-img='([^']*)'[^>]*?category='([^']*)'[^>]*>.*?"
    r"<p class=title>(.*?)</p>.*?data-start='([^']*)'[^>]*?data-end='([^']*)'",
    re.DOTALL)
TAGS = re.compile(r"<[^>]+>")
SPACES = re.compile(r"\s+")
PROG_START = re.compile(
    r"^\s*<programme[^>]*?start=\"(\d{14})\s+([+-]\d{4})\"[^>]*?stop=\"(\d{14})\s+([+-]\d{4})\"[^>]*?channel=\"([^\"]*)\"",
    re.DOTALL)
PROG_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL)
PROG_CAT = re.compile(r"<category[^>]*>(.*?)</category>", re.DOTALL)

AE1_XML_GZ = "https://epgshare01.online/epgshare01/epg_ripper_AE1.xml.gz"
# channel id -> app guide key
STARZ_IDS = {
    "en:.STARZPLAY.Sports.1.ae": "STARZPLAY Sports 1",
    "en:.STARZPLAY.Sports.2.ae": "STARZPLAY Sports 2",
    "ar:.1.أبوظبي.الرياضية.ae": "STARZPLAY Sports 1",
    "ar:.2.أبوظبي.الرياضية.ae": "STARZPLAY Sports 2",
    "ar:.ستارز.بلاي.سبورتس.1.ae": "STARZPLAY Sports 1",
}
# which StarzPlay ids belong to which language map
STARZ_LANG = {
    "en": ["en:.STARZPLAY.Sports.1.ae", "en:.STARZPLAY.Sports.2.ae"],
    "ar": ["ar:.1.أبوظبي.الرياضية.ae", "ar:.2.أبوظبي.الرياضية.ae",
           "ar:.ستارز.بلاي.سبورتس.1.ae", "en:.STARZPLAY.Sports.1.ae", "en:.STARZPLAY.Sports.2.ae"],
}

# Guide keys the app maps its channels to (EpgClient.guideKeyForChannel).
BEIN_WANTED = set(
    ["beIN SPORTS %d" % i for i in range(1, 10)]
    + ["Alkass %d" % i for i in range(5, 9)]
    + ["beIN XTRA %d" % i for i in range(1, 4)]
    + ["beIN 1 English", "beIN 2 English", "beIN 1 French", "beIN 2 French"]
)
STARZ_KEYS = set(STARZ_IDS.values())


def channel_from_image(data_img):
    raw = (data_img or "").strip().split("?")[0]
    fname = raw.rsplit("/", 1)[-1].upper()
    dot = fname.rfind(".")
    if dot > 0:
        fname = fname[:dot]
    if "NEWS" in fname:
        return ""
    m = re.search(r"ALKASS_?(\d+)", fname)
    if m:
        return "Alkass " + m.group(1)
    m = re.search(r"MAX_?(\d+)", fname)
    if m:
        return "beIN MAX " + m.group(1)
    m = re.search(r"XTRA_?(?:DIGITAL_)?0?(\d+)", fname)
    if m:
        return "beIN XTRA " + m.group(1)
    if "ENGLISH" in fname:
        m = re.search(r"(?:SPORTS?_?)?(\d)\d?", fname)
        if m:
            return "beIN " + m.group(1) + " English"
    if "FRENCH" in fname:
        m = re.search(r"(?:SPORTS?_?)?(\d)\d?", fname)
        if m:
            return "beIN " + m.group(1) + " French"
    if "FTA" in fname:
        return "beIN SPORTS FTA"
    if fname.startswith("4K"):
        return "beIN 4K"
    m = re.search(r"SPORTS?_?(\d)\d?", fname)
    if m:
        return "beIN SPORTS " + m.group(1)
    m = re.search(r"BEIN_?([1-9])\b", fname)
    if m:
        return "beIN " + m.group(1)
    return "beIN"


def clean_text(s):
    t = TAGS.sub(" ", s or "")
    t = html.unescape(t)
    return SPACES.sub(" ", t).strip()


def download(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def parse_bein_day(page, wanted):
    items = []
    if not page:
        return items
    for m in ITEM.finditer(page):
        try:
            channel = channel_from_image(m.group(2))
            if not channel or channel not in wanted:
                continue
            title = clean_text(m.group(4))
            if not title:
                continue
            start = int(datetime.strptime(m.group(5).strip(), "%Y-%m-%d %H:%M:%S")
                        .replace(tzinfo=SRC_TZ).timestamp() * 1000)
            end = int(datetime.strptime(m.group(6).strip(), "%Y-%m-%d %H:%M:%S")
                      .replace(tzinfo=SRC_TZ).timestamp() * 1000)
            items.append({
                "channel": channel,
                "title": title,
                "live": m.group(1) == "1",
                "category": clean_text(m.group(3)),
                "start": start,
                "end": end,
            })
        except Exception:
            continue
    items.sort(key=lambda x: (x["channel"], x["start"]))
    return items


def parse_starz_xml():
    """Returns {"ar": [items...], "en": [items...]} from epgshare01 AE1 XMLTV (gzip)."""
    found = {"ar": [], "en": []}
    seen = {"ar": set(), "en": set()}
    try:
        req = urllib.request.Request(AE1_XML_GZ, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = resp.read()
        data = gzip.decompress(raw).decode("utf-8", "replace")
    except Exception as e:
        print("starz fetch failed:", e, file=sys.stderr)
        return found
    pos = 0
    while True:
        start = data.find("<programme", pos)
        if start < 0:
            break
        end = data.find("</programme>", start)
        if end < 0:
            break
        block = data[start:end + 12]
        pos = end + 12
        ms = PROG_START.match(block)
        if not ms:
            continue
        ch_id = ms.group(5)
        key = STARZ_IDS.get(ch_id)
        if not key:
            continue
        try:
            st = datetime.strptime(ms.group(1) + " " + ms.group(2), "%Y%m%d%H%M%S %z")
            en = datetime.strptime(ms.group(3) + " " + ms.group(4), "%Y%m%d%H%M%S %z")
        except Exception:
            continue
        mt = PROG_TITLE.search(block)
        if not mt:
            continue
        title = clean_text(html.unescape(mt.group(1)))
        if not title:
            continue
        mc = PROG_CAT.search(block)
        cat = clean_text(html.unescape(mc.group(1))) if mc else ""
        item = {
            "channel": key,
            "title": title,
            "live": False,
            "category": cat,
            "start": int(st.timestamp() * 1000),
            "end": int(en.timestamp() * 1000),
        }
        for lang, ids in STARZ_LANG.items():
            if ch_id not in ids:
                continue
            sig = (item["channel"], item["start"])
            if sig in seen[lang]:
                continue
            seen[lang].add(sig)
            found[lang].append(item)
    for lang in found:
        found[lang].sort(key=lambda x: (x["channel"], x["start"]))
        print("starz", lang, len(found[lang]))
    return found


def add_items_to_day(days, item):
    """Groups an item under its source-zone date (same day keys as beIN pages)."""
    date = datetime.fromtimestamp(item["start"] / 1000.0, SRC_TZ).strftime("%Y-%m-%d")
    day = days.setdefault(date, {"date": date, "items": []})
    sig = (item["channel"], item["start"])
    for x in day["items"]:
        if (x.get("channel"), x.get("start")) == sig:
            return
    day["items"].append(item)


def main():
    today = datetime.now(SRC_TZ).date()
    dates = [(today + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(DAYS)]

    old = {}
    out_path = "epg.json"
    if os.path.isfile(out_path):
        try:
            root_old = json.load(open(out_path, encoding="utf-8"))
            old = root_old.get("langs") or {}
            if not old and root_old.get("days"):
                old = {"en": root_old.get("days")}
        except Exception:
            old = {}

    bein_cfg = {
        "ar": {"path": "ar", "lang": "AR", "postid": "25344"},
        "en": {"path": "en", "lang": "EN", "postid": "25356"},
    }
    starz = parse_starz_xml()

    langs_out = {}
    any_ok = False
    for lang, cfg in bein_cfg.items():
        days = {}
        ok_days = 0
        for date in dates:
            url = BEIN_API.format(path=cfg["path"], date=date, lang=cfg["lang"], postid=cfg["postid"])
            page = ""
            for attempt in range(2):
                try:
                    page = download(url)
                    if page.strip():
                        break
                except Exception as e:
                    print("bein fetch failed", lang, date, attempt, e, file=sys.stderr)
                    time.sleep(2)
            items = parse_bein_day(page, BEIN_WANTED) if page.strip() else []
            if items:
                days[date] = {"date": date, "items": items}
                ok_days += 1
                print(lang, date, "bein items", len(items))
            elif date in (old.get(lang) or {}):
                days[date] = old[lang][date]
                print(lang, date, "kept previous", len(old[lang][date].get("items", [])), "items")
        if ok_days == 0 and not days:
            if old.get(lang):
                langs_out[lang] = old[lang]
            continue
        any_ok = True
        for item in starz.get(lang, []):
            add_items_to_day(days, item)
        logs = {d: v for d, v in days.items() if v.get("items")}
        langs_out[lang] = logs

    if not any_ok and not any(langs_out.values()):
        print("No source fetched; leaving epg.json unchanged.")
        return
    if not any(langs_out.values()):
        print("No data; leaving epg.json unchanged.")
        return

    root = {
        "fetchedAt": int(time.time() * 1000),
        "schema": 2,
        "sourceZone": "GMT+03:00",
        "sources": {
            "bein_en": "https://www.bein.com/en/epg-ajax-template/ (official beIN EPG endpoint, EN, postid 25356)",
            "bein_ar": "https://www.bein.com/ar/epg-ajax-template/ (official beIN EPG endpoint, AR, postid 25344)",
            "starzplay": "https://epgshare01.online/epgshare01/epg_ripper_AE1.xml.gz (STARZPLAY Sports 1-2 / Abu Dhabi Sports 1-2)",
        },
        "langs": langs_out,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(root, f, ensure_ascii=False, separators=(",", ":"))
    print("wrote", out_path, "langs", {k: len(v) for k, v in langs_out.items()},
          "bytes", os.path.getsize(out_path))


if __name__ == "__main__":
    main()

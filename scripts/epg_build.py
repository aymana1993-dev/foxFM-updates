#!/usr/bin/env python3
"""Fox FM — daily EPG builder (runs in GitHub Actions, writes epg.json).

Source: beIN official public EPG endpoint (same one FoxFM 1.6.1 uses):
https://www.bein.com/en/epg-ajax-template/?action=epg_fetch&category=sports&serviceidentity=bein.net&offset=0&mins=00&cdate=YYYY-MM-DD&language=EN&postid=25356&loadindex=0
Covers Fox FM 1-9 (= beIN SPORTS 1-9), Xtra 1-3, EN 1-2, FR 1-2, Alkass 5-8.
Channels without a reliable official guide endpoint (StarzPlay, Shasha, Thmanyah, Shahid, Live 1-4)
are not included; see the report in foxFM.
If every source fails, the existing epg.json is left untouched (stale-while-revalidate).
"""
import html
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

API = ("https://www.bein.com/en/epg-ajax-template/?action=epg_fetch&category=sports"
       "&serviceidentity=bein.net&offset=0&mins=00&cdate={date}&language=EN&postid=25356&loadindex=0")
SRC_TZ = timezone(timedelta(hours=3))
DAYS = 5
UA = "Mozilla/5.0 (Linux; Android) FoxFM"
ITEM = re.compile(
    r"<li live='(\d)'[^>]*?data-img='([^']*)'[^>]*?category='([^']*)'[^>]*>.*?"
    r"<p class=title>(.*?)</p>.*?data-start='([^']*)'[^>]*?data-end='([^']*)'",
    re.DOTALL)
TAGS = re.compile(r"<[^>]+>")
SPACES = re.compile(r"\s+")

WANTED = set(
    ["beIN SPORTS %d" % i for i in range(1, 10)]
    + ["Alkass %d" % i for i in range(5, 9)]
    + ["beIN XTRA %d" % i for i in range(1, 4)]
    + ["beIN 1 English", "beIN 2 English", "beIN 1 French", "beIN 2 French"]
)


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


def parse_day(page, date):
    items = []
    if not page:
        return items
    for m in ITEM.finditer(page):
        try:
            channel = channel_from_image(m.group(2))
            if not channel or channel not in WANTED:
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


def main():
    today = datetime.now(SRC_TZ).date()
    dates = [(today + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(DAYS)]

    old = {}
    out_path = "epg.json"
    if os.path.isfile(out_path):
        try:
            old = json.load(open(out_path, encoding="utf-8")).get("days", {})
        except Exception:
            old = {}

    days = {}
    ok_days = 0
    for date in dates:
        page = ""
        for attempt in range(2):
            try:
                page = download(API.format(date=date))
                if page.strip():
                    break
            except Exception as e:
                print("fetch failed", date, attempt, e, file=sys.stderr)
                time.sleep(2)
        items = parse_day(page, date) if page.strip() else []
        if items:
            days[date] = {"date": date, "items": items}
            ok_days += 1
            counts = {}
            for it in items:
                counts[it["channel"]] = counts.get(it["channel"], 0) + 1
            print(date, "items", len(items), "channels", len(counts))
        elif date in old:
            days[date] = old[date]
            print(date, "kept previous", len(old[date].get("items", [])), "items")

    if ok_days == 0:
        print("No day fetched; leaving epg.json unchanged.")
        return

    root = {
        "fetchedAt": int(time.time() * 1000),
        "sourceZone": "GMT+03:00",
        "sources": {
            "bein": "https://www.bein.com/en/epg-ajax-template/ (official beIN EPG endpoint)",
        },
        "days": days,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(root, f, ensure_ascii=False, separators=(",", ":"))
    print("wrote", out_path, "days", len(days), "bytes", os.path.getsize(out_path))


if __name__ == "__main__":
    main()

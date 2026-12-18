#!/usr/bin/env python3
"""Fox FM — daily EPG builder (runs in GitHub Actions, writes epg.json).

1.46 (18 Dec 2026): full Arabic titles — beIN AR returns English team/programme names, so
  team names, competitions and programme words are translated to Arabic (arabize()).
  The English section stays English.

1.44 (18 Dec 2026):
  * 4 days only (the guide sources offer 4 days; the 5th/last day was removed).
  * Two languages, each with its own days map: "ar" and "en".
      - beIN official EPG page endpoint (the same one FoxFM 1.6.1 uses):
          English: /en/epg-ajax-template/?...&language=EN...&postid=25356
          Arabic : /ar/epg-ajax-template/?...&language=AR...&postid=25344
        Covers Fox FM 1-9 (= beIN SPORTS 1-9), Fox FM Xtra 1-3, Fox FM EN 1-2,
        Fox FM FR 1-2 and Fox FM Alkass 5-8 (channel names from the data-img logo file).
      - StarzPlay 1-2 (= STARZPLAY Sports 1-2, formerly Abu Dhabi Sports 1-2):
        epgshare01 AE1 XMLTV. English ids: en:.STARZPLAY.Sports.1.ae / .2.ae
        Arabic ids: ar:.1.أبوظبي.الرياضية.ae / ar:.2.أبوظبي.الرياضية.ae
        (and ar:.ستارز.بلاي.سبورتس.1.ae for channel 1).
  * Channels with no reliable public guide were searched and documented in REPORT.md
    and are not produced here: Shasha 1-2 (no public schedule/EPG), Shahid 1-2
    (not identifiable in Shahid's public live-channel catalogue / EPG API) and
    Thmanyah 1-3 (official FAQ: no programme schedule is published yet).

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


def item_day(item):
    """The day a programme starts, in GMT+3 (Aden) - the day key it belongs to."""
    return datetime.fromtimestamp(item["start"] / 1000.0, SRC_TZ).strftime("%Y-%m-%d")


def _is_starz_placeholder(item):
    """StarzPlay's XMLTV feed pads its channels with hourly rows titled with the
    channel name; those filler rows overlap the real programmes."""
    title = (item.get("title") or "").strip().lower()
    ch = item.get("channel") or ""
    names = {ch.lower()}
    ar_name = AR_PHRASES.get(ch)
    if ar_name:
        names.add(ar_name.lower())
    return title in names


def clean_day_items(items, date):
    """Items that really start on `date` (GMT+3), once each, with no overlaps.

    beIN's day page returns every programme airing that day, including the late
    night programmes that started the previous evening and cross midnight; the
    same programme also appears on the previous day's page.  Keep each one only
    under the day it starts so a day tab never repeats a previous day's match.
    """
    seen = set()
    unique = []
    for it in items or []:
        if item_day(it) != date:
            continue
        sig = (it.get("channel"), it.get("start"))
        if sig in seen:
            continue
        seen.add(sig)
        unique.append(it)
    out = []
    by_ch = {}
    for it in unique:
        by_ch.setdefault(it.get("channel"), []).append(it)
    for ch, arr in by_ch.items():
        arr.sort(key=lambda x: (x["start"], -(x.get("end", 0) - x.get("start", 0))))
        real = [x for x in arr if not _is_starz_placeholder(x)]
        windows = [(x["start"], x["end"]) for x in real]
        kept = []
        for x in arr:
            if _is_starz_placeholder(x) and any(s < x["end"] and x["start"] < e for s, e in windows):
                continue
            kept.append(x)
        kept.sort(key=lambda x: (x["start"], -(x.get("end", 0) - x.get("start", 0))))
        last_end = None
        for x in kept:
            if last_end is not None and x["start"] < last_end:
                continue
            out.append(x)
            last_end = x.get("end", x["start"])
    out.sort(key=lambda x: (x["channel"], x["start"]))
    return out



# ---------------------------------------------------------------------------
# 1.45: Arabic titles — beIN's Arabic endpoint gives Arabic categories but English
# match/team names, so team names, competitions and common programme words are mapped
# to Arabic. The English section is left untouched.
# 1.46: Arabic titles — beIN's Arabic endpoint gives Arabic categories but English
# match/team names, so a large dictionary (teams, players, competitions, programmes,
# channels' words) plus regex rules translate every Latin title to Arabic, and any
# Latin word left (e.g. an obscure club) is transliterated into Arabic letters.
# Moijbake (double-encoded UTF-8) titles are repaired first. English stays untouched.
AR_TEAMS = {'Real Madrid': 'ريال مدريد', 'Barcelona': 'برشلونة', 'Atletico Madrid': 'أتلتيكو مدريد', 'Atlético Madrid': 'أتلتيكو مدريد', 'Athletic Bilbao': 'أتلتيك بلباو', 'Athletic Club': 'أتلتيك بلباو', 'Real Sociedad': 'ريال سوسيداد', 'Osasuna': 'أوساسونا', 'Getafe': 'خيتافي', 'Espanyol': 'إسبانيول', 'Celta de Vigo': 'سيلتا فيغو', 'Celta Vigo': 'سيلتا فيغو', 'Málaga': 'ملقا', 'Malaga': 'ملقا', 'Sevilla': 'إشبيلية', 'Valencia': 'فالنسيا', 'Villarreal': 'فياريال', 'Real Betis': 'ريال بيتيس', 'Mallorca': 'مايوركا', 'Alaves': 'ألافيس', 'Alavés': 'ألافيس', 'Girona': 'جيرونا', 'Las Palmas': 'لاس بالماس', 'Rayo Vallecano': 'رايو فاييكانو', 'Leganes': 'ليغانيس', 'Leganés': 'ليغانيس', 'Valladolid': 'بلد الوليد', 'Real Valladolid': 'بلد الوليد', 'Manchester City': 'مانشستر سيتي', 'Man City': 'مانشستر سيتي', 'Manchester United': 'مانشستر يونايتد', 'Man United': 'مانشستر يونايتد', 'Liverpool': 'ليفربول', 'Arsenal': 'أرسنال', 'Chelsea': 'تشيلسي', 'Tottenham Hotspur': 'توتنهام', 'Tottenham': 'توتنهام', 'Newcastle United': 'نيوكاسل يونايتد', 'Newcastle': 'نيوكاسل', 'Aston Villa': 'أستون فيلا', 'Everton': 'إيفرتون', 'Fulham': 'فولهام', 'Brentford': 'برينتفورد', 'Crystal Palace': 'كريستال بالاس', 'Brighton & Hove Albion': 'برايتون', 'Brighton': 'برايتون', 'West Ham United': 'وست هام يونايتد', 'West Ham': 'وست هام', 'Leeds United': 'ليدز يونايتد', 'Leeds': 'ليدز', 'Nottingham Forest': 'نوتنغهام فورست', 'AFC Bournemouth': 'بورنموث', 'Bournemouth': 'بورنموث', 'Wolverhampton': 'وولفرهامبتون', 'Wolves': 'وولفرهامبتون', 'Leicester City': 'ليستر سيتي', 'Leicester': 'ليستر', 'Southampton': 'ساوثهامبتون', 'Ipswich Town': 'إبسويتش تاون', 'Ipswich': 'إبسويتش', 'Hull City': 'هال سيتي', 'Hull': 'هال', 'Sunderland': 'سندرلاند', 'Sheffield United': 'شيفيلد يونايتد', 'Sheffield Wednesday': 'شيفيلد ونزداي', 'West Bromwich Albion': 'وست بروميتش ألبيون', 'West Bromwich': 'وست بروميتش', 'Fleetwood': 'فليتوود', 'Salford City': 'سالفورد سيتي', 'Crewe Alexandra': 'كرو ألكسندرا', 'Bradford': 'برادفورد', 'Paris Saint-Germain': 'باريس سان جيرمان', 'Paris SG': 'باريس سان جيرمان', 'PSG': 'باريس سان جيرمان', 'Marseille': 'مارسيليا', 'Olympique Marseille': 'مارسيليا', 'Olympique de Marseille': 'مارسيليا', 'Lyon': 'ليون', 'Olympique Lyonnais': 'ليون', 'Monaco': 'موناكو', 'Lille': 'ليل', 'Nice': 'نيس', 'Toulouse': 'تولوز', 'Lorient': 'لوريان', 'Le Havre': 'لوهافر', 'Le Mans': 'لومان', 'Brest': 'بريست', 'Troyes': 'تروا', 'Strasbourg': 'ستراسبورغ', 'Saint-Etienne': 'سانت إتيان', 'Saint-Étienne': 'سانت إتيان', 'Nantes': 'نانت', 'Rennes': 'رين', 'Lens': 'لانس', 'Reims': 'ريمز', 'Angers': 'أنجيه', 'Auxerre': 'أوكسير', 'Montpellier': 'مونبلييه', 'Clermont': 'كليرمون', 'Metz': 'ميتز', 'Bastia': 'باستيا', 'Pontarlier': 'بونتارلييه', 'Bayern Munich': 'بايرن ميونخ', 'Borussia Dortmund': 'بوروسيا دورتموند', 'RB Leipzig': 'لايبزيغ', 'Bayer Leverkusen': 'باير ليفركوزن', 'Eintracht Frankfurt': 'آينتراخت فرانكفورت', 'Stuttgart': 'شتوتغارت', 'Freiburg': 'فرايبورغ', 'Borussia Monchengladbach': 'بوروسيا مونشنغلادباخ', 'Juventus': 'يوفنتوس', 'Inter Milan': 'إنتر ميلان', 'Inter': 'إنتر ميلان', 'AC Milan': 'ميلان', 'Milan': 'ميلان', 'Napoli': 'نابولي', 'Roma': 'روما', 'Lazio': 'لاتسيو', 'Atalanta': 'أتالانتا', 'Fiorentina': 'فيورنتينا', 'Bologna': 'بولونيا', 'Torino': 'تورينو', 'Udinese': 'أودينيزي', 'Genoa': 'جنوى', 'Cagliari': 'كالياري', 'Verona': 'هيلاس فيرونا', 'Sassuolo': 'ساسولو', 'Empoli': 'إمبولي', 'Lecce': 'ليتشي', 'Monza': 'مونز', 'Parma': 'بارما', 'Como': 'كومو', 'Venezia': 'فينيسيا', 'Ajax': 'أياكس', 'PSV': 'آيندهوفن', 'Feyenoord': 'فينورد', 'Benfica': 'بنفيكا', 'Porto': 'بورتو', 'Sporting CP': 'سبورتينغ لشبونة', 'Sporting Lisbon': 'سبورتينغ لشبونة', 'Sporting Braga': 'سبورتينغ براغا', 'Braga': 'براغا', 'Rangers': 'رينجرز', 'Celtic': 'سيلتيك', 'Galatasaray': 'غلطة سراي', 'Fenerbahce': 'فنربخشة', 'Fenerbahçe': 'فنربخشة', 'Besiktas': 'بشكتاش', 'Beşiktaş': 'بشكتاش', 'Trabzonspor': 'طرابزون سبور', 'Kasimpasa': 'قاسم باشا', 'Kasımpaşa': 'قاسم باشا', 'Gaziantep FK': 'غازي عنتاب', 'Gaziantep': 'غازي عنتاب', 'Basaksehir': 'باشاك شهير', 'Istanbul Basaksehir': 'باشاك شهير', 'Al Hilal SC': 'الهلال', 'Al Hilal': 'الهلال', 'Al Nassr': 'النصر', 'Al Ittihad': 'الاتحاد', 'Al Ahli': 'الأهلي', 'Al Ain': 'العين', 'Al Gharafa': 'الغرافة', 'Al Sadd': 'السد', 'Al Duhail': 'الدحيل', 'Al Rayyan': 'الريان', 'Al Shabab': 'الشباب', 'Al Ettifaq': 'الاتفاق', 'Al Taawoun': 'التعاون', 'Al Fateh': 'الفتح', 'Al Khaleej': 'الخليج', 'Al Wehda': 'الوحدة', 'Al Fayha': 'الفيحاء', 'Al Riyadh': 'الرياض', 'Al Okhdood': 'الأخدود', 'Damac': 'ضمك', 'Abha': 'أبها', 'Al Hazem': 'الحزم', 'Al Tai': 'الطائي', 'Al Raed': 'الرائد', 'Al Qadsiah': 'القادسية', 'NEOM': 'نيوم', 'Pyramids FC': 'بيراميدز', 'Pyramids': 'بيراميدز', 'Zamalek': 'الزمالك', 'Esperance de Tunis': 'الترجي التونسي', 'Espérance de Tunis': 'الترجي التونسي', 'Etoile du Sahel': 'النجم الساحلي', 'Raja CA': 'الرجاء', 'Raja Casablanca': 'الرجاء', 'Wydad AC': 'الوداد', 'Wydad Casablanca': 'الوداد', 'FAR Rabat': 'الجيش الملكي', 'MAS de Fès': 'المغرب الفاسي', 'FC Nouadhibou': 'نواذيبو', 'Mamelodi Sundowns': 'ماميلودي صنداونز', 'Kaizer Chiefs': 'كايزر تشيفز', 'TP Mazembe': 'تي بي مازيمبي', 'Al Merrikh': 'المريخ', 'CR Belouizdad': 'بلوزداد', 'Belouizdad': 'بلوزداد', 'CS Constantine': 'قسنطينة', 'MC Alger': 'مولودية الجزائر', 'USM Alger': 'اتحاد الجزائر', 'Atlético Petroleos': 'بترو أتلتيكو', 'Petroleos': 'بترو أتلتيكو', 'Rivers United': 'ريفرز يونايتد', 'Enyimba': 'إنييمبا', 'Kauno Žalgiris': 'كاونو جالغيريس', 'Egnatia Rrogozhinë': 'إغناتيا', 'Universitatea Craiova': 'كرايوفا', 'CSKA Sofia': 'سسكا صوفيا', 'Thun': 'ثون', 'København': 'كوبنهاغن', 'FC Copenhagen': 'كوبنهاغن', 'Nordsjælland': 'نورشيلاند', 'KuPS': 'كوبس', 'Jablonec': 'يابلونيتس', 'Iberia 1999': 'إيبيريا 1999', 'Mjällby': 'ميالبيا', 'Gent': 'غينت', 'Brann': 'بران', 'Union Saint-Gilloise': 'سان جيلواز', 'Lincoln Red Imps': 'لينكولن ريد إيمبس', 'Panathinaikos': 'باناثينايكوس', 'Olympiacos': 'أولمبياكوس', 'AEK Athens': 'أيك أثينا', 'PAOK': 'باوك', 'Crvena zvezda': 'النجم الأحمر', 'Red Star Belgrade': 'النجم الأحمر', 'Dinamo Zagreb': 'دينامو زغرب', 'Slovan Bratislava': 'سلوفان براتيسلافا', 'Sparta Prague': 'سبارتا براغ', 'RB Salzburg': 'سالزبورغ', 'Salzburg': 'سالزبورغ', 'Shakhtar Donetsk': 'شاختار دونيتسك', 'Dynamo Kyiv': 'دينامو كييف', 'Club Brugge': 'كلوب بروج', 'Anderlecht': 'أندرلخت', 'Young Boys': 'يانغ بويز', 'Basel': 'بازل', 'Zürich': 'زيورخ', 'Servette': 'سيرفيت', 'Argentina': 'الأرجنتين', 'Spain': 'إسبانيا', 'Brazil': 'البرازيل', 'Portugal': 'البرتغال', 'France': 'فرنسا', 'Germany': 'ألمانيا', 'England': 'إنجلترا', 'Italy': 'إيطاليا', 'Netherlands': 'هولندا', 'Saudi Arabia': 'السعودية', 'Egypt': 'مصر', 'Morocco': 'المغرب', 'Tunisia': 'تونس', 'Algeria': 'الجزائر', 'Qatar': 'قطر', 'United Arab Emirates': 'الإمارات', 'UAE': 'الإمارات', 'Iraq': 'العراق', 'Jordan': 'الأردن', 'Oman': 'عُمان', 'Kuwait': 'الكويت', 'Bahrain': 'البحرين', 'Yemen': 'اليمن', 'United States': 'الولايات المتحدة', 'USA': 'الولايات المتحدة', 'Mexico': 'المكسيك', 'Japan': 'اليابان', 'South Korea': 'كوريا الجنوبية', 'Australia': 'أستراليا', 'China': 'الصين', 'Cameroon': 'الكاميرون', 'Senegal': 'السنغال', 'Nigeria': 'نيجيريا', 'Ghana': 'غانا', 'Ivory Coast': 'ساحل العاج', 'Mali': 'مالي', 'Burkina Faso': 'بوركينا فاسو', 'DR Congo': 'الكونغو الديمقراطية', 'South Africa': 'جنوب أفريقيا', 'Uzbekistan': 'أوزبكستان', 'Iran': 'إيران', 'Canada': 'كندا', 'Colombia': 'كولومبيا', 'Uruguay': 'أوروغواي', 'Chile': 'تشيلي', 'Peru': 'بيرو', 'Ecuador': 'الإكوادور', 'Paraguay': 'باراغواي', 'Venezuela': 'فنزويلا', 'Bolivia': 'بوليفيا', 'Croatia': 'كرواتيا', 'Serbia': 'صربيا', 'Poland': 'بولندا', 'Denmark': 'الدنمارك', 'Sweden': 'السويد', 'Norway': 'النرويج', 'Belgium': 'بلجيكا', 'Austria': 'النمسا', 'Switzerland': 'سويسرا', 'Czech Republic': 'التشيك', 'Czechia': 'التشيك', 'Ukraine': 'أوكرانيا', 'Turkey': 'تركيا', 'Türkiye': 'تركيا', 'Greece': 'اليونان', 'Scotland': 'اسكتلندا', 'Wales': 'ويلز', 'Ireland': 'أيرلندا', 'Slovakia': 'سلوفاكيا', 'Slovenia': 'سلوفينيا', 'Hungary': 'المجر', 'Romania': 'رومانيا', 'Bulgaria': 'بلغاريا', 'Russia': 'روسيا', 'Los Angeles Rams': 'لوس أنجلوس رامز', 'San Francisco 49ers': 'سان فرانسيسكو 49', 'Los Angeles Chargers': 'لوس أنجلوس تشارجرز', 'Atlanta': 'أتلانتا', 'Denver': 'دنفر', 'Boston': 'بوسطن', 'Washington': 'واشنطن', 'Portland': 'بورتلاند', 'Golden State Warriors': 'غولدن ستايت ووريورز', 'Deportivo de A Coruña': 'ديبورتيفو لاكورونيا', 'Deportivo de La Coruña': 'ديبورتيفو لاكورونيا', 'Deportivo': 'ديبورتيفو', 'La Corogne': 'لاكورونيا', 'Racing de Santander': 'راسينغ سانتاندير', 'Almeria': 'ألميريا', 'Almería': 'ألميريا', 'Castellon': 'كاستيون', 'Castellón': 'كاستيون', 'Granada': 'غرناطة', 'Levante': 'ليفانتي', 'Elche': 'إلتشي', 'Atlético de Madrid': 'أتلتيكو مدريد', 'Atletico de Madrid': 'أتلتيكو مدريد', 'Real Oviedo': 'ريال أوفييدو', 'Coventry City': 'كوفنتري سيتي', 'Birmingham City': 'بيرمينغهام سيتي', 'Blackburn Rovers': 'بلاكبيرن روفرز', 'Charlton Athletic': 'تشارلتون أثلتيك', 'Swansea City': 'سوانزي سيتي', 'Bornemouth': 'بورنموث', 'Luton Town': 'لوتون تاون', 'Stoke City': 'ستوك سيتي', 'Preston North End': 'بريستون', 'Middlesbrough': 'ميدلزبره', 'Norwich City': 'نوريتش سيتي', 'Watford': 'واتفورد', 'QPR': 'كوينز بارك رينجرز', 'Millwall': 'ميلوول', 'Plymouth': 'بليموث', 'Derby County': 'ديربي كاونتي', 'Portsmouth': 'بورتسموث', 'Wigan': 'ويغان', 'Barnsley': 'بارنسلي', 'Bolton': 'بولتون', 'Peterborough': 'بيتربورو', 'Reading': 'ريدينغ', 'Wycombe': 'ويكمب', 'Paris FC': 'باريس إف سي', 'St Etienne': 'سانت إتيان', 'OM': 'مارسيليا', 'OL': 'ليون', 'Lyon OU': 'ليون أو يو', 'Nancy': 'نانسي', 'Sochaux': 'سوشو', 'Valenciennes': 'فالنسيان', 'Lannion': 'لانيون', 'Dinan': 'دينان', 'Reipertswiller': 'رايبرتسفيلر', 'Oberlauterbach': 'أوبرلاوترباخ', 'Castanet': 'كاستانيه', 'Stade Bordelais': 'ستاد بوردو', 'La St Pierre de Milizac': 'سان بيير دي ميليزاك', 'St Pierre De Milizac': 'سان بيير دي ميليزاك', 'Stade Rennais': 'رين', 'Riviera FC': 'ريفييرا', 'Sable-sur-Sarthe': 'سابل سور سارت', 'Vaucresson': 'فوكريسون', 'Elan-lacq-Orthez': 'إيلان لورثيز', 'Lyon OU vs Auxerre': 'ليون أو يو', 'Barcelonne': 'برشلونة', 'Lens Us Reipertswiller': 'لانس', 'Ligue 2': 'الدرجة الثانية الفرنسية', 'Ligue 1': 'الدوري الفرنسي', 'Frosinone': 'فروزينوني', 'Corendon Alanyaspor': 'ألانيا سبور', 'Alanyaspor': 'ألانيا سبور', 'Kocaelispor': 'كوجالي سبور', 'Çaykur Rizespor': 'ريزه سبور', 'Rizespor': 'ريزه سبور', 'Horoya': 'هورويا', 'Al Ahli Tripoli': 'الأهلي طرابلس', 'Durban City FC': 'ديربان سيتي', 'Durban City': 'ديربان سيتي', 'Red Arrows FC': 'ريد أروز', 'Singida Black Stars': 'سينغيدا بلاك ستارز', 'Simba SC': 'سيمبا', 'Young Africans': 'يانغ أفريكانز', 'Club Africain': 'النادي الأفريقي', 'Africain': 'الإفريقي', 'CS Sfaxien': 'النادي الصفاقسي', 'Sfaxien': 'الصفاقسي', 'RS Berkane': 'نهضة بركان', 'AS FAR': 'الجيش الملكي', 'AS Maniema Union': 'مانييما يونيون', 'AS Real de Bamako': 'ريال باماكو', 'ASKO de Kara': 'أسكو كارا', 'Azam FC': 'أزام', 'CD Primeiro de Agosto': 'بريميرو دي أغوستو', 'Al Ahly FC': 'الأهلي', 'Al Ahly': 'الأهلي', 'Al-Arabi': 'العربي', 'Al Arabi': 'العربي', 'Al-Markhiya': 'المرخية', 'Al-Rayyan': 'الريان', 'Al-shamal': 'الشمال', 'Al Shamal': 'الشمال', 'Al-Gharafa': 'الغرافة', 'Qadsia': 'القادسية', 'Kazma': 'كاظمة', 'Salmiya': 'السالمية', 'Rejiche': 'الرجيش', 'EST': 'الترجي', 'Esperance': 'الترجي', 'Mas de Fès': 'المغرب الفاسي', 'RSB Berkane': 'نهضة بركان', 'Borac Banja Luka': 'بوراتس بانيا لوكا', 'Riga': 'ريغا', "Inter Club d'Escaldes": 'إنتر إسكالديس', 'AGF': 'آرهوس', 'Heart of Midlothian': 'هارت أوف ميدلوثيان', 'Hajduk Split': 'هايدوك سبليت', 'Midtjylland': 'ميتييلاند', 'Austria Wien': 'أوستريا فيينا', 'Pafos': 'بافوس', 'FC Porto': 'بورتو', 'Cleveland Browns': 'كليفلاند براونز', 'New York Giants': 'نيويورك جاينتس', 'Denver Broncos': 'دنفر برونكو', 'Las Vegas Raiders': 'لاس فيغاس ريدرز', 'Minnesota Vikings': 'مينيسوتا فايكنغز', 'Detroit Lions': 'ديترويت ليونز', 'Emirates Detroit Lions': 'ديترويت ليونز', 'Seattle Seahawks': 'سياتل سي هوكس', 'Philadelphia Eagles': 'فيلادلفيا إيغلز', 'Chicago Bears': 'شيكاغو بيرز', 'Buffalo Bills': 'بوفالو بيلز', 'Cleveland': 'كليفلاند', 'Atlanta Dream Hawks': 'أتلانتا دريم هوكس', 'Denver Nuggets': 'دنفر ناغتس', 'Portland Blazers': 'بورتلاند ترايل بلايزرز', 'Charlotte Hornets': 'شارلوت هورنتس', 'Charlotte': 'شارلوت', 'Miami Heat': 'ميامي هيت', 'Miami': 'ميامي', 'Houston Rockets': 'هيوستن روكتس', 'Houston': 'هيوستن', 'Toronto Raptors': 'تورونتو رابتورز', 'Toronto': 'تورونتو', 'Sacramento Kings': 'ساكرامنتو كينغز', 'Sacramento': 'ساكرامنتو', 'Lack Bulls': 'لاك بولز', 'Alexander Zverev': 'ألكسندر زفيريف', 'Flavio Cobolli': 'فلافيو كوبولي', 'Jannik Sinner': 'يانيك سينر', 'Karolina Muchova': 'كارولينا موتشوفا', 'Linda Noskova': 'ليندا نوشكوفا', 'Maja Chwalinska': 'مايا تشفالينسكا', 'Mirra Andreeva': 'ميرا أندرييفا', 'Harri Heliovaara': 'هاري هيليوفارا', 'Henry Patten': 'هنري باتن', 'Marcelo Arevalo': 'مارسيلو أريفالو', 'Mate Pavic': 'ماتي بافيتش', 'Gabriela Dabrowski': 'غابرييلا دابروفسكي', 'Luisa Stefani': 'لويزا ستيفاني', 'Hanyu Guo': 'هانيو غوو', 'Kristina Mladenovic': 'كريستينا ملادينوفيتش', 'Andrea Ustero Prieto': 'أندريا أوستيرو برييتو', 'Ariana Sanchez Fallada': 'أريانا سانشيز فايادا', 'Agustin Tapia': 'أوغستين تابيا', 'Arturo Coello': 'أرتورو كوييو', 'Franco Stupaczuk': 'فرانكو ستوباتشوك', 'Franco Stupac': 'فرانكو ستوباتشوك', 'Stan Wawrinka': 'ستان فافرينكا', 'Vitinha': 'فيتينيا', 'Neves': 'نيفيز', 'Bastareaud': 'بستارود', 'Ngapeth': 'نغابيث', 'Mesut Ozil': 'مسعود أوزيل', 'Thiago Silva': 'تياغو سيلفا', 'Montenegro': 'الجبل الأسود'}

AR_PHRASES = {'English Premier League': 'الدوري الإنجليزي الممتاز', 'Premier League': 'الدوري الإنجليزي الممتاز', 'Spanish LaLiga': 'الدوري الإسباني', 'LaLiga': 'الدوري الإسباني', 'La Liga': 'الدوري الإسباني', 'UEFA Women’s Champions League': 'دوري أبطال أوروبا للسيدات', "UEFA Women's Champions League": 'دوري أبطال أوروبا للسيدات', 'Women’s Champions League': 'دوري أبطال أوروبا للسيدات', "Women's Champions League": 'دوري أبطال أوروبا للسيدات', 'UEFA Champions League': 'دوري أبطال أوروبا', 'Champions League': 'دوري أبطال أوروبا', 'UEFA Europa League': 'الدوري الأوروبي', 'Europa League': 'الدوري الأوروبي', 'UEFA Conference League': 'دوري المؤتمر الأوروبي', 'Conference League': 'دوري المؤتمر الأوروبي', 'CAF Champions League': 'دوري أبطال أفريقيا', 'CAF Confederations Cup': 'كأس الكونفدرالية الأفريقية', 'AFC Champions League Elite': 'دوري أبطال آسيا للنخبة', 'AFC Champions League': 'دوري أبطال آسيا', 'FIFA Intercontinental Cup': 'كأس القارات للأندية', 'FIFA Club World Cup': 'كأس العالم للأندية', 'World Cup': 'كأس العالم', 'Carabao Cup': 'كأس الرابطة الإنجليزية', 'Coupe de la Ligue Anglaise': 'كأس الرابطة الإنجليزية', 'English Football League SkyBet': 'دوري البطولة الإنجليزية', 'English Football League': 'دوري البطولة الإنجليزية', 'Coupe de France Hommes': 'كأس فرنسا', 'Coupe de France': 'كأس فرنسا', 'French Cup': 'كأس فرنسا', 'French Ligue 1': 'الدوري الفرنسي', 'Ligue 1': 'الدوري الفرنسي', 'Ligue 2': 'الدرجة الثانية الفرنسية', 'Turkish Super League': 'الدوري التركي', 'Super Lig': 'الدوري التركي', 'NBA Season': 'دوري كرة السلة الأمريكي', 'NBA Action': 'أحداث دوري كرة السلة الأمريكي', 'NBA Extra': 'إكسترا دوري كرة السلة الأمريكي', 'NBA': 'دوري كرة السلة الأمريكي', 'NFL Extra': 'إكسترا دوري كرة القدم الأمريكية', 'National Football League': 'دوري كرة القدم الأمريكية', 'NFL': 'دوري كرة القدم الأمريكية', 'FIP World Cup Qatar': 'كأس العالم للباديل قطر', 'Premier Padel Highlights': 'ملخصات باديل النخبة', 'Formula 1': 'فورمولا 1', 'Moto 3': 'موتو 3', 'ATP Season Review': 'مراجعة موسم التنس', 'MLB Plays of the Year': 'أفضل لقطات دوري البيسبول الأمريكية', 'UCL Magazine': 'مجلة دوري أبطال أوروبا', 'UEFA UCL Magazine': 'مجلة دوري أبطال أوروبا', 'UEL/UECL Magazine': 'مجلة الدوري الأوروبي ودوري المؤتمر', 'EPL Netbusters': 'أفضل أهداف الدوري الإنجليزي الممتاز', "EPL Match Officials Mic'd Up": 'حكام الدوري الإنجليزي على الميكروفون', 'EPL Catchup': 'ملخصات الدوري الإنجليزي', 'EPL Stories': 'قصص الدوري الإنجليزي', 'EPL The Big Interview': 'المقابلة الكبرى للدوري الإنجليزي', 'La Liga Highlights': 'ملخصات الدوري الإسباني', 'Ligue 1 Highlights': 'ملخصات الدوري الفرنسي', 'Ligue 1 Weekly Review': 'المراجعة الأسبوعية للدوري الفرنسي', 'French Ligue 1 Highlights': 'ملخصات الدوري الفرنسي', 'Trendyol Super Lig Highlight': 'ملخصات الدوري التركي', 'EFL Highlights': 'ملخصات دوري البطولة الإنجليزية', 'English Premier League 2026/2027': 'الدوري الإنجليزي الممتاز', 'Spanish LaLiga 2026/2027': 'الدوري الإسباني', 'Knockout Phase Draw': 'قرعة دور خروج المغلوب', 'Round of 16': 'دور الـ16', 'Quarter-finals': 'ربع النهائي', 'Quarter-final': 'ربع النهائي', 'Semi-finals': 'نصف النهائي', 'Semi-final': 'نصف النهائي', 'Final': 'النهائي', 'Finals': 'النهائيات', "Women's Singles Final": 'نهائي الفردي للسيدات', 'Women’s Singles Final': 'نهائي الفردي للسيدات', "Men's Singles Final": 'نهائي الفردي للرجال', 'Men’s Singles Final': 'نهائي الفردي للرجال', 'Main Race': 'السباق الرئيسي', 'Qualifying': 'التصفيات', 'Highlights': 'ملخصات', 'Highlight': 'ملخص', 'Weekly Review': 'المراجعة الأسبوعية', 'Season Review': 'مراجعة الموسم', 'Review': 'مراجعة', 'Magazine': 'مجلة', 'Interview': 'مقابلة', 'Draw': 'قرعة', 'Countdown': 'العد التنازلي', 'Pre-match': 'قبل المباراة', 'Post-match': 'بعد المباراة', 'Avant Match': 'قبل المباراة', 'Apres Match': 'بعد المباراة', 'Multiplex': 'مباريات متزامنة', 'Catchup': 'ملخصات', 'Stories': 'قصص', 'Show': 'برنامج', 'One Friday Fights': 'قتال الجمعة', 'Fight Night': 'ليلة القتال', 'Fight Night -': 'ليلة القتال', 'Bela: King of Padel': 'بيلا: ملك البادل', 'Gold Standard': 'المعيار الذهبي', 'The Extremes of the 6-Meter LINE': 'أقصى درجات خط الستة أمتار', 'This is Paris': 'هذه باريس', 'Made in England': 'صنع في إنجلترا', 'Inside Fra': 'داخل فرنسا', 'Salon VIP': 'صالون كبار الشخصيات', 'Bastareaud - A Point': 'بستارود - نقطة', 'Mesut Ozil': 'مسعود أوزيل', 'Thiago Silva Interview': 'مقابلة تياغو سيلفا', 'Spirit Of Sport': 'روح الرياضة', 'GCL': 'GCL', 'Longines Global Champions Tour': 'جولة لونجين العالمية للأبطال', 'Shanghai Jumping': 'قفز شنغهاي', 'Madrid Jumping': 'قفز مدريد', 'Jumping competition': 'منافسة قفز', 'Jumping': 'قفز', 'Faults & Time': 'أخطاء ووقت', 'Against The Clock': 'ضد الساعة', 'Against the clock': 'ضد الساعة', 'Two Phases': 'مرحلتان', 'Grand Prix': 'الجائزة الكبرى', 'GRAND PRIX': 'الجائزة الكبرى', 'Prix': 'جائزة', 'Week 4': 'الجولة 4', 'Season': 'الموسم', 'Championship': 'البطولة', 'Super League': 'الدوري الممتاز', 'Saudi Pro League': 'الدوري السعودي', 'Headphones': 'سماعات', 'Basketball': 'كرة السلة', 'Football': 'كرة القدم', 'Tennis': 'تنس', 'Padel': 'باديل', 'FA Cup': 'كأس الاتحاد الإنجليزي', 'Copa del Rey': 'كأس ملك إسبانيا', 'Coppa Italia': 'كأس إيطاليا', 'DFB Pokal': 'كأس ألمانيا', 'Coupe de France Hommes - Football': 'كأس فرنسا - كرة القدم', 'Carabao Cup 2026 / 2027': 'كأس الرابطة الإنجليزية', 'LaLiga Hypermotion': 'دوري الدرجة الثانية الإسباني', 'English Premier League 2026/27': 'الدوري الإنجليزي الممتاز', 'Spanish LaLiga 2026/27': 'الدوري الإسباني', 'UEFA Conference League 2026/2027': 'دوري المؤتمر الأوروبي', 'UEFA Conference League 2026/27': 'دوري المؤتمر الأوروبي', 'UEFA Europa League 2026/2027': 'الدوري الأوروبي', 'UEFA Europa League 2026/27': 'الدوري الأوروبي', 'UEFA Women’s Champions League 2026/2027': 'دوري أبطال أوروبا للسيدات', "UEFA Women's Champions League 2026/2027": 'دوري أبطال أوروبا للسيدات', 'CAF Champions League 2026/27': 'دوري أبطال أفريقيا', 'CAF Confederations Cup 2026/27': 'كأس الكونفدرالية الأفريقية', 'AFC Champions League Elite 2026/2027': 'دوري أبطال آسيا للنخبة', 'FIFA Intercontinental Cup 2026': 'كأس القارات للأندية', 'Intercontinental Cup': 'كأس القارات للأندية', 'French Ligue 1 2026/2027': 'الدوري الفرنسي', 'French Ligue 1 2026/27': 'الدوري الفرنسي', 'Carabao Cup 2026/2027': 'كأس الرابطة الإنجليزية', 'Turkish Super League 2027': 'الدوري التركي', 'Turkish Super League 2026-2027': 'الدوري التركي', 'Championnat de Turquie': 'الدوري التركي', 'Trendyol Super Lig': 'الدوري التركي', 'League Two 2026/2027': 'الدرجة الثانية الإنجليزية', 'League Two': 'الدرجة الثانية الإنجليزية', 'Championship 2026/2027': 'دوري البطولة الإنجليزية', 'Championship 2026': 'دوري البطولة الإنجليزية', 'EFL': 'الدوري الإنجليزي', 'FOOTBALL 2026-2027': 'كرة القدم 2026-2027', 'FOOTBALL 2026': 'كرة القدم 2026', 'Football 2026-2027': 'كرة القدم 2026-2027', 'Football 2026': 'كرة القدم 2026', 'Football Américain 2026-2027': 'كرة القدم الأمريكية 2026-2027', 'Football Américain 2026': 'كرة القدم الأمريكية 2026', 'BASKETBALL 2026-2027': 'كرة السلة 2026-2027', 'BASKETBALL 2026': 'كرة السلة 2026', 'NFL -National Football League': 'دوري كرة القدم الأمريكية', 'NBA - BASKETBALL 2026-2027': 'دوري كرة السلة الأمريكي 2026-2027', 'Qatar Super Cup 2026-2027 Press Conferences': 'المؤتمرات الصحفية لكأس السوبر القطري 2026-2027', 'UAE - Qatar Super Cup 2026-2027': 'كأس السوبر الإماراتي القطري 2026-2027', 'Qatar Super Cup 2026-2027': 'كأس السوبر القطري 2026-2027', 'Qatar Super Cup': 'كأس السوبر القطري', '25th Arabian Gulf Cup': 'كأس الخليج العربي الـ25', 'Arabian Gulf Cup': 'كأس الخليج العربي', 'Crown Prince Cup Kuwait': 'كأس ولي العهد الكويتي', 'QNB Stars League': 'دوري نجوم قطر', 'DERBY TUNIS': 'ديربي تونس', 'DERBY KUWAIT': 'ديربي الكويت', 'Handbull World Cup': 'كأس العالم لكرة اليد', 'Handball World Cup': 'كأس العالم لكرة اليد', 'Kuwait International Camel Racing Championship': 'بطولة الكويت الدولية لسباق الهجن', 'Qatar Camel Festival': 'مهرجان قطر للهجن', 'FIP World Cup Qatar 2026': 'كأس العالم للباديل قطر 2026', 'Premier Padel Highlights 2026': 'ملخصات باديل النخبة 2026', 'Premier Padel': 'باديل النخبة', 'Germany P2 2026': 'ألمانيا 2026', 'ATP Season Review 2026': 'مراجعة موسم التنس 2026', 'MLB Plays of the Year 2026': 'أفضل لقطات دوري البيسبول الأمريكية 2026', 'T100 2026 Highlights': 'ملخصات بطولة تي 100 2026', 'T100': 'تي 100', 'Fast Zone 2026': 'فاست زون 2026', 'Fast Zone': 'فاست زون', 'FIBA World Basketball 2026': 'كأس العالم لكرة السلة فيبا 2026', 'FIBA World Basketball': 'كأس العالم لكرة السلة فيبا', 'FIBA': 'فيبا', 'UCI BMX Racing World Cup 2026': 'كأس العالم لسباق بي إم إكس 2026', 'UIM F1H2O World Championship 2026': 'بطولة العالم للزوارق السريعة 2026', 'UAE Muay Thai Cup 2026-2027': 'كأس الإمارات للمواي تاي 2026-2027', 'Beach Volleyball Championship': 'بطولة الكرة الطائرة الشاطئية', 'World Judo Tours': 'جولات العالم للجودو', 'Al Shaqab Cup 2026': 'كأس الشقاب 2026', 'Al Shaqab International League 2026': 'الدوري الدولي للشقاب 2026', 'Grand Prix Final of the Qatar Equestrian Federation Cup 2026': 'النهائي الكبير لكأس الاتحاد القطري للفروسية 2026', 'Liwa International Festival 2026': 'مهرجان ليوا الدولي 2026', 'Ferrari Challenge': 'تحدي فيراري', 'Porsche Cup Germany 2026': 'كأس بورش ألمانيا 2026', 'ADAC-GT4 2026': 'أداتش جي تي 4 2026', 'DTM': 'دي تي إم', 'FIA World Endurance Championship': 'بطولة العالم لتحمل السيارات', 'FIA European Truck Championship': 'بطولة أوروبا للشاحنات', 'FIA Formula 2 Championship': 'بطولة الفورمولا 2', 'Formula 4 Italy': 'فورمولا 4 إيطاليا', 'Formula 2': 'فورمولا 2', 'Formula 4': 'فورمولا 4', 'MotoGP': 'موتو جي بي', 'Moto 2': 'موتو 2', 'F1 Japan Grand Prix': 'جائزة اليابان الكبرى', 'Japan Grand Prix': 'جائزة اليابان الكبرى', 'Japan GP': 'جائزة اليابان الكبرى', 'Abu Dhabi Grand Prix': 'جائزة أبوظبي الكبرى', 'Qatar GP': 'جائزة قطر الكبرى', 'The Amercias GP 2026': 'جائزة الأمريكتين الكبرى 2026', 'The Amercias GP': 'جائزة الأمريكتين الكبرى', 'The Americas GP': 'جائزة الأمريكتين الكبرى', 'The Amercias Round 2026': 'جولة الأمريكتين 2026', 'Sao Paolo Round': 'جولة ساو باولو', 'Slovakiaring Round': 'جولة سلوفاكيا رينغ', 'Norisring Round': 'جولة نوريسرينغ', 'Oschersleben Round': 'جولة أوشرسليبن', 'Red Bull Ring Round': 'جولة ريد بول رينغ', 'Vallelunga Round': 'جولة فاليلونغا', 'Mugello Round': 'جولة موغيلو', 'Montreal Round': 'جولة مونتريال', 'Zandvoort Round': 'جولة زاندفورت', 'Brazil Round 2026': 'جولة البرازيل 2026', 'Riesenbeck Jumping': 'قفز ريزنبيك', 'Cannes Jumping': 'قفز كان', 'St Tropez Jumping': 'قفز سان تروبيه', 'Paris Jumping': 'قفز باريس', 'London Jumping': 'قفز لندن', 'Monaco Jumping': 'قفز موناكو', 'Global Champion League of Riesenbeck': 'دوري أبطال العالم ريزنبيك', 'LGCT Grand Prix': 'الجائزة الكبرى لجولة الأبطال العالمية', 'Competition Team': 'مسابقة الفرق', 'Against The Clock With Jump Off': 'ضد الساعة مع جولة فاصلة', 'Against the clock with Jump off': 'ضد الساعة مع جولة فاصلة', 'Against the clock with a Jump-Off': 'ضد الساعة مع جولة فاصلة', 'Against the clock with Jump off 1.50': 'ضد الساعة مع جولة فاصلة 1.50', 'Against the clock with Jump-Off': 'ضد الساعة مع جولة فاصلة', 'Jumping competition against the clock': 'منافسة قفز ضد الساعة', 'Jumping competition (Two Phases)': 'منافسة قفز (مرحلتان)', 'jump off': 'جولة فاصلة', 'Jump off': 'جولة فاصلة', 'Jump-Off': 'جولة فاصلة', 'Jump Off': 'جولة فاصلة', 'Accumulator': 'تراكمي', 'Two-sphase round': 'دور مرحلتين', 'Two-sphase': 'مرحلتان', 'Faults & Time 1.50 Meters': 'أخطاء ووقت 1.50 متر', '1.50 Meters': '1.50 متر', '1.40 meters': '1.40 متر', 'CSI5*': 'بطولة الخمس نجوم', 'csi5*': 'بطولة الخمس نجوم', 'Global Champion League': 'دوري أبطال العالم', 'H.H.the Father Amirs prix 2026': 'جائزة سمو الأمير الأب 2026', 'H.H.THE Father Amirs prix 2026': 'جائزة سمو الأمير الأب 2026', 'Master Race': 'السباق الرئيسي', 'Main Race Qualifying': 'تصفيات السباق الرئيسي', 'Sprint Race': 'سباق السرعة', 'Feature Race': 'السباق الرئيسي', 'Practice 1': 'التجارب 1', 'Practice 2': 'التجارب 2', 'Practice 3': 'التجارب 3', 'Opening Ceremony': 'حفل الافتتاح', 'Race 1': 'السباق 1', 'Race 2': 'السباق 2', 'Race 3': 'السباق 3', 'Race 4': 'السباق 4', 'Full Time 2026-2027': 'وقت كامل 2026-2027', 'Full Time': 'وقت كامل', 'Serial Program': 'برنامج', 'Program:': 'برنامج:', 'Program': 'برنامج', 'beIN SPORTS XTRA For Live And Exclusive Coverage of Premium Sporting Events': 'بي إن إكسترا للتغطية المباشرة والحصرية لأبرز الأحداث الرياضية', 'beIN SPORTS XTRA': 'بي إن إكسترا', 'StarzPLAY Sports 1': 'ستارزبلاي سبورتس 1', 'StarzPLAY Sports 2': 'ستارزبلاي سبورتس 2', 'F PSG Mamelodi Sundowns': 'باريس سان جيرمان ماميلودي صنداونز', 'EPL Generation xG': 'أجيال الدوري الإنجليزي', 'EPL Fantasy League Show': 'برنامج دوري الخيال الإنجليزي', 'EPL Welcome to the Weekend': 'مرحبًا بعطلة نهاية الأسبوع', 'EPL Preview': 'استعراض الدوري الإنجليزي', 'EN EPL': 'الدوري الإنجليزي', 'EPL': 'الدوري الإنجليزي', 'UCL Magazine2026/2027': 'مجلة دوري أبطال أوروبا 2026/2027', 'UECL Magazine 2026/2027': 'مجلة دوري المؤتمر الأوروبي 2026/2027', 'UECL Magazine': 'مجلة دوري المؤتمر الأوروبي', 'UEL/UECL Magazine 2026/2027': 'مجلة الدوري الأوروبي ودوري المؤتمر 2026/2027', 'UECL League phase Review': 'مراجعة دور المجموعات لدوري المؤتمر', 'UEL MD 6': 'الجولة 6 من الدوري الأوروبي', 'UECL MD5 Review': 'مراجعة الجولة 5 من دوري المؤتمر', 'UECL MD6 Preview': 'استعراض الجولة 6 من دوري المؤتمر', 'Ligue 1 Show': 'برنامج الدوري الفرنسي', 'Mid-Season Review': 'مراجعة منتصف الموسم', 'Serie A Preview Show Magazine': 'مجلة برنامج استعراض الدوري الإيطالي', 'Serie A Highlights': 'ملخصات الدوري الإيطالي', 'Serie A': 'الدوري الإيطالي', 'La Liga Highlights 2026/2027': 'ملخصات الدوري الإسباني 2026/2027', 'Freetour La Liga': 'جولة الدوري الإسباني', 'Carabao Cup Highlights': 'ملخصات كأس الرابطة الإنجليزية', "UEFA Women's Champions League Knockout Phase Draw": 'قرعة دور خروج المغلوب لدوري أبطال أوروبا للسيدات', 'Trendyol Super Lig Highlight 2027': 'ملخصات الدوري التركي 2027', 'NBA Action 2026/2027': 'أحداث دوري كرة السلة الأمريكي 2026/2027', 'NBA Action 26/27': 'أحداث دوري كرة السلة الأمريكي 2026/27', 'NBA Extra - Magazine 2026-2027': 'إكسترا دوري كرة السلة الأمريكي - مجلة 2026-2027', 'Salon VIP - Magazine 2026-2027': 'صالون كبار الشخصيات - مجلة 2026-2027', 'Inside Fra - This is Paris': 'داخل فرنسا - هذه باريس', 'Ep 15 Inside Fra': 'الحلقة 15 داخل فرنسا', 'A Point': 'نقطة', 'Spirit Of Sport Season 12 Ep.2': 'روح الرياضة الموسم 12 الحلقة 2', 'ONE Fight Night': 'ليلة القتال', 'Golfs Municipaux': 'جولف البلديات', 'Bein Story': 'حكاية بي إن', 'Golmanía': 'جولمانيا', 'GOLMANIA': 'جولمانيا', 'Golmania': 'جولمانيا', 'Goalassimo': 'غولاسيمو', 'Eleven in Arabic': 'إليفن بالعربية', 'Hasad': 'حصاد', 'Alhaseela': 'الحصيلة', 'JARAYED': 'جرايد', 'THE REFEREE': 'الحكم', 'SPORT CONFIDENTIAL': 'أسرار الرياضة', 'Sport Confidential': 'أسرار الرياضة', 'Inside line': 'داخل الخط', 'ALQALAYEL': 'القلائل', 'MARBAT ALFARAS': 'مربط الفرس', 'ALMAJLES': 'المجلس', 'TINTEIN W NOSS': 'تنترين ونص', 'ALENNA MARMI': 'العنة مرمي', 'JAZILAT ALATA': 'جزيلة العطاء', 'TAWASOL': 'تواصل', 'Golas': 'جولاز', 'NEWS': 'أخبار', 'Studio': 'الاستوديو', 'Arab football': 'كرة القدم العربية', 'FOOTBALL REVIEW': 'مراجعة كرة القدم', 'Follow The Flow': 'تابع التدفق', 'The Greatest of All Time': 'الأفضل على الإطلاق', 'Invincible': 'الذي لا يُقهر', 'Max Power': 'ماكس باور', 'Motor Sport Mundial': 'موتور سبورت مونديال', 'Every Goal': 'كل هدف', 'Top 10 Saves': 'أفضل 10 تصديات', 'Special Program:': 'برنامج خاص:', 'Vitinha And Neves Ranking Each Other Actions': 'فيتينيا ونيفيز يصنّفان تصرفات بعضهما', 'Stan Wawrinka farewell': 'وداع ستان فافرينكا', 'Ladies’ Singles Final': 'نهائي الفردي للسيدات', "Ladies' Singles Final": 'نهائي الفردي للسيدات', 'Gentlemen’s Singles Final': 'نهائي الفردي للرجال', "Gentlemen's Singles Final": 'نهائي الفردي للرجال', 'Gentlemen’': 'نهائي الفردي للرجال', 'Ladies’': 'نهائي الفردي للسيدات', 'Centre Court': 'الملعب الرئيسي', 'Philippe-Chatrier Court': 'ملعب فيليب شاترييه', 'Roland': 'رولان غاروس', 'Wimbledon 202': 'ويمبلدون 202', 'Wimbledon': 'ويمبلدون', 'Week 1': 'الجولة 1', 'Week 2': 'الجولة 2', 'Week 3': 'الجولة 3', 'Week 14': 'الجولة 14', 'Week 15': 'الجولة 15', 'Week 16': 'الجولة 16', 'Week 17': 'الجولة 17', 'Sporting Segment 2026': 'قطاع الرياضة 2026', 'Sport Confidential (Ar) 2026': 'أسرار الرياضة 2026', 'FIBA World Basketball (Ar) 2026': 'كأس العالم لكرة السلة فيبا 2026', 'Goalassimo (Ar) 2026': 'غولاسيمو 2026', 'Eleven in Arabic (Ar) 2026': 'إليفن بالعربية 2026', 'Max Power (Ar) 2026': 'ماكس باور 2026', 'Follow The Flow (Ar) 2026': 'تابع التدفق 2026', 'The Greatest of All Time 2026 : Season 2 (Ar)': 'الأفضل على الإطلاق 2026: الموسم 2', 'Invincible 2026 : Season 2 (Ar)': 'الذي لا يُقهر 2026: الموسم 2', 'Documentaire': 'وثائقي', 'Foot Fauteuil': 'كرة القدم على الكراسي المتحركة', 'Passion Sous Pression': 'شغف تحت الضغط', 'Gardien Ou Rien Du Tout': 'حارس أم لا شيء', 'Doc Rse Environnement Sport50 Sport Face Au Climat': 'الرياضة في مواجهة المناخ', 'Magazine Football': 'مجلة كرة القدم', 'December': 'ديسمبر', 'January': 'يناير', 'February': 'فبراير', 'March': 'مارس', 'April': 'أبريل', 'May': 'مايو', 'June': 'يونيو', 'July': 'يوليو', 'August': 'أغسطس', 'September': 'سبتمبر', 'October': 'أكتوبر', 'November': 'نوفمبر', 'Sports': 'رياضة'}

AR_CODES = {'ITA': 'إيطاليا', 'GER': 'ألمانيا', 'POL': 'بولندا', 'CZE': 'التشيك', 'FIN': 'فنلندا', 'GBR': 'بريطانيا', 'ESA': 'السلفادور', 'CRO': 'كرواتيا', 'ARG': 'الأرجنتين', 'ESP': 'إسبانيا', 'CAN': 'كندا', 'BRA': 'البرازيل', 'CHN': 'الصين', 'FRA': 'فرنسا', 'USA': 'أمريكا', 'AUS': 'أستراليا', 'JPN': 'اليابان', 'SRB': 'صربيا', 'RUS': 'روسيا', 'DEN': 'الدنمارك', 'SWE': 'السويد', 'NOR': 'النرويج', 'NED': 'هولندا', 'BEL': 'بلجيكا', 'SUI': 'سويسرا', 'AUT': 'النمسا', 'GRE': 'اليونان', 'TUR': 'تركيا', 'EGY': 'مصر', 'MAR': 'المغرب', 'TUN': 'تونس', 'ALG': 'الجزائر', 'KSA': 'السعودية', 'QAT': 'قطر', 'UAE': 'الإمارات', 'IRI': 'إيران'}

AR_TRANS = [('tch', 'تش'), ('sch', 'ش'), ('ch', 'تش'), ('sh', 'ش'), ('kh', 'خ'), ('gh', 'غ'), ('th', 'ث'), ('dh', 'ذ'), ('ph', 'ف'), ('ck', 'ك'), ('qu', 'كو'), ('ou', 'و'), ('oo', 'و'), ('ee', 'ي'), ('ea', 'ي'), ('ai', 'اي'), ('ay', 'اي'), ('ei', 'اي'), ('ey', 'اي'), ('au', 'او'), ('aw', 'او'), ('aa', 'ا'), ('ii', 'ي'), ('uu', 'و'), ('ya', 'يا'), ('yu', 'يو'), ('a', 'ا'), ('b', 'ب'), ('c', 'ك'), ('d', 'د'), ('e', 'ي'), ('f', 'ف'), ('g', 'غ'), ('h', 'ه'), ('i', 'ي'), ('j', 'ج'), ('k', 'ك'), ('l', 'ل'), ('m', 'م'), ('n', 'ن'), ('o', 'و'), ('p', 'ب'), ('q', 'ق'), ('r', 'ر'), ('s', 'س'), ('t', 'ت'), ('u', 'و'), ('v', 'ف'), ('w', 'و'), ('x', 'كس'), ('y', 'ي'), ('z', 'ز')]

AR_REGEX = [('(?i)\\s+(?:vs\\.?|@)\\s+', ' ضد '), ('(?i)\\s+x\\s+', ' ضد '), ('(?i)\\bWeek\\s*\\.?\\s*(\\d+)', 'الجولة \\1'), ('(?i)\\bMatchday\\s*\\.?\\s*(\\d+)', 'الجولة \\1'), ('(?i)\\bMD\\.?\\s*(\\d+)', 'الجولة \\1'), ('(?i)\\bJ\\.?\\s*(\\d+)\\b', 'الجولة \\1'), ('(?i)\\bRound\\s*(\\d+)', 'الدور \\1'), ('(?i)\\b(?:EP?|Ep)\\.?\\s*(\\d+)\\b', 'الحلقة \\1'), ('(?i)\\bE(\\d+)\\b', 'الحلقة \\1'), ('(?i)\\bDay\\s*(\\d+)', 'اليوم \\1'), ('(?i)\\bClass\\s*(\\d+)', 'الفئة \\1'), ('(?i)\\bFinals\\s*(\\d+)', 'النهائي \\1'), ('(?i)\\bFinal Week\\s*(\\d+)', 'الأسبوع النهائي \\1'), ('(?i)\\bSeason\\s*(\\d+)', 'الموسم \\1'), ('(?i)\\bSeason\\s*(\\d{4})', 'الموسم \\1'), ('(?i)\\bThe\\s+', ' '), ('(?i)\\bRound\\b', 'الدور'), ('(?i)\\bHighlights\\b', 'ملخصات'), ('(?i)\\bHighlight\\b', 'ملخص'), ('(?i)\\bReview\\b', 'مراجعة'), ('(?i)\\bPreview\\b', 'استعراض'), ('(?i)\\bShow\\b', 'برنامج'), ('(?i)\\bMagazine\\b', 'مجلة'), ('(?i)\\bInterview\\b', 'مقابلة'), ('(?i)\\bFinal\\b', 'النهائي'), ('(?i)\\bFinals\\b', 'النهائيات'), ('(?i)\\bDraw\\b', 'قرعة'), ('(?i)\\bLive\\b', 'مباشر'), ('(?i)\\bExclusive\\b', 'حصري'), ('(?i)\\bCoverage\\b', 'تغطية'), ('(?i)\\bPremium\\b', 'أبرز'), ('(?i)\\bSporting Events\\b', 'الأحداث الرياضية'), ('(?i)\\s+-\\s+', ' - '), ('\\s*/\\s*', ' / '), ('\\s*\\|\\s*', ' - '), ('\\s+', ' ')]

_AR_TEAM_KEYS = sorted(AR_TEAMS.keys(), key=len, reverse=True)
_AR_PHRASE_KEYS = sorted(AR_PHRASES.keys(), key=len, reverse=True)
_AR_TEAM_RX = [(re.compile(r"(?i)(?<![A-Za-z])" + re.escape(k) + r"(?![A-Za-z])"), AR_TEAMS[k]) for k in _AR_TEAM_KEYS]
_AR_PHRASE_RX = [(re.compile(r"(?i)(?<![A-Za-z])" + re.escape(k) + r"(?![A-Za-z])"), AR_PHRASES[k]) for k in _AR_PHRASE_KEYS]
_AR_REGEX_RX = [(re.compile(p), r) for p, r in AR_REGEX]
_AR_TRANS_RX = [(re.compile(re.escape(k)), v) for k, v in AR_TRANS]
_ARABIC = re.compile(r"[\u0600-\u06FF]")
_LATIN = re.compile(r"[A-Za-z]")
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'\-\.]*")


def _translit(word):
    low = word.lower()
    out = []
    i = 0
    while i < len(low):
        done = False
        for rx, val in _AR_TRANS_RX:
            mo = rx.match(low, i)
            if mo:
                out.append(val)
                i = mo.end()
                done = True
                break
        if not done:
            out.append(low[i])
            i += 1
    return "".join(out)


def _fix_mojibake(t):
    if "\u00d8" in t or "\u00d9" in t:
        try:
            t2 = t.encode("latin-1").decode("utf-8")
            if _ARABIC.search(t2):
                return t2
        except Exception:
            pass
    return t


def arabize(title):
    """Arabic title for an English EPG title; already-Arabic text is returned as is."""
    if not title:
        return title or ""
    t = _fix_mojibake(title.strip().replace("\u2019", "'").replace("\u2018", "'").replace("\u2013", "-"))
    if not t or not _LATIN.search(t):
        return _fix_category(t)
    t = re.sub(r"\(([A-Za-z]{3})\)", lambda mm: "(" + AR_CODES.get(mm.group(1).upper(), mm.group(1)) + ")", t)
    for rx, val in _AR_PHRASE_RX:
        t = rx.sub(lambda mm, v=val: v, t)
    for rx, val in _AR_TEAM_RX:
        t = rx.sub(lambda mm, v=val: v, t)
    for rx, rep in _AR_REGEX_RX:
        t = rx.sub(rep, t)
    t = t.replace("(Ar)", " ")
    t = _LATIN_WORD.sub(lambda mm: _translit(mm.group(0).strip("'.-")), t)
    t = t.replace("\u2122", "").replace("()", "")
    t = re.sub(r"\s*-\s*", " - ", t)
    t = re.sub(r"\s+", " ", t).strip(" -|/")
    return _fix_category(re.sub(r"\s+", " ", t).strip())


def _fix_category(t):
    t = t.replace("\u0627\u0644\u0631\u064a\u0627\u0636\u0629 \u0627\u0644\u0639\u0627\u0645", "\u0627\u0644\u0631\u064a\u0627\u0636\u0629 \u0627\u0644\u0639\u0627\u0645\u0629")
    return t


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
    valid_dates = set(dates)
    for lang, cfg in bein_cfg.items():
        old_lang = old.get(lang) or {}
        collected = {}  # real day (GMT+3 start date) -> items from every fetched page
        fetched_days = 0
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
                fetched_days += 1
                for it in items:
                    d = item_day(it)
                    if d in valid_dates:
                        collected.setdefault(d, []).append(it)
                print(lang, date, "bein items", len(items))
        for item in starz.get(lang, []):
            d = item_day(item)
            if d in valid_dates:
                collected.setdefault(d, []).append(item)
        days = {}
        for date in dates:
            items = clean_day_items(collected.get(date, []), date)
            if items:
                days[date] = {"date": date, "items": items}
            elif date in old_lang:
                kept_items = clean_day_items(old_lang[date].get("items", []), date)
                if kept_items:
                    days[date] = {"date": date, "items": kept_items}
                    print(lang, date, "kept previous", len(kept_items), "items")
        if fetched_days == 0 and not any(v.get("items") for v in days.values()):
            continue
        any_ok = True
        logs = {d: v for d, v in days.items() if v.get("items")}
        if lang == "ar":
            for v in logs.values():
                for it in v.get("items", []):
                    try:
                        it["title"] = arabize(it.get("title", ""))
                        if it.get("category"):
                            it["category"] = arabize(it["category"])
                    except Exception:
                        pass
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

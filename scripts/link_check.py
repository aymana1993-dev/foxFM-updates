#!/usr/bin/env python3
"""Fox FM — radio catalog link checker.\n\nTests every station URL in catalog.json the same way the app plays it\n(streaming GET, first bytes read, Range 0-2047) and writes link-report.json.\nFor stations with no working URL it also asks Radio Browser for candidate\nreplacements and tests those candidates so a working alternative can be\npicked without another round trip.\n"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

CATALOG = sys.argv[1] if len(sys.argv) > 1 else "catalog.json"
REPORT = sys.argv[2] if len(sys.argv) > 2 else "link-report.json"
UA = "FoX FM"
RB_HOSTS = [
    "https://de1.api.radio-browser.info",
    "https://de2.api.radio-browser.info",
    "https://nl1.api.radio-browser.info",
    "https://at1.api.radio-browser.info",
]


def curl_probe(url, timeout=14):
    fd, path = tempfile.mkstemp(prefix="probe_", suffix=".bin")
    os.close(fd)
    out = {
        "url": url, "status": 0, "content_type": "", "final_url": "",
        "error": "", "valid": False, "kind": "", "bytes": 0, "note": "",
    }
    try:
        for attempt in range(2):
            cmd = [
                "curl", "-sS", "-L", "--max-time", str(timeout),
                "--connect-timeout", "8", "-A", UA,
                "-H", "Accept: */*", "-H", "Connection: close",
                "-o", path, "-w", "%{http_code}|%{content_type}|%{url_effective}|%{size_download}",
            ]
            if attempt == 0:
                cmd += ["--range", "0-2047"]
            cmd.append(url)
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 6)
                stdout = (p.stdout or "").strip()
                parts = stdout.split("|")
                if len(parts) >= 4:
                    try:
                        out["status"] = int(parts[0] or 0)
                    except ValueError:
                        out["status"] = 0
                    out["content_type"] = (parts[1] or "").split(";")[0].strip().lower()
                    out["final_url"] = parts[2] or ""
                    try:
                        out["bytes"] = int(float(parts[3] or 0))
                    except ValueError:
                        out["bytes"] = 0
                if p.returncode != 0:
                    out["error"] = (p.stderr or "").strip()[:160] or ("curl exit %d" % p.returncode)
                if out["status"] == 416 and attempt == 0:
                    continue
            except subprocess.TimeoutExpired:
                out["error"] = "timeout"
                out["status"] = 0
            break
        data = b""
        try:
            with open(path, "rb") as f:
                data = f.read(4096)
        except Exception:
            pass
        ct = out["content_type"]
        head = data[:256].lstrip().lower()
        audio_sig = (
            data[:3] == b"ID3"
            or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa")
            or data[:4] in (b"OggS", b"fLaC", b"RIFF", b"FORM", b"FLV ", b"NSVf")
            or b"ftyp" in data[:32]
        )
        ok_status = out["status"] in (200, 206)
        if head.startswith(b"#extm3u"):
            out["kind"] = "hls"
            out["valid"] = ok_status
        elif head.startswith(b"<") or ct in ("text/html", "application/xhtml+xml"):
            out["kind"] = "html"
            out["valid"] = False
            out["note"] = "HTML page instead of audio"
        elif head.startswith(b"[playlist]"):
            out["kind"] = "pls"
            out["valid"] = False
            out["note"] = "PLS playlist (app has no PLS parser)"
        elif ok_status and (
            audio_sig
            or ct.startswith("audio/")
            or ct in (
                "application/ogg", "application/octet-stream", "application/aac",
                "application/vnd.apple.mpegurl", "application/x-mpegurl", "video/mp2t",
                "video/x-flv", "audio/aacp",
            )
        ):
            out["kind"] = "audio"
            out["valid"] = True
        elif ok_status and data:
            sample = data[:128]
            printable = sum(1 for b in sample if 32 <= b < 127 or b in (9, 10, 13)) / max(1, len(sample))
            if printable < 0.65:
                out["kind"] = "binary"
                out["valid"] = True
            else:
                out["kind"] = "text"
                out["valid"] = False
                out["note"] = "text body: " + repr(sample[:60])
        else:
            out["kind"] = "empty"
            out["valid"] = False
        if not out["valid"] and not out["error"]:
            if out["status"] and out["status"] not in (200, 206):
                out["error"] = "HTTP %d" % out["status"]
            elif out["status"] in (200, 206):
                out["error"] = out["note"] or "no audio data"
    finally:
        try:
            os.remove(path)
        except Exception:
            pass
    return out


def valid_catalog_url(url):
    if not url:
        return False
    u = url.strip()
    if len(u) > 768 or "?" in u or "#" in u:
        return False
    try:
        p = urllib.parse.urlparse(u)
    except Exception:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    host = p.hostname.lower()
    return host.count(".") >= 1 and not re.match(r"^[0-9.]+$", host)


def rb_search(name):
    q = urllib.parse.quote(name)
    for host in RB_HOSTS:
        url = ("%s/json/stations/search?name=%s&limit=12&hidebroken=true&order=votes&reverse=true"
               % (host, q))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "FoxFMRadioCatalog/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            continue
    return []


def candidate_urls(st):
    urls = []
    for key in ("url_resolved", "url"):
        u = (st.get(key) or "").strip()
        if u and u not in urls:
            urls.append(u)
    return urls


def check_broken(station):
    """Search Radio Browser for replacements and test the best candidates."""
    names = [station["name"]]
    short = re.sub(r"(?i)\b(radio|fm|راديو|إذاعة|اذاعة)\b", " ", station["name"]).strip()
    if short and short != station["name"]:
        names.append(short)
    seen = {}
    for nm in names:
        for c in rb_search(nm):
            key = (c.get("url_resolved") or c.get("url") or "").strip()
            if not key:
                continue
            if key not in seen or int(c.get("votes") or 0) > int(seen[key].get("votes") or 0):
                seen[key] = c
        if seen:
            break
    out = []
    tested = 0
    for c in sorted(seen.values(), key=lambda x: -int(x.get("votes") or 0)):
        if tested >= 10:
            break
        urls = candidate_urls(c)
        tried = []
        for u in urls:
            for cand in ([u, "http://" + u[len("https://"):]] if u.startswith("https://") else [u]):
                if cand not in tried and valid_catalog_url(cand):
                    tried.append(cand)
        for cand in tried:
            if tested >= 10:
                break
            tested += 1
            pr = curl_probe(cand, timeout=12)
            if pr["valid"] and cand.startswith("http://"):
                out.append({
                    "name": (c.get("name") or "").strip(),
                    "url": cand,
                    "codec": c.get("codec") or "",
                    "bitrate": c.get("bitrate") or 0,
                    "votes": c.get("votes") or 0,
                    "country": c.get("country") or "",
                    "tags": (c.get("tags") or "")[:120],
                    "homepage": (c.get("homepage") or "")[:160],
                    "probe": {"status": pr["status"], "kind": pr["kind"],
                              "content_type": pr["content_type"]},
                })
                break
        if len(out) >= 3:
            break
    return out


def main():
    started = time.time()
    data = json.load(open(CATALOG, encoding="utf-8"))
    stations = data.get("stations") or []
    print("checking %d stations (%d urls)..." % (
        len(stations), sum(len(s.get("urls") or []) for s in stations)))

    probes = {}
    urls = []
    for s in stations:
        for i, u in enumerate(s.get("urls") or []):
            urls.append((s["id"], i, u))
    with ThreadPoolExecutor(max_workers=24) as pool:
        futs = {pool.submit(curl_probe, u): (sid, i, u) for sid, i, u in urls}
        for fut in as_completed(futs):
            sid, i, u = futs[fut]
            probes[(sid, i)] = fut.result()

    results = []
    broken = []
    partial = []
    for s in stations:
        sid = s["id"]
        items = []
        for i, u in enumerate(s.get("urls") or []):
            pr = probes.get((sid, i)) or {"url": u, "valid": False, "error": "not tested"}
            items.append(pr)
        ok = any(x.get("valid") for x in items)
        entry = {
            "id": sid, "name": s["name"], "category": s.get("category"),
            "urls": items, "ok": ok,
        }
        if not ok:
            broken.append(entry)
        elif not items[0].get("valid"):
            partial.append(entry)
        results.append(entry)

    print("stations ok: %d, broken: %d, primary dead but backup ok: %d" % (
        sum(1 for r in results if r["ok"]), len(broken), len(partial)))

    if broken:
        broken_ids = {r["id"] for r in broken}
        print("searching replacements for %d broken stations..." % len(broken))
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = {pool.submit(check_broken, s): s["id"] for s in stations if s["id"] in broken_ids}
            cands = {}
            for fut in as_completed(futs):
                sid = futs[fut]
                try:
                    cands[sid] = fut.result()
                except Exception as e:
                    cands[sid] = []
                    print("candidate search failed for", sid, e)
        for entry in broken:
            entry["candidates"] = cands.get(entry["id"], [])
            print("  %s | %s | candidates: %d" % (
                entry["id"], entry["name"], len(entry["candidates"])))

    report = {
        "generatedAt": int(time.time() * 1000),
        "catalogRevision": data.get("revision"),
        "tester": "curl streaming GET range 0-2047, UA " + UA,
        "totals": {
            "stations": len(stations),
            "urls": len(urls),
            "stationsOk": sum(1 for r in results if r["ok"]),
            "stationsBroken": len(broken),
            "primaryDeadBackupOk": len(partial),
            "urlsOk": sum(1 for k, v in probes.items() if v.get("valid")),
            "urlsDead": sum(1 for k, v in probes.items() if not v.get("valid")),
        },
        "broken": [r["id"] for r in broken],
        "primaryDeadBackupOk": [r["id"] for r in partial],
        "stations": results,
        "elapsedSeconds": int(time.time() - started),
    }
    with open(REPORT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, separators=(",", ":"))
    print("wrote %s (%d bytes, %ds)" % (REPORT, os.path.getsize(REPORT), report["elapsedSeconds"]))
    print("BROKEN:", ", ".join(r["id"] for r in broken) or "none")


if __name__ == "__main__":
    main()

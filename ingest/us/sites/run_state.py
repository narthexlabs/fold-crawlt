#!/usr/bin/env python3
"""National parish-website crawl (lane G4): California's method, every US diocese.

    python3 -I ingest/us/sites/run_state.py inputs                         # build site lists for every diocese with a source
    python3 -I ingest/us/sites/run_state.py chunk --minutes 100 [--workers 24] [--state TX] [--diocese <slug>,...]
    python3 -I ingest/us/sites/run_state.py parse <diocese-slug> [--all]   # (re)parse cached sites of one diocese
    python3 -I ingest/us/sites/run_state.py reparse --state TX,IA --minutes 30  # all cached sites, once per parser version
    python3 -I ingest/us/sites/run_state.py stamp --diocese a,b             # mark re-parsed dioceses once confirmed on origin
    python3 -I ingest/us/sites/run_state.py topup --kinds confession,adoration,liturgy --state TX --minutes 25 [--workers 128]
                                                                           # only the new page kinds, for sites already crawled ok
    python3 -I ingest/us/sites/run_state.py refresh --state TX --minutes 60 [--workers 128] [--limit N]
                                                                           # sites read ok, oldest read first: calendars,
                                                                           # Mass-times pages and home page again
    python3 -I ingest/us/sites/run_state.py readme                         # data/real/us/sites/README.md tables
    python3 -I ingest/us/sites/run_state.py status

Sources of the website list, per diocese (dioceses = data/real/us/dioceses.json slugs):
  1. the diocese's own directory, data/real/us/dioceses/<slug>/parishes.json (ingest/us/dioceses/directory_probe.py)
  2. DiscoverMass, data/real/us/discovermass/<ST>.websites.json (lane G3), assigned to a diocese by the page's diocese
     line; a website the directory already lists keeps the directory's diocese. Unmatched lines -> `unassigned-<st>`.
Sites are keyed by domain exactly as California keys them (ingest/california/sites/build_input.site_key). Not crawled:
social-media pages (recorded as social_only, as in California), the dioceses' own sites, LPi-hosted pages
(parishesonline.com: bulletin host, read by the bulletin lane), and hosts that read as a school.

Crawl: ingest/california/sites/fetch_site.Site (imported at run time, never copied) with one shared pacer: one request at
a time per host, >= 1 s apart, robots.txt Disallow and Crawl-delay honoured (cap 30 s), honest FindTheChurch UA, TLS
verified, challenge / 403 / 429 recorded and never retried harder. Many hosts at once (--workers, default 24).
Parse: ingest/california/sites/run_diocese.cmd_parse (lane A's parser, templates, calendar feeds, privacy screen and
summary), pointed at the US folders. Output data/real/us/sites/<diocese>/<domain>.json + summary.json, same shape as
data/real/california/sites/.

Resumable: data/raw/us/sites/<domain>/manifest.json (gitignored) per site; a site whose record already exists in
data/real/us/sites/ (fresh clone) is not fetched again. `--minutes N` stops starting new sites after N minutes minus a
parse reserve. If our own egress is closed (the sandbox proxy refuses every host), the chunk records that in
progress.json and stops; sites are never written down as dead because of our network.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import shutil
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
CA_SITES = ROOT / "ingest" / "california" / "sites"
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(CA_SITES))
import common_fetch as CF  # noqa: E402
import fetch_site as fs  # noqa: E402
import build_input as BI  # noqa: E402

US = ROOT / "data" / "real" / "us"
OUT = US / "sites"
RAW = ROOT / "data" / "raw" / "us" / "sites"
INPUTS = RAW / "_inputs"
PROGRESS = OUT / "progress.json"
DM_DIR = US / "discovermass"
DIR_DIR = US / "dioceses"
URL_DIR = US / "url_sources"   # lanes G6/G7: Wikidata, OSM, Wikipedia *.websites.json (same shape as DiscoverMass)

FINAL_REC = {"ok", "challenge", "blocked_403", "blocked_429", "http_202", "robots_disallowed", "dns", "not_found", "parked",
             "ssl_error", "conn_error", "timeout", "unreachable_via_proxy", "http_4xx", "http_5xx", "not_html", "social_only"}
EGRESS = {"proxy_denied"}          # our network refused us: says nothing about the site; never final
SKIP_HOST = re.compile(r"(?:^|\.)(?:parishesonline\.com|4lpi\.com|discovermass\.com|ecatholic\.com/?$|usccb\.org|"
                       r"masstimes\.org|catholicmasstime\.org|google\.com|goo\.gl|yelp\.com|wikipedia\.org)$", re.I)
SCHOOL_HOST = re.compile(r"school|academy|prep\b|highschool|\bhs\b|college|universit", re.I)
CHURCH_WORD = re.compile(r"church|parish|catholic|cathedral|basilica|shrine|mission|chapel|newman|st[-.]?|saint|our-?lady|"
                         r"holy|sacred|blessed", re.I)


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def today() -> str:
    return datetime.now(timezone.utc).astimezone().date().isoformat()


# ------------------------------------------------------------------------------------------------ dioceses
def load_sees() -> list[dict]:
    return json.loads((US / "dioceses.json").read_text())["dioceses"]


def _nm(s: str) -> str:
    s = re.sub(r"^(?:the\s+)?(?:roman\s+catholic\s+)?(?:arch)?(?:diocese|eparchy|archeparchy)\s+of\s+", "", (s or "").strip(), flags=re.I)
    return re.sub(r"[^a-z]", "", s.lower().replace("saint", "st"))


def diocese_matcher(sees: list[dict]):
    by = {}
    for s in sees:
        by.setdefault(_nm(s["name"]), s["slug"])
    alias = {"portlandinoregon": "portland", "stpaulandminneapolis": "stpaulminneapolis", "washingtondc": "washington"}
    for a, b in list(alias.items()):
        if a in by:
            by.setdefault(b, by[a])

    def match(line: str | None) -> str | None:
        k = _nm(line or "")
        if not k:
            return None
        if k in by:
            return by[k]
        for kk, slug in by.items():                  # "Galveston-Houston" vs "Galveston Houston"; "St. Paul & Minneapolis"
            if kk and (kk == k.replace("and", "") or kk.replace("and", "") == k):
                return slug
        return None
    return match


def state_order() -> list[str]:
    """States by DiscoverMass church count (a stand-in for Catholic population; no national population file yet)."""
    idx = json.loads((US / "discovermass_index.json").read_text())
    counts = idx.get("by_state_excluding_dup_pages") or {}
    if isinstance(counts, dict) and counts:
        return [k for k, _ in sorted(counts.items(), key=lambda kv: -(kv[1] if isinstance(kv[1], int) else kv[1].get("pages", 0)))]
    return ["NY", "PA", "TX", "CA", "IL", "OH", "MI", "WI", "NJ", "MN", "MA", "FL", "LA", "MO", "IA", "IN", "CT"]


# ------------------------------------------------------------------------------------------------ inputs
def build_inputs() -> dict[str, dict]:
    sees = load_sees()
    match = diocese_matcher(sees)
    see_state = {s["slug"]: s["see_state"] for s in sees}
    diocese_hosts = {BI.host_of(BI.norm_url(s["website"]) or "") for s in sees if s.get("website")}
    recs = []    # (url, src, id, name, city, diocese, state)
    for p in sorted(DIR_DIR.glob("*/parishes.json")):
        slug = p.parent.name
        d = json.loads(p.read_text())
        for r in d.get("records", d if isinstance(d, list) else []):
            recs.append((BI.norm_url(r.get("website")), "directory", f"{slug}:{r.get('rest_id') or r.get('name')}", r.get("name"),
                         r.get("city"), slug, see_state.get(slug)))
    social_dm = []
    website_files = sorted(DM_DIR.glob("*.websites.json")) + sorted(URL_DIR.glob("**/*.websites.json"))
    for p in website_files:
        st = p.name.split(".")[0].upper()
        d = json.loads(p.read_text())
        # other sources may give a flat list of {url, name, city, diocese, slug}; wrap it in the DiscoverMass shape
        if isinstance(d, list):
            d = {"websites": [{"url": w.get("url") or w.get("website"), "churches": [w]} for w in d]}
        elif "websites" in d and d["websites"] and "churches" not in d["websites"][0]:
            d = {**d, "websites": [{"url": w.get("url") or w.get("website"), "churches": [w]} for w in d["websites"]]}
        for w in d.get("websites", []):
            for c in w.get("churches", []):
                recs.append((BI.norm_url(w.get("url")), "discovermass", c.get("slug"), c.get("name"), c.get("city"),
                             match(c.get("diocese")), st))
        for c in d.get("social_only", []):
            social_dm.append((BI.norm_url(c.get("url")), "discovermass", c.get("slug"), c.get("name"), c.get("city"),
                              match(c.get("diocese")), st))
    recs += social_dm
    by_host = defaultdict(set)
    for u, *_ in recs:
        if u:
            by_host[BI.host_of(u)].add(BI.first_seg(u))
    split_hosts = {h for h, segs in by_host.items() if len(segs) > 1 and any(segs)}
    sites: dict[str, dict] = {}
    for u, src, rid, name, city, dio, st in recs:
        if not u:
            continue
        k = BI.site_key(u, split_hosts)
        s = sites.setdefault(k, {"key": k, "home": u, "directory_ids": [], "discovermass_ids": [], "names": [], "cities": [],
                                 "social_only": False, "homes_seen": [], "_dio": Counter(), "_dio_dir": None, "states": []})
        if u not in s["homes_seen"]:
            s["homes_seen"].append(u)
        lst = s["directory_ids"] if src == "directory" else s["discovermass_ids"]
        if rid and rid not in lst:
            lst.append(rid)
        for f, v in (("names", name), ("cities", city), ("states", st)):
            if v and v not in s[f]:
                s[f].append(v)
        if src == "directory" and dio:
            s["_dio_dir"] = s["_dio_dir"] or dio
        elif dio:
            s["_dio"][dio] += 1
    out: dict[str, dict] = {}
    skipped = Counter()
    for s in sites.values():
        hs = sorted(s.pop("homes_seen"), key=lambda x: (len(urlparse(x).path.strip("/")), not x.startswith("https"), len(x)))
        s["home"] = hs[0]
        h = BI.host_of(s["home"])
        s["social_only"] = any(h == x or h.endswith("." + x) for x in BI.SOCIAL_HOSTS)
        dio = s.pop("_dio_dir") or (s["_dio"].most_common(1)[0][0] if s["_dio"] else None)
        s.pop("_dio")
        if not dio:
            dio = "unassigned-" + (s["states"][0].lower() if s["states"] else "xx")
        s["slug"] = dio
        if h in diocese_hosts and not s["social_only"]:
            skipped["diocese_site"] += 1
            continue
        if SKIP_HOST.search(h):
            skipped["non_parish_host"] += 1
            continue
        if SCHOOL_HOST.search(h) and not CHURCH_WORD.search(h.replace("school", "")):
            skipped["school_host"] += 1
            continue
        inp = out.setdefault(dio, {"slug": dio, "directory_records": 0, "discovermass_records": 0, "directory_without_website": 0,
                                   "discovermass_without_website": 0, "sites": []})
        inp["sites"].append(s)
    for dio, inp in out.items():
        inp["sites"].sort(key=lambda s: s["key"])
        inp["directory_records"] = sum(len(s["directory_ids"]) for s in inp["sites"])
        inp["discovermass_records"] = sum(len(s["discovermass_ids"]) for s in inp["sites"])
        inp["built_at"] = now_iso()
        inp["skipped_hosts_all_dioceses"] = dict(skipped)
    INPUTS.mkdir(parents=True, exist_ok=True)
    for dio, inp in out.items():
        (INPUTS / f"{dio}.json").write_text(json.dumps(inp, indent=1, ensure_ascii=False) + "\n", "utf-8")
    return out


def diocese_order(inputs: dict[str, dict]) -> list[str]:
    sees = {s["slug"]: s for s in load_sees()}
    so = state_order()
    rank = {st: i for i, st in enumerate(so)}

    def key(d):
        st = (sees.get(d) or {}).get("see_state") or (d.split("-")[-1].upper() if d.startswith("unassigned-") else "ZZ")
        return (rank.get(st, 99), -len(inputs[d]["sites"]))
    return sorted(inputs, key=key)


# ------------------------------------------------------------------------------------------------ crawl
def out_exists(dio: str, key: str) -> bool:
    fn = OUT / dio / (key.replace("/", "__") + ".json")
    if not fn.exists():
        return False
    try:
        st = json.loads(fn.read_text()).get("crawl_status")
        return st in FINAL_REC or str(st).startswith("wayback-")     # recovered from the Wayback Machine: final
    except ValueError:
        return False


def manifest(key: str) -> dict | None:
    mp = RAW / key.replace("/", "__") / "manifest.json"
    if not mp.exists():
        return None
    try:
        return json.loads(mp.read_text())
    except ValueError:
        return None


def need_fetch(dio: str, s: dict) -> bool:
    if s["social_only"] or out_exists(dio, s["key"]):
        return False
    m = manifest(s["key"])
    return not (m and m.get("complete") and m.get("status") not in EGRESS)


def crawl(queue: list[tuple[str, dict]], workers: int, stop_at: float, log) -> dict:
    pacer = fs.Pacer(1.0)
    stats = Counter()
    lock = threading.Lock()
    egress_run = [0]
    halt = threading.Event()
    RAW.mkdir(parents=True, exist_ok=True)

    def work(item):
        dio, s = item
        if halt.is_set() or time.time() > stop_at:
            return
        site = fs.Site(s["key"], CF.https_only(s["home"]), str(RAW), pacer, False, today(), "sandbox",
                       time.monotonic() + max(30.0, min(fs.SITE_SECONDS, stop_at - time.time())))
        m = site.run()
        st = m.get("status") or "?"
        if st in EGRESS:
            shutil.rmtree(RAW / s["key"].replace("/", "__"), ignore_errors=True)     # never record our own refusal
            with lock:
                egress_run[0] += 1
                stats["egress_refused"] += 1
                if egress_run[0] >= 15:
                    ok, _ = CF.egress_open()
                    if not ok:
                        halt.set()
                        log("EGRESS CLOSED mid-chunk: stopping")
                    egress_run[0] = 0
            return
        with lock:
            egress_run[0] = 0
            stats[st] += 1
            stats["done" if m.get("complete") else "cut"] += 1
            n = stats["done"] + stats["cut"]
            if n % 25 == 0:
                log(f"  fetched {n}: {dict(stats)}")

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(work, queue))
    stats["halted_egress"] = int(halt.is_set())
    return dict(stats)


# ------------------------------------------------------------------------------------------------ parse (lane A's code)
_RD = None


def run_diocese():
    """ingest/california/sites/run_diocese.py, pointed at the US folders (imported at run time: picks up lane A's work)."""
    global _RD
    if _RD is None:
        import requests
        import requests.utils
        requests.utils.default_user_agent = lambda *a, **k: CF.UA      # honest name for the live calendar-feed reads too
        import run_diocese as rd
        rd.RAW, rd.OUT, rd.TODAY = RAW, OUT, today()
        _RD = rd
    return _RD


def set_zone(dio: str) -> None:
    """Calendar times are stored in the parish's local time, not Pacific (adapters.TZ is California's by default)."""
    from zoneinfo import ZoneInfo
    import timezones
    run_diocese()
    import events  # noqa: F401  (puts ingest/connectors/calendars on the path)
    import adapters
    st = {s["slug"]: s["see_state"] for s in load_sees()}.get(dio) or (dio[-2:].upper() if dio.startswith("unassigned-") else None)
    adapters.TZ = ZoneInfo(timezones.zone(dio, st))


def parse(dio: str, only_all: bool = False, log=print) -> int:
    rd = run_diocese()
    inp = json.loads((INPUTS / f"{dio}.json").read_text())
    keys = set()
    for s in inp["sites"]:
        fn = OUT / dio / (s["key"].replace("/", "__") + ".json")
        if s["social_only"]:
            if not fn.exists():
                keys.add(s["key"])
            continue
        m = manifest(s["key"])
        if not m or not m.get("complete") or m.get("status") in EGRESS:
            continue
        if fn.exists() and out_exists(dio, s["key"]) and str(json.loads(fn.read_text()).get("crawl_status", "")).startswith("wayback-") \
                and m.get("status") != "ok":
            continue                      # a Wayback recovery is not overwritten by a re-parse of the live challenge page
        if fn.exists() and not m.get("rendered") and '"fetch_mode": "rendered"' in fn.read_text():
            continue                      # a rendered read (render_fetch.py) is not overwritten from a plain, JS-less cache
        if only_all or not fn.exists() or fn.stat().st_mtime < (RAW / s["key"].replace("/", "__") / "manifest.json").stat().st_mtime:
            keys.add(s["key"])
    if not keys:
        if (OUT / dio).exists() and any(p.name != "summary.json" for p in (OUT / dio).glob("*.json")):
            rd.finalize(dio)
        return 0
    log(f"  parse {dio}: {len(keys)} sites")
    set_zone(dio)
    rd.cmd_parse(dio, keys, False)        # parses `keys`, writes records, then finalize(dio) -> summary.json
    return len(keys)


# ------------------------------------------------------------------------------------------------ progress / readme
def write_progress(inputs: dict[str, dict], extra: dict | None = None) -> dict:
    prog = json.loads(PROGRESS.read_text()) if PROGRESS.exists() else {}
    prog.setdefault("chunks", [])
    if extra:
        prog["chunks"].append(extra)
        prog["chunks"] = prog["chunks"][-60:]
    ds = {}
    for dio in diocese_order(inputs):
        sites = inputs[dio]["sites"]
        recs = [json.loads(p.read_text()) for p in (OUT / dio).glob("*.json") if p.name != "summary.json"] if (OUT / dio).exists() else []
        st = Counter("wayback" if str(r.get("crawl_status")).startswith("wayback-") else r.get("crawl_status") for r in recs)
        done = sum(1 for r in recs if r.get("crawl_status") in FINAL_REC or str(r.get("crawl_status")).startswith("wayback-"))
        ds[dio] = {"sites_in_list": len(sites), "records": done, "finished": done >= len(sites),
                   "ok": st.get("ok", 0), "by_status": dict(st.most_common())}
    prog["dioceses"] = ds
    tot = Counter()
    for v in ds.values():
        tot["sites_in_list"] += v["sites_in_list"]
        tot["records"] += v["records"]
        tot["ok"] += v["ok"]
    prog["totals"] = dict(tot)
    prog["us_parish_pages_discovermass"] = 20147
    prog["updated_at"] = now_iso()
    OUT.mkdir(parents=True, exist_ok=True)
    PROGRESS.write_text(json.dumps(prog, indent=1, ensure_ascii=False) + "\n")
    return prog


def cmd_readme() -> None:
    prog = json.loads(PROGRESS.read_text()) if PROGRESS.exists() else {"dioceses": {}, "chunks": []}
    dstat = {}
    p = DIR_DIR / "directory_status.json"
    if p.exists():
        dstat = json.loads(p.read_text())
    L = ["# US parish websites (`data/real/us/sites/`)", "",
         "Lane G4 of docs/HANDOFF.md: California's parish-website crawl (data/real/california/sites/) run for every US diocese. "
         "Files only; nothing here is in Supabase. Code: `ingest/us/sites/run_state.py` (list + crawl + parse), which imports "
         "`ingest/california/sites/fetch_site.py` (crawler) and `run_diocese.py` / `parse_site.py` / `events.py` (parser, "
         "templates, calendar feeds, privacy screen) at run time, so lane A's template work applies here automatically.", "",
         "## Sources of the website list", "",
         "1. The diocese's own directory where it is machine-readable: `data/real/us/dioceses/<slug>/parishes.json`, written by "
         "`ingest/us/dioceses/directory_probe.py` (status per see in `data/real/us/dioceses/directory_status.json`). Primary.",
         "2. DiscoverMass church pages, `data/real/us/discovermass/<ST>.websites.json` (lane G3). Fallback; each website is "
         "assigned to a diocese by the DiscoverMass diocese line (unmatched lines go to `unassigned-<st>`).",
         "Sites are keyed by domain (one site may serve a parish and its missions). Not crawled: social-media pages (kept as "
         "`social_only` with the link), the dioceses' own sites, LPi-hosted pages (parishesonline.com) and hosts that read as schools.", "",
         "## Rules kept", "",
         "- Honest user agent `FindTheChurch/0.1 (+https://oakland-diocese-dashboard.vercel.app/about)`; robots.txt Disallow and "
         "Crawl-delay honoured; one request at a time per host, at least 1 s apart; up to 24 different hosts at once; TLS verified; "
         "no cookies, no JavaScript.",
         "- A challenge (Cloudflare, Sucuri, Imperva, captcha) is recorded as `challenge`; 403/429 as `blocked_403`/`blocked_429`. "
         "Never retried harder, solved or worked around.",
         "- If our own network refuses a request (the sandbox proxy answers 403 to CONNECT), nothing is recorded for that site and "
         "the chunk stops; it is not a fact about the parish.",
         "- Privacy: the same screens as California (`ingest/public/privacy.py` screen + contact sweep on every record; calendar "
         "events through `ingest/connectors/calendars/privacy.py` and the shared detector). No names, phones or e-mails of private "
         "people.", "",
         "## Files", "",
         "Same shape as `data/real/california/sites/` (see its README): `<diocese>/<domain>.json` per site, `<diocese>/summary.json`, "
         "and `progress.json` (per-diocese counts and the log of chunks).", "",
         "## Resume", "",
         "From a clean clone: `bash scripts/us/sites_chunk.sh` (pull, 100 minutes over the next unfinished dioceses, commit, push). "
         "By hand: `python3 -I ingest/us/sites/run_state.py chunk --minutes 100`. Directory probe: "
         "`python3 -I ingest/us/dioceses/directory_probe.py`.", "",
         "## Status per diocese", ""]
    ds = prog.get("dioceses", {})
    if not ds:
        L.append("No diocese crawled yet (see the log below).")
    else:
        L += ["| diocese | sites in list | records | ok | challenge | blocked | dead | social-only |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
        dead = {"dns", "not_found", "parked", "ssl_error", "conn_error", "timeout", "unreachable_via_proxy", "http_4xx", "http_5xx", "not_html"}
        for dio, v in ds.items():
            b = v["by_status"]
            L.append(f"| {dio} | {v['sites_in_list']} | {v['records']} | {b.get('ok', 0)} | {b.get('challenge', 0)} | "
                     f"{b.get('blocked_403', 0) + b.get('blocked_429', 0) + b.get('http_202', 0) + b.get('robots_disallowed', 0)} | "
                     f"{sum(n for k, n in b.items() if k in dead)} | {b.get('social_only', 0)} |")
    if dstat.get("counts"):
        L += ["", f"Diocese directory probe: {dstat['counts']}."]
    L += ["", "## Chunk log", ""]
    for c in prog.get("chunks", [])[-15:]:
        L.append(f"- {c.get('started_at')}: {c.get('result')}")
    L.append("")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "README.md").write_text("\n".join(L), "utf-8")


# ------------------------------------------------------------------------------------------------ main
def cmd_chunk(a) -> int:
    t0 = time.time()
    log = lambda s: print(f"{now_iso()} {s}", flush=True)  # noqa: E731
    started = now_iso()
    if not a.skip_egress_check:
        ok, probes = CF.egress_open()
        if not ok:
            log("EGRESS CLOSED: this machine cannot reach ordinary websites (proxy refusal). Nothing crawled.")
            inputs = build_inputs()
            write_progress(inputs, {"started_at": started, "result": "egress closed (sandbox proxy refused every probe host); nothing crawled",
                                    "probes": probes})
            cmd_readme()
            return 3
    inputs = build_inputs()
    order = diocese_order(inputs)
    if a.state:
        sees = {s["slug"]: s["see_state"] for s in load_sees()}
        sts = {x.upper() for x in a.state.split(",")}
        order = [d for d in order if sees.get(d) in sts or (d.startswith("unassigned-") and d[-2:].upper() in sts)]
    if a.diocese:
        want = [x for x in a.diocese.split(",") if x]
        order = [d for d in want if d in inputs]
    queue = []
    for d in order:
        queue += [(d, s) for s in inputs[d]["sites"] if need_fetch(d, s)]
    log(f"{len(inputs)} dioceses with a list, {sum(len(v['sites']) for v in inputs.values())} sites; {len(queue)} to fetch this chunk")
    reserve = min(25 * 60, a.minutes * 60 * 0.25)
    stop_at = t0 + a.minutes * 60 - reserve
    stats = crawl(queue, a.workers, stop_at, log) if queue else {}
    log(f"crawl: {stats}")
    touched = []
    for d in order:
        if time.time() > t0 + a.minutes * 60 - 60:
            break
        try:
            if parse(d, log=log):
                touched.append(d)
        except Exception as e:  # noqa: BLE001 - one diocese must not stop the chunk
            log(f"  PARSE FAILED {d}: {e!r}")
    write_progress(inputs, {"started_at": started, "ended_at": now_iso(), "result": f"fetched {stats}; parsed {len(touched)} dioceses",
                            "touched": touched})
    cmd_readme()
    (RAW / "_last_touched.json").write_text(json.dumps(touched))
    log(f"done; touched {touched}")
    return 4 if stats.get("halted_egress") else 0


def parser_version() -> str:
    """Hash of ingest/california/sites/parse_site.py + templates: the re-parse stamp is per parser version."""
    import hashlib
    h = hashlib.sha256()
    for f in sorted([CA_SITES / "parse_site.py", *sorted((CA_SITES / "templates").glob("*.py"))]):
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


REPARSE_STAMP = RAW / "_reparsed.json"
REPARSE_STATS = RAW / "_reparse_stats.json"


def _load_stamp(ver: str) -> dict:
    try:
        stamp = json.loads(REPARSE_STAMP.read_text()) if REPARSE_STAMP.exists() else {}
    except ValueError:
        stamp = {}
    return stamp if stamp.get("parser") == ver else {"parser": ver, "done": []}


def _rec_digest(dio: str) -> dict[str, str]:
    """sha1 of each record of a diocese (top-level fetched_at left out), to count the records a re-parse changed."""
    import hashlib
    out = {}
    if not (OUT / dio).exists():
        return out
    for f in (OUT / dio).glob("*.json"):
        if f.name == "summary.json":
            continue
        try:
            r = json.loads(f.read_text())
            if isinstance(r, dict):
                r.pop("fetched_at", None)
            out[f.name] = hashlib.sha1(json.dumps(r, sort_keys=True).encode()).hexdigest()
        except ValueError:
            out[f.name] = "unreadable"
    return out


def cmd_reparse(a) -> int:
    """Re-parse every cached site of the --state group with the current parser (on a runner: its own fresh raw cache, so the
    fixes reach records whose crawl is newer than any other machine's cache). --minutes is the budget.

    Once per parser version, but a diocese counts as done only when its re-parsed records are confirmed on origin/main:
    this command never writes the stamp. It writes data/raw/us/sites/_last_touched.json (every diocese it processed, for
    the caller to commit) and _reparse_stats.json (records re-parsed / changed per diocese, dioceses left); the caller
    pushes, checks the commit reached origin, then runs `stamp --diocese a,b` (2026-11-01: stamps saved with the runner
    cache after rejected pushes made every later re-parse a no-op). --skip: dioceses already processed in this job."""
    t0 = time.time()
    ver = parser_version()
    stamp = _load_stamp(ver)
    skip = {x for x in (a.skip or "").split(",") if x}
    inputs = build_inputs()
    order = diocese_order(inputs)
    if a.state:
        sees = {s["slug"]: s["see_state"] for s in load_sees()}
        sts = {x.upper() for x in a.state.split(",")}
        order = [d for d in order if sees.get(d) in sts or (d.startswith("unassigned-") and d[-2:].upper() in sts)]
    done_now, stats = [], {}
    for d in order:
        if d in stamp["done"] or d in skip:
            continue
        if time.time() > t0 + a.minutes * 60:
            break
        before = _rec_digest(d)
        try:
            n = parse(d, True, log=print)
        except Exception as e:  # noqa: BLE001 - one diocese must not stop the pass
            print(f"  REPARSE FAILED {d}: {e!r}", flush=True)
            continue
        after = _rec_digest(d)
        changed = sum(1 for k, v in after.items() if before.get(k) != v)
        stats[d] = {"records": n, "changed": changed}
        done_now.append(d)
        print(f"  reparsed {d}: {n} records, {changed} changed", flush=True)
    left = [d for d in order if d not in stamp["done"] and d not in skip and d not in done_now]
    rec_n = sum(v["records"] for v in stats.values())
    chg_n = sum(v["changed"] for v in stats.values())
    print(f"reparse parser={ver}: {len(done_now)} dioceses processed ({rec_n} records re-parsed, {chg_n} changed); "
          f"{len(stamp['done'])} already stamped; {len(left)} left", flush=True)
    write_progress(inputs)
    cmd_readme()
    RAW.mkdir(parents=True, exist_ok=True)
    (RAW / "_last_touched.json").write_text(json.dumps(done_now))
    REPARSE_STATS.write_text(json.dumps({"parser": ver, "dioceses": stats, "records": rec_n, "changed": chg_n,
                                         "left": left, "stamped": len(stamp["done"])}))
    return 0


def cmd_stamp(a) -> int:
    """Mark dioceses as re-parsed with the current parser (call only after their commits are confirmed on origin/main)."""
    ver = parser_version()
    stamp = _load_stamp(ver)
    add = [x for x in (a.diocese or "").split(",") if x and x not in stamp["done"]]
    stamp["done"] += add
    RAW.mkdir(parents=True, exist_ok=True)
    REPARSE_STAMP.write_text(json.dumps(stamp))
    print(f"stamp parser={ver}: +{len(add)} dioceses confirmed on origin, {len(stamp['done'])} stamped in all", flush=True)
    return 0


# ------------------------------------------------------------------------------------------------ top-up (2026-11-01)
TOPUP = RAW / "_topup"


def _record(dio: str, key: str) -> dict | None:
    fn = OUT / dio / (key.replace("/", "__") + ".json")
    try:
        return json.loads(fn.read_text()) if fn.exists() else None
    except ValueError:
        return None


def topup_needed(dio: str, s: dict, kinds: tuple[str, ...]) -> bool:
    """A site whose record says crawl_status ok, which has none of `kinds` among its fetched pages and has not been
    topped up for them yet (the stamp lives in the record, so a fresh runner cache does not repeat the work)."""
    if s["social_only"]:
        return False
    rec = _record(dio, s["key"])
    if not rec or rec.get("crawl_status") != "ok" or rec.get("fetch_mode") == "rendered":
        return False
    done = set((rec.get("topup") or {}).get("kinds") or [])
    have = {p.get("category") for p in rec.get("pages") or []}
    return any(k not in have and k not in done for k in kinds)


def topup_merge(dio: str, s: dict, tdir: Path, m: dict, kinds: tuple[str, ...]) -> bool:
    """A site topped up without its full raw cache (crawled on another machine): parse its home page plus the new pages
    and add to the stored record only what is new -- confession / adoration rows (and Mass rows when the record has no
    Sunday Mass) whose (kind, day, start) the record lacks, the new pages' entries, schedule notes. Nothing is removed."""
    import parse_site as P
    import templates as T
    fn = OUT / dio / (s["key"].replace("/", "__") + ".json")
    rec = _record(dio, s["key"])
    if rec is None:
        return False
    pages = P.load_pages(tdir, m)
    new = [p for p in pages if p.kind in kinds]
    added = 0
    if new:
        home = [p for p in pages if p.kind == "home"]
        try:
            res = T.parse_schedule(home + new, rec.get("names") or [])
            rows = P.row_hygiene(res["rows"], {})
        except Exception as e:  # noqa: BLE001
            rows = []
            rec.setdefault("topup_errors", []).append(repr(e)[:160])
        new_urls = {p.url for p in new}
        have = {(r.get("kind"), r.get("day"), (r.get("time") or "")[:5]) for r in rec.get("schedule_rows") or []}
        for r in rows:
            if r.get("source_url") not in new_urls:
                continue
            if r["kind"] not in ("confession", "adoration") and not (r["kind"] == "mass" and not rec.get("has_sunday")):
                continue
            k = (r["kind"], r["day"], (r["time"] or "")[:5])
            if k in have:
                continue
            have.add(k)
            rec.setdefault("schedule_rows", []).append(dict(r, topup=True))
            added += 1
        known = {p.get("url") for p in rec.get("pages") or []}
        rec["pages"] = (rec.get("pages") or []) + [{"category": p.kind, "url": p.url, "status": p.rec.get("status"), "class": "ok"}
                                                   for p in new if p.url not in known]
        notes = P.schedule_notes(new)
        if notes:
            seen = {(n["kind"], n["phrase"].lower()) for n in rec.get("schedule_notes") or []}
            rec["schedule_notes"] = (rec.get("schedule_notes") or []) + [n for n in notes if (n["kind"], n["phrase"].lower()) not in seen]
    tu = m.get("topup") or {}
    rec["topup"] = {"kinds": sorted(set((rec.get("topup") or {}).get("kinds") or []) | set(kinds)), "at": tu.get("at") or now_iso(),
                    "requests": tu.get("requests"), "found": tu.get("found") or [], "rows_added": added, "mode": "merge"}
    P.screen_record(rec)
    fn.write_text(json.dumps(rec, indent=1, ensure_ascii=False) + "\n", "utf-8")
    return True


def cmd_topup(a) -> int:
    """Fetch only the new page kinds (fetch_site.NEW_KINDS: confession, adoration, liturgy) for sites already crawled ok,
    then re-parse them. Same pacer, robots.txt, Crawl-delay, honest user agent and refusal rules as the crawl; at most one
    page per kind plus one guessed URL per kind for eCatholic / WordPress sites whose nav has no such link. A site whose
    full raw cache is on this machine is topped up in that cache and parsed in full; any other site is topped up in
    data/raw/us/sites/_topup/<domain>/ (its home page fetched once more) and the new rows are merged into its record."""
    t0 = time.time()
    log = lambda s: print(f"{now_iso()} {s}", flush=True)  # noqa: E731
    kinds = tuple(k for k in a.kinds.split(",") if k in fs.NEW_KINDS)
    if not kinds:
        log(f"no known kinds in {a.kinds!r} (known: {fs.NEW_KINDS})")
        return 2
    if not a.skip_egress_check:
        ok, _ = CF.egress_open()
        if not ok:
            log("EGRESS CLOSED: nothing topped up.")
            return 3
    inputs = build_inputs()
    order = diocese_order(inputs)
    if a.state:
        sees = {s["slug"]: s["see_state"] for s in load_sees()}
        sts = {x.upper() for x in a.state.split(",")}
        order = [d for d in order if sees.get(d) in sts or (d.startswith("unassigned-") and d[-2:].upper() in sts)]
    if a.diocese:
        order = [d for d in a.diocese.split(",") if d in inputs]
    queue = [(d, s) for d in order for s in inputs[d]["sites"] if topup_needed(d, s, kinds)]
    log(f"top-up {kinds}: {len(queue)} sites")
    reserve = min(8 * 60, a.minutes * 60 * 0.25)
    stop_at = t0 + a.minutes * 60 - reserve
    pacer = fs.Pacer(1.0)
    stats, lock = Counter(), threading.Lock()
    full: dict[str, set] = defaultdict(set)
    merge: list[tuple[str, dict, Path, dict]] = []

    def work(item):
        dio, s = item
        if time.time() > stop_at:
            return
        dl = time.monotonic() + max(30.0, min(fs.SITE_SECONDS, stop_at - time.time()))
        m0 = manifest(s["key"])
        try:
            if m0 and m0.get("complete") and m0.get("status") == "ok":
                site = fs.Site(s["key"], m0["home"], str(RAW), pacer, False, today(), "sandbox", dl)
                m = site.topup(kinds)
                with lock:
                    full[dio].add(s["key"])
            else:
                rec = _record(dio, s["key"]) or {}
                home = CF.https_only(rec.get("final_url") or rec.get("home_url") or s["home"])
                site = fs.Site(s["key"], home, str(TOPUP), pacer, False, today(), "sandbox", dl)
                site._robots()
                if site.rp is not None and not site.rp.can_fetch("*", home):
                    m = dict(site.m, topup={"kinds": list(kinds), "at": now_iso(), "requests": 0, "found": [], "note": "robots_disallowed"})
                else:
                    h = site.get(home, "home")
                    site.m["status"] = h["class"]
                    site.m["final_home"] = h.get("final_url") or home
                    site.m["topup_only"] = True
                    m = site.topup(kinds) if h["class"] == "ok" else dict(site.m, topup={"kinds": list(kinds), "at": now_iso(),
                                                                                             "requests": 1, "found": [], "note": h["class"]})
                with lock:
                    merge.append((dio, s, TOPUP / s["key"].replace("/", "__"), m))
        except fs.Deadline:
            return
        except Exception as e:  # noqa: BLE001 - one site must not stop the run
            with lock:
                stats["error"] += 1
            log(f"  topup error {s['key']}: {e!r}")
            return
        with lock:
            stats["sites"] += 1
            for k in (m.get("topup") or {}).get("found") or []:
                stats["found_" + k] += 1
            stats["requests"] += (m.get("topup") or {}).get("requests") or 0
            if stats["sites"] % 50 == 0:
                log(f"  topped up {stats['sites']}: {dict(stats)}")

    with cf.ThreadPoolExecutor(max_workers=a.workers) as ex:
        list(ex.map(work, queue))
    log(f"fetch: {dict(stats)}")
    rd = run_diocese()
    touched = set()
    for dio, keys in full.items():
        try:
            set_zone(dio)
            rd.cmd_parse(dio, keys, False)
            touched.add(dio)
        except Exception as e:  # noqa: BLE001
            log(f"  PARSE FAILED {dio}: {e!r}")
    for dio, s, tdir, m in merge:
        try:
            if topup_merge(dio, s, tdir, m, kinds):
                touched.add(dio)
        except Exception as e:  # noqa: BLE001
            log(f"  MERGE FAILED {s['key']}: {e!r}")
    for dio in touched:
        try:
            rd.finalize(dio)
        except Exception:  # noqa: BLE001
            pass
    left = sum(1 for d in order for s in inputs[d]["sites"] if topup_needed(d, s, kinds))
    write_progress(inputs, {"started_at": now_iso(), "result": f"top-up {kinds}: {dict(stats)}; {left} sites left", "touched": sorted(touched)})
    (RAW / "_last_touched.json").write_text(json.dumps(sorted(touched)))
    log(f"top-up done; touched {sorted(touched)}; {left} sites still to top up")
    return 0


# ------------------------------------------------------------------------------------------------ refresh (2026-12-22)
REFRESH = RAW / "_refresh"
REFRESH_REPORT = US / "refresh"
REFUSALS = {"challenge", "blocked_403", "blocked_429", "robots_disallowed", "crawl_delay_over_cap"}


def special_season(d) -> str | None:
    """Weeks when Mass-times pages carry one-off holiday schedules: a time seen then is not taken as a weekly time."""
    y = d.year
    if (d.month, d.day) >= (12, 8) or (d.month, d.day) <= (1, 10):
        return "christmas"
    a, b, c = y % 19, y // 100, y % 100                              # Easter (anonymous Gregorian algorithm)
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    l = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * l) // 451
    easter = type(d)(y, (h + l - 7 * m + 114) // 31, (h + l - 7 * m + 114) % 31 + 1)
    return "holy_week" if -14 <= (d - easter).days <= 3 else None


def last_read(rec: dict) -> str:
    return max((rec.get("refresh") or {}).get("at") or "", rec.get("fetched_at") or "")


def upcoming(rec: dict, days: int = 30) -> int:
    from datetime import timedelta
    a = datetime.now(timezone.utc).date()
    lo, hi = a.isoformat(), (a + timedelta(days=days)).isoformat()
    return sum(1 for e in rec.get("events") or [] if lo <= (e.get("start") or "")[:10] <= hi)


def _row_key(r: dict) -> tuple:
    return r.get("kind"), r.get("day"), (r.get("time") or "")[:5]


def refresh_merge(old: dict, new: dict, rf: dict, season: str | None) -> dict:
    """The refreshed record: calendars and events from today's read; schedule rows found again get today's read date.
    Outside the holiday seasons a changed schedule replaces the old one, unless today's read found no Mass at all.
    Groups, social links and the office contact stay as they were (their pages were not asked for again)."""
    out = dict(old)
    for k in ("pages", "calendar_feeds", "events", "event_counts", "robots_note", "final_url", "fetched_at"):
        if k in new:
            out[k] = new[k]
    if new.get("topup") and not out.get("topup"):
        out["topup"] = new["topup"]        # a full read asked for those page kinds: the sites job must not ask again
    if new.get("bulletin"):
        out["bulletin"] = new["bulletin"]
    # a calendar that answered before and could not be asked today keeps its earlier events (and their earlier read date)
    now_ok = {f.get("feed_id") for f in out.get("calendar_feeds") or [] if (f.get("last_fetch") or {}).get("status") == 200}
    hop_failed = any(f.get("status") == "blocked" for f in out.get("calendar_feeds") or [])
    for f in old.get("calendar_feeds") or []:
        if (f.get("last_fetch") or {}).get("status") != 200 or f.get("feed_id") in now_ok:
            continue
        failed = rf.get("tribe_failed") not in (None, "not_found") if f.get("type") == "tribe_rest" else hop_failed
        if failed:
            out["calendar_feeds"] = [x for x in out["calendar_feeds"] if x.get("feed_id") != f["feed_id"]] + [f]
            have = {e.get("id") for e in out["events"]}
            out["events"] = out["events"] + [e for e in old.get("events") or [] if e.get("feed_id") == f["feed_id"] and e.get("id") not in have]
    import parse_site as P
    cal = P.calendar_rows(out.get("events") or [])
    out.pop("calendar_schedule_rows", None)
    if cal:
        out["calendar_schedule_rows"] = cal
    was, now = old.get("schedule_rows") or [], new.get("schedule_rows") or []
    found = {}
    for r in now:
        found.setdefault(_row_key(r), r)
    lost_mass = any(r.get("kind") == "mass" for r in was) and not any(r.get("kind") == "mass" for r in now)
    confirmed = sum(1 for r in was if _row_key(r) in found)
    if season or lost_mass:
        out["schedule_rows"] = [dict(r, fetched_at=max(found[_row_key(r)].get("fetched_at") or "", r.get("fetched_at") or ""),
                                     source_url=found[_row_key(r)].get("source_url") or r.get("source_url"))
                                if _row_key(r) in found else r for r in was]
        old_keys = {_row_key(r) for r in was}
        held = sum(1 for k in found if k not in old_keys)
    else:
        for k in ("schedule_rows", "schedule_template", "has_sunday", "schedule_partial", "schedule_none", "schedule_notes", "schedule_dropped",
                  "schedule_images", "schedule_note"):
            out.pop(k, None)
            if k in new:
                out[k] = new[k]
        held = 0
    out["refresh"] = {"at": rf["at"], "status": "ok", "pages_read": rf["pages_read"], "rows_before": len(was), "rows_confirmed": confirmed,
                      **({"rows_new_held": held, "held_because": season or "no Mass time found today"} if held else {}),
                      **({"rows_kept_unconfirmed": len(was) - confirmed} if (season or lost_mass) and len(was) > confirmed else {}),
                      **({"pages_failed": rf["failed"]} if rf.get("failed") else {})}
    P.screen_record(out)
    return out


def cmd_refresh(a) -> int:
    """Re-read what goes stale on sites already read ok, longest-ago first: the site's calendar feeds, its calendar and Mass-times /
    confession / adoration / liturgy pages and its home page. Same pacer, robots.txt, Crawl-delay, honest user agent and refusal
    rules as the crawl. A site whose raw pages are not on this machine is read once in full (at most fetch_site.MAX_PAGES), so
    the next refresh is light. Not refreshed: sites that refused or failed, Wayback copies, JavaScript sites (job render), California."""
    from datetime import timedelta
    t0 = time.time()
    log = lambda s: print(f"{now_iso()} {s}", flush=True)  # noqa: E731
    if not a.skip_egress_check:
        ok, _ = CF.egress_open()
        if not ok:
            log("EGRESS CLOSED: nothing refreshed.")
            return 3
    rd = run_diocese()
    import parse_site as P  # noqa: F401
    inputs = build_inputs()
    sees = {s["slug"]: s["see_state"] for s in load_sees()}
    order = [d for d in diocese_order(inputs) if sees.get(d) != "CA" and d != "unassigned-ca"]
    if a.state:
        sts = {x.upper() for x in a.state.split(",")}
        order = [d for d in order if sees.get(d) in sts or (d.startswith("unassigned-") and d[-2:].upper() in sts)]
    if a.diocese:
        order = [d for d in a.diocese.split(",") if d in inputs]
    cut = (datetime.now(timezone.utc) - timedelta(days=a.min_age_days)).isoformat()
    season = special_season(datetime.now(timezone.utc).date())
    queue, tally = [], Counter()
    for i, d in enumerate(order):
        for s in inputs[d]["sites"]:
            rec = None if s["social_only"] else _record(d, s["key"])
            if not rec or rec.get("crawl_status") != "ok":
                continue
            if rec.get("fetch_mode") == "rendered":
                tally["javascript_sites_not_refreshed"] += 1
                continue
            tally["sites_in_scope"] += 1
            if last_read(rec) < cut:
                queue.append((last_read(rec)[:10], i, d, s))
    queue.sort(key=lambda q: (q[0], q[1]))
    due = len(queue)
    if a.limit:
        queue = queue[:a.limit]
    log(f"refresh: {tally['sites_in_scope']} sites in scope, {due} not read since {cut[:10]}, season={season}")
    shutil.rmtree(REFRESH, ignore_errors=True)
    REFRESH.mkdir(parents=True)
    (REFRESH / "_inputs").symlink_to(INPUTS)
    pacer, lock = fs.Pacer(1.0), threading.Lock()
    stop_at = t0 + a.minutes * 60
    touched, fetch_s, parse_s, seconds_per_batch = set(), 0.0, 0.0, 0.0
    real_finalize = rd.finalize
    results: list[tuple[str, dict, dict]] = []

    # Many parish sites share one hosting company's server (2026-12-22: 49 sites of one Joomla host answered 429 when a batch asked
    # them side by side). At most two sites of one server at a time; after a 429 the server's other sites wait for a later run.
    servers: dict[str, threading.Semaphore] = {}
    server_429: set[str] = set()

    def server_of(host: str) -> str:
        import socket
        try:
            return socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)[0][4][0]
        except OSError:
            return host

    def work(item):
        ip = server_of(urlparse(item[3]["home"]).hostname or item[3]["key"])
        with lock:
            sem = servers.setdefault(ip, threading.Semaphore(2))
        with sem:
            if ip in server_429:
                with lock:
                    tally["left_server_said_429"] += 1
                return
            ask(item)
            if any(s is item[3] and m["refresh"].get("stopped") == "blocked_429" for _, s, m in list(results)):
                server_429.add(ip)

    def ask(item):
        _, _, dio, s = item
        nm = s["key"].replace("/", "__")
        m0, home = manifest(s["key"]), CF.https_only(s["home"])
        light = bool(m0 and m0.get("complete") and m0.get("status") == "ok" and not m0.get("rendered"))
        try:
            if light:
                shutil.copytree(RAW / nm, REFRESH / nm)
                shutil.rmtree(REFRESH / nm / "feeds_extra", ignore_errors=True)
            site = fs.Site(s["key"], m0["home"] if light else home, str(REFRESH), pacer, False, today(), "sandbox", time.monotonic() + fs.SITE_SECONDS)
            m = site.refresh() if light else site.run()
            if not light:
                m["refresh"] = {"at": now_iso(), "pages_read": sum(1 for p in m["pages"] if p.get("class") == "ok"), "failed": {},
                                "stopped": None if m.get("status") == "ok" else m.get("status")}
                m["topup"] = {"kinds": sorted(fs.NEW_KINDS), "at": now_iso(), "requests": 0, "found": []}    # asked for in this full read
                tribe = [p.get("class") for p in m["pages"] if p.get("kind") == "tribe_events"]
                if tribe and "ok" not in tribe:
                    m["refresh"]["tribe_failed"] = tribe[0]
                if not m.get("complete"):
                    raise fs.Deadline()
                site.save()
        except fs.Deadline:
            with lock:
                tally["cut_by_time"] += 1
                results.append((dio, s, {"refresh": {"at": now_iso(), "stopped": "time_cap"}}))
            return
        except Exception as e:  # noqa: BLE001 - one site must not stop the run
            log(f"  refresh error {s['key']}: {e!r}")
            with lock:
                results.append((dio, s, {"refresh": {"at": now_iso(), "stopped": "error"}}))
            return
        with lock:
            tally["light" if light else "full"] += 1
            tally["requests_ok"] += m["refresh"]["pages_read"]
            results.append((dio, s, m))

    BATCH, n_done, left_429 = 160, 0, 0
    while queue and time.time() + max(90.0, seconds_per_batch * 1.2) < stop_at:
        batch, queue = queue[:BATCH], queue[BATCH:]
        results.clear()
        t1 = time.time()
        with cf.ThreadPoolExecutor(max_workers=a.workers) as ex:
            list(ex.map(work, batch))
        t2 = time.time()
        by_dio: dict[str, list] = defaultdict(list)
        for dio, s, m in results:
            by_dio[dio].append((s, m))
        rd.RAW, rd.finalize = REFRESH, lambda slug: None
        try:
            for dio, items in by_dio.items():
                olds = {s["key"]: _record(dio, s["key"]) for s, _ in items}
                good = {s["key"]: m for s, m in items if not m["refresh"].get("stopped")}
                if good:
                    set_zone(dio)
                    rd.cmd_parse(dio, set(good), False)
                for s, m in items:
                    k, old, rf = s["key"], olds[s["key"]], m["refresh"]
                    fn = OUT / dio / (k.replace("/", "__") + ".json")
                    new = _record(dio, k) if k in good else None
                    if new is None or new.get("parse_error") or new.get("crawl_status") != "ok":
                        why = rf.get("stopped") or "parse_error"
                        rec = dict(old, refresh={"at": rf["at"], "status": why, "last_ok": (old.get("refresh") or {}).get("last_ok") or old.get("fetched_at")})
                        tally["refused" if why in REFUSALS else "not_answering"] += 1
                        tally["why_" + why] += 1
                    else:
                        rec = refresh_merge(old, new, rf, season)
                        tally["re_read"] += 1
                        for x in rec["calendar_feeds"]:
                            if x.get("status") == "active":
                                st = (x.get("last_fetch") or {}).get("status")
                                tally[f"feed_{st}"] += 1
                        for kk in ("rows_before", "rows_confirmed", "rows_new_held", "rows_kept_unconfirmed"):
                            tally[kk] += rec["refresh"].get(kk) or 0
                        if not season:        # in a holiday season the kept raw pages stay the ordinary-time ones
                            nm = k.replace("/", "__")
                            shutil.rmtree(RAW / nm, ignore_errors=True)
                            shutil.move(str(REFRESH / nm), str(RAW / nm))
                    tally["events_next_30_days_before"] += upcoming(old)
                    tally["events_next_30_days_after"] += upcoming(rec)
                    tally["sites_with_events_before"] += bool(upcoming(old))
                    tally["sites_with_events_after"] += bool(upcoming(rec))
                    fn.write_text(json.dumps(rec, indent=1, ensure_ascii=False) + "\n", "utf-8")
                touched.add(dio)
        finally:
            rd.RAW, rd.finalize = RAW, real_finalize
        for dio, s, _ in results:
            shutil.rmtree(REFRESH / s["key"].replace("/", "__"), ignore_errors=True)
        n_done += len(results)
        left_429 += len(batch) - len(results)
        fetch_s, parse_s = fetch_s + t2 - t1, parse_s + time.time() - t2
        seconds_per_batch = time.time() - t1
        log(f"  {n_done} of {due}: fetch {t2 - t1:.0f} s, parse {time.time() - t2:.0f} s; {dict(tally)}")
    for dio in sorted(touched):
        try:
            rd.finalize(dio)
        except Exception as e:  # noqa: BLE001
            log(f"  summary failed {dio}: {e!r}")
    shutil.rmtree(REFRESH, ignore_errors=True)
    left = due - n_done
    grp = (a.state or a.diocese or "all").replace(",", "-")[:60]
    REFRESH_REPORT.mkdir(parents=True, exist_ok=True)
    rp = REFRESH_REPORT / f"sites-{grp}.json"
    runs = json.loads(rp.read_text())["runs"] if rp.exists() else []
    if left_429 and left == left_429:
        left = 0                       # only sites of servers that said 429 remain: this round is over, the next one asks them first
    line = {"started_at": datetime.fromtimestamp(t0, timezone.utc).replace(microsecond=0).isoformat(), "ended_at": now_iso(), "season": season,
            "sites_asked": n_done, "sites_left": left, "fetch_seconds": round(fetch_s), "parse_seconds": round(parse_s), **dict(tally)}
    rp.write_text(json.dumps({"group": a.state or a.diocese or "all", "what": "ingest/us/sites/run_state.py refresh, one entry per run",
                              "runs": (runs + [line])[-40:]}, indent=1) + "\n")
    (RAW / "_last_touched.json").write_text(json.dumps(sorted(touched)))
    print("REFRESH " + json.dumps(line), flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["inputs", "chunk", "parse", "reparse", "stamp", "topup", "refresh", "readme", "status"])
    ap.add_argument("--kinds", default="confession,adoration,liturgy", help="topup: page kinds to add (fetch_site.NEW_KINDS)")
    ap.add_argument("slug", nargs="?")
    ap.add_argument("--minutes", type=float, default=100)
    ap.add_argument("--workers", type=int, default=24)
    ap.add_argument("--state", default="")
    ap.add_argument("--diocese", default="")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="refresh: at most this many sites")
    ap.add_argument("--min-age-days", type=float, default=6, help="refresh: skip sites read or tried within this many days")
    ap.add_argument("--skip", default="", help="reparse: dioceses already processed in this job (comma-separated)")
    ap.add_argument("--skip-egress-check", action="store_true", help="local tests only")
    a = ap.parse_args()
    if a.cmd == "inputs":
        inp = build_inputs()
        for d in diocese_order(inp):
            print(f"{d:70s} {len(inp[d]['sites'])}")
    elif a.cmd == "chunk":
        return cmd_chunk(a)
    elif a.cmd == "parse":
        parse(a.slug, a.all)
        write_progress(build_inputs())
    elif a.cmd == "reparse":
        return cmd_reparse(a)
    elif a.cmd == "stamp":
        return cmd_stamp(a)
    elif a.cmd == "topup":
        return cmd_topup(a)
    elif a.cmd == "refresh":
        return cmd_refresh(a)
    elif a.cmd == "readme":
        cmd_readme()
    elif a.cmd == "status":
        print(json.dumps(write_progress(build_inputs())["totals"], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

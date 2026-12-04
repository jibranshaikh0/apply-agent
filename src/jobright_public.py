#!/usr/bin/env python3
"""Public Jobright listing scraper. No login, no cookies, read-only.

Reads the server-rendered category pages (https://jobright.ai/jobs/<slug>?page=N),
which embed listings as JSON in __NEXT_DATA__. Pages are newest-first.
Throttled (default 6s between requests); stops on 403/429.

usage: jobright_public.py --days 14 --pages 8 --out jobright_public.json [--slugs a,b]
"""
import argparse, json, re, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone

BASE = "https://jobright.ai/jobs/"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
DEFAULT_SLUGS = ["software-engineer", "it-support", "data-analyst", "security-analyst",
                 "qa-engineer", "systems-analyst", "technical-support", "consultant",
                 "business-analyst", "help-desk"]
OK_LEVELS = {"Entry Level", "New Grad", None, ""}

def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")

def parse(html):
    m = re.search(r'__NEXT_DATA__[^>]*>(.*?)</script>', html, re.S)
    if not m: return []
    return json.loads(m.group(1))["props"]["pageProps"].get("jobList", [])

def run(slugs, pages, days, delay):
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    seen, out = set(), []
    for slug in slugs:
        for p in range(1, pages + 1):
            url = f"{BASE}{slug}" + (f"?page={p}" if p > 1 else "")
            try:
                jl = parse(fetch(url))
            except urllib.error.HTTPError as e:
                print(f"[stop] {url} HTTP {e.code}", file=sys.stderr)
                if e.code in (403, 429): return out
                break
            except Exception as e:
                print(f"[err] {url} {e}", file=sys.stderr); break
            if not jl: break
            for j in jl:
                r, c = j["jobResult"], j["companyResult"]
                if r["jobId"] in seen: continue
                seen.add(r["jobId"])
                ts = datetime.strptime(r["publishTime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
                if ts < cutoff: continue
                out.append({"jobId": r["jobId"], "title": r["jobTitle"], "company": c.get("companyName"),
                            "location": r.get("jobLocation"), "remote": r.get("isRemote"),
                            "seniority": r.get("jobSeniority"), "minYears": r.get("minYearsOfExperience"),
                            "published_utc": r["publishTime"], "employmentType": r.get("employmentType"),
                            "applyLink": r.get("applyLink"), "jobright_url": f"https://jobright.ai/jobs/info/{r['jobId']}",
                            "summary": r.get("jobSummary"), "h1b": r.get("h1BStatus"), "slug": slug})
            time.sleep(delay)
    return out

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14); ap.add_argument("--pages", type=int, default=5)
    ap.add_argument("--delay", type=float, default=6.0); ap.add_argument("--out", default="jobright_public.json")
    ap.add_argument("--slugs", default=",".join(DEFAULT_SLUGS))
    a = ap.parse_args()
    res = run(a.slugs.split(","), a.pages, a.days, a.delay)
    json.dump(res, open(a.out, "w"), indent=1)
    print(f"wrote {len(res)} listings to {a.out}")

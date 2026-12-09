#!/usr/bin/env python3
"""Collect public Apple App Store data for product / competitor research.

Uses only Apple's public, key-free endpoints:
  lookup   https://itunes.apple.com/lookup            app metadata
  search   https://itunes.apple.com/search            keyword search (store ranking order)
  reviews  https://itunes.apple.com/<cc>/rss/customerreviews   latest <=500 reviews

Every output carries the UTC fetch time and the endpoint, so numbers in a report can cite them.
Python 3.8+, standard library only.
"""
import argparse
import csv
import gzip
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone

UA = "Mozilla/5.0 (app-competitor-research)"
MAX_REVIEW_PAGES = 10  # Apple's RSS feed stops at page 10 (50 reviews per page)


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_json(url, retries=3):
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body.decode("utf-8"))
        except urllib.error.HTTPError as e:
            # 403/429 = rate limited (~20 calls/min); back off. Other HTTP errors are final.
            if e.code not in (403, 429) or attempt == retries - 1:
                raise
        except urllib.error.URLError:
            if attempt == retries - 1:
                raise
        time.sleep(10 * (attempt + 1))
    raise RuntimeError("unreachable")


def slim(app, full=False):
    out = {
        "id": app.get("trackId"),
        "name": app.get("trackName"),
        "seller": app.get("sellerName"),
        "rating": round(app.get("averageUserRating") or 0, 2),
        "rating_count": app.get("userRatingCount") or 0,
        "price": app.get("formattedPrice"),
        "genres": "/".join(app.get("genres") or []),
        "version": app.get("version"),
        "updated": (app.get("currentVersionReleaseDate") or "")[:10],
        "released": (app.get("releaseDate") or "")[:10],
        "size_mb": round(int(app.get("fileSizeBytes") or 0) / 1e6, 1),
        "min_os": app.get("minimumOsVersion"),
        "url": (app.get("trackViewUrl") or "").split("?")[0],
    }
    if full:
        out["description"] = app.get("description")
        out["release_notes"] = app.get("releaseNotes")
        out["screenshots"] = app.get("screenshotUrls")
        out["ipad_screenshots"] = app.get("ipadScreenshotUrls")
        out["supported_devices"] = len(app.get("supportedDevices") or [])
        out["languages"] = app.get("languageCodesISO2A")
        out["advisories"] = app.get("advisories")
    return out


def emit(rows, fmt, meta):
    if fmt == "json":
        json.dump({"meta": meta, "rows": rows}, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return
    if not rows:
        print(f"# {json.dumps(meta, ensure_ascii=False)}\n# no rows", file=sys.stderr)
        return
    print(f"# {json.dumps(meta, ensure_ascii=False)}", file=sys.stderr)
    w = csv.DictWriter(sys.stdout, fieldnames=list(rows[0].keys()), extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v) for k, v in r.items()})


def cmd_lookup(a):
    url = "https://itunes.apple.com/lookup?" + urllib.parse.urlencode(
        {"id": ",".join(a.ids), "country": a.country, "entity": "software"})
    data = get_json(url)
    rows = [slim(r, a.full) for r in data.get("results", []) if r.get("wrapperType") == "software"]
    missing = sorted(set(a.ids) - {str(r["id"]) for r in rows})
    emit(rows, a.format, {"endpoint": url, "fetched_at": now(), "missing_ids": missing})


def cmd_search(a):
    """Run several keyword probes; merge results so apps hit by many probes rank first."""
    apps, hits, best, by_term = {}, Counter(), {}, {}
    for i, term in enumerate(a.terms):
        if i:
            time.sleep(a.delay)
        url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(
            {"term": term, "country": a.country, "entity": "software", "limit": a.limit})
        results = get_json(url).get("results", [])
        by_term[term] = len(results)
        for rank, r in enumerate(results, 1):
            row = slim(r)
            apps[row["id"]] = row
            hits[row["id"]] += 1
            best[row["id"]] = min(best.get(row["id"], rank), rank)
    rows = []
    for app_id, row in apps.items():
        if row["rating_count"] < a.min_ratings:
            continue
        rows.append({"hits": hits[app_id], "best_rank": best[app_id], **row})
    rows.sort(key=lambda r: (-r["hits"], r["best_rank"], -r["rating_count"]))
    emit(rows, a.format, {"endpoint": "https://itunes.apple.com/search", "country": a.country,
                          "fetched_at": now(), "results_per_term": by_term})


def fetch_reviews(app_id, country, pages, sort):
    reviews = []
    for page in range(1, min(pages, MAX_REVIEW_PAGES) + 1):
        url = f"https://itunes.apple.com/{country}/rss/customerreviews/page={page}/id={app_id}/sortby={sort}/json"
        try:
            entries = get_json(url).get("feed", {}).get("entry", [])
        except urllib.error.HTTPError as e:
            # Apple answers past-the-end pages with an error instead of an empty feed; say where we stopped.
            print(f"# reviews stopped at page {page}: HTTP {e.code}", file=sys.stderr)
            break
        if isinstance(entries, dict):  # a single-entry page is not wrapped in a list
            entries = [entries]
        page_reviews = [e for e in entries if "im:rating" in e]  # skip the app-info entry
        if not page_reviews:
            break
        for e in page_reviews:
            reviews.append({
                "date": e["updated"]["label"][:10],
                "rating": int(e["im:rating"]["label"]),
                "version": e.get("im:version", {}).get("label"),
                "votes": int(e.get("im:voteSum", {}).get("label") or 0),
                "title": e["title"]["label"],
                "content": e["content"]["label"].replace("\r", " ").replace("\n", " "),
            })
    return reviews


def cmd_reviews(a):
    reviews = fetch_reviews(a.id, a.country, a.pages, a.sort)
    if a.max_rating:
        reviews = [r for r in reviews if r["rating"] <= a.max_rating]
    meta = {"endpoint": f"https://itunes.apple.com/{a.country}/rss/customerreviews/id={a.id}/sortby={a.sort}",
            "fetched_at": now(), "count": len(reviews)}
    if a.summary:
        dates = sorted(r["date"] for r in reviews)
        meta.update({
            "date_range": [dates[0], dates[-1]] if dates else None,
            "stars": {s: sum(r["rating"] == s for r in reviews) for s in range(5, 0, -1)},
            "versions": dict(Counter(r["version"] for r in reviews).most_common(8)),
        })
        json.dump(meta, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return
    emit(reviews, a.format, meta)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--country", default="cn", help="storefront code, default cn")
    p.add_argument("--format", choices=["csv", "json"], default="csv")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("lookup", help="metadata for one or more app ids")
    s.add_argument("ids", nargs="+")
    s.add_argument("--full", action="store_true", help="include description, release notes, screenshots")
    s.set_defaults(func=cmd_lookup)

    s = sub.add_parser("search", help="merge several keyword searches into one candidate list")
    s.add_argument("terms", nargs="+")
    s.add_argument("--limit", type=int, default=50, help="results per term, max 200")
    s.add_argument("--min-ratings", type=int, default=0, help="drop apps with fewer ratings")
    s.add_argument("--delay", type=float, default=3.0, help="seconds between calls (rate limit ~20/min)")
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("reviews", help="latest reviews from the public RSS feed (max 500)")
    s.add_argument("id")
    s.add_argument("--pages", type=int, default=MAX_REVIEW_PAGES)
    s.add_argument("--sort", choices=["mostrecent", "mosthelpful"], default="mostrecent")
    s.add_argument("--max-rating", type=int, help="keep reviews with at most N stars")
    s.add_argument("--summary", action="store_true", help="print star / version distribution only")
    s.set_defaults(func=cmd_reviews)

    a = p.parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()

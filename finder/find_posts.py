"""
LinkedIn post finder for the Cybrary content desk.

Searches LinkedIn posts through an Apify actor (no LinkedIn login involved),
keeps the ones with enough engagement on Nick's and Chris's topics, and adds
them to the app's "finds" table in Supabase.

Environment variables (set as GitHub secrets):
  APIFY_TOKEN           Apify > Settings > API & Integrations
  SUPABASE_URL          Supabase > Project Settings > API
  SUPABASE_SERVICE_KEY  Supabase > Project Settings > API > service_role (keep secret)

Local test without any accounts:
  python finder/find_posts.py --sample finder/sample_results.json --dry-run
"""
import argparse, json, os, re, sys, urllib.parse, urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))


def load_config():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        return json.load(f)


def http(method, url, body=None, headers=None, timeout=360):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


# ---------------------------------------------------------------- Apify
def run_apify(cfg, keywords, token):
    actor = cfg["apify_actor"]
    q = urllib.parse.urlencode({"timeout": 300, "maxTotalChargeUsd": cfg.get("max_spend_per_run_usd", 0.5)})
    body = {"keywords": keywords, "maxItems": cfg["posts_per_keyword"],
            "datePosted": cfg.get("date_window", "week"), "sortBy": "relevance"}
    url = f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items?{q}"
    items = http("POST", url, body, {"Authorization": f"Bearer {token}"})
    return items or []


# ---------------------------------------------------------------- normalize
def pick(d, *paths, default=None):
    for p in paths:
        cur = d
        for k in p.split("."):
            cur = cur.get(k) if isinstance(cur, dict) else None
            if cur is None:
                break
        if cur not in (None, ""):
            return cur
    return default


def num(v):
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        s = v.strip().lower().replace(",", "")
        m = re.match(r"([\d.]+)\s*([km]?)", s)
        if m:
            n = float(m[1]) * {"k": 1e3, "m": 1e6}.get(m[2], 1)
            return int(n)
    if isinstance(v, dict):  # reactions by type
        return sum(num(x) for x in v.values())
    if isinstance(v, list):
        return sum(num(x.get("count", 0)) for x in v if isinstance(x, dict))
    return 0


def post_id(url):
    m = re.search(r"(?:activity|ugcPost|share)[:-](\d{15,})", url or "")
    return m[1] if m else (url or "").split("?")[0].rstrip("/")


def normalize(item):
    url = pick(item, "postUrl", "url", "post_url", "linkedinUrl", "shareUrl")
    author = pick(item, "author") if isinstance(pick(item, "author"), dict) else {}
    a_name = pick(author, "name", "fullName") or pick(item, "authorName", "author_name", "author.name")
    if not a_name and isinstance(item.get("author"), str):
        a_name = item["author"]
    return {
        "url": url,
        "text": pick(item, "text", "content", "postText", "commentary", default="") or "",
        "author_name": a_name,
        "author_headline": pick(author, "headline", "occupation", "title") or pick(item, "authorHeadline", "author_headline"),
        "author_url": pick(author, "profileUrl", "url", "linkedinUrl") or pick(item, "authorProfileUrl", "author_url"),
        "reactions": num(pick(item, "stats.reactions", "stats.total_reactions", "reactions", "numLikes", "likes", "totalReactionCount", "reactionsCount", default=0)),
        "comments": num(pick(item, "stats.comments", "comments", "numComments", "commentsCount", default=0)),
        "reposts": num(pick(item, "stats.reposts", "stats.shares", "reposts", "numShares", "shares", "repostsCount", default=0)),
        "posted_at": pick(item, "postedAtIso", "posted_at", "postedAt", "postedDate", "date", "posted_at.date"),
        "matched_keyword": pick(item, "matchedKeyword", "keyword", "searchKeyword"),
        "is_repost": bool(pick(item, "isRepost", "is_repost", default=False)),
    }


# ---------------------------------------------------------------- filters
STOP = set("the and to of a in is for that you it on with this are be as we our your have not but at from or can what they more how".split())


def looks_english(text):
    letters = re.findall(r"[^\W\d_]", text)
    if not letters:
        return False
    ascii_share = sum(c.isascii() for c in letters) / len(letters)
    words = re.findall(r"[a-zA-Z']+", text.lower())[:120]
    hits = sum(w in STOP for w in words)
    return ascii_share > 0.85 and hits >= max(3, len(words) // 15)


def has_any(text, phrases):
    t = " " + text.lower() + " "
    return [p for p in phrases if p.lower() in t]


def competitor_hit(name, low_text, everything):
    # short names like "INE" and "SANS" must match as whole words
    pat = r"(?<![a-z0-9])" + re.escape(name.lower()) + r"(?![a-z0-9])"
    return re.search(pat, low_text) is not None if len(name) <= 4 else name.lower() in everything


def why_excluded(p, cfg):
    ex = cfg["exclude"]
    text = p["text"] or ""
    who = f"{p['author_name'] or ''} {p['author_headline'] or ''}".lower()
    low = text.lower()
    if p["is_repost"] and len(text) < 40:
        return "plain repost"
    if ex.get("english_only") and not looks_english(text):
        return "not English"
    if has_any(text, ex["job_ad_phrases"]):
        return "job posting"
    for c in ex["competitors"]:
        if competitor_hit(c, who, who):
            return f"competitor author ({c})"
        if competitor_hit(c, low, low) and has_any(text, ex["promo_words"]):
            return f"competitor promo ({c})"
    return None


def topics_for(text, topic_map):
    t = " " + text.lower() + " "
    hit = lambda term: re.search(r"(?<![a-z0-9])" + re.escape(term.strip()), t) is not None
    return [name for name, terms in topic_map.items() if any(hit(term) for term in terms)]


def score(p, n_topics, now):
    base = p["reactions"] + 5 * p["comments"] + 3 * p["reposts"]
    age_days = 3.0
    try:
        age_days = max(0.0, (now - datetime.fromisoformat(str(p["posted_at"]).replace("Z", "+00:00"))).total_seconds() / 86400)
    except Exception:
        pass
    return round(base * (1 + 0.25 * min(n_topics, 4)) / (1 + age_days / 7), 1)


def process(items, exec_key, cfg, now, log):
    ec = cfg["execs"][exec_key]
    keep, seen = [], set()
    for raw in items:
        p = normalize(raw)
        if not p["url"]:
            log["no url"] = log.get("no url", 0) + 1
            continue
        pid = post_id(p["url"])
        if pid in seen:
            continue
        seen.add(pid)
        if p["reactions"] < cfg["min_reactions"] or p["comments"] < cfg["min_comments"]:
            log["low engagement"] = log.get("low engagement", 0) + 1
            continue
        reason = why_excluded(p, cfg)
        if reason:
            log[reason] = log.get(reason, 0) + 1
            continue
        tps = topics_for(f"{p['text']} {p['author_headline'] or ''}", ec["topics"])
        if not tps:
            log["off topic"] = log.get("off topic", 0) + 1
            continue
        keep.append({
            "id": f"{exec_key}:{pid}", "exec": exec_key, "url": p["url"],
            "author_name": p["author_name"], "author_headline": p["author_headline"], "author_url": p["author_url"],
            "text": p["text"][:6000], "reactions": p["reactions"], "comments": p["comments"], "reposts": p["reposts"],
            "posted_at": p["posted_at"] if p["posted_at"] and re.match(r"\d{4}-\d{2}-\d{2}", str(p["posted_at"])) else None,
            "matched_keyword": p["matched_keyword"], "topics": tps, "score": score(p, len(tps), now),
        })
    return keep


# ---------------------------------------------------------------- Supabase
def save(rows, url, key):
    if not rows:
        return
    endpoint = url.rstrip("/") + "/rest/v1/finds?on_conflict=id"
    headers = {"apikey": key, "Prefer": "resolution=ignore-duplicates,return=minimal"}
    if not key.startswith("sb_"):  # legacy service_role keys also go in the Authorization header
        headers["Authorization"] = f"Bearer {key}"
    http("POST", endpoint, rows, headers)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", help="read results from a JSON file instead of calling Apify (applies to every exec)")
    ap.add_argument("--dry-run", action="store_true", help="print what would be saved; don't write to Supabase")
    ap.add_argument("--exec", choices=["chris", "nick"], help="only run one exec")
    args = ap.parse_args()
    cfg = load_config()
    now = datetime.now(timezone.utc)
    total = 0
    for exec_key, ec in cfg["execs"].items():
        if args.exec and exec_key != args.exec:
            continue
        if args.sample:
            with open(args.sample, encoding="utf-8") as f:
                items = json.load(f)
        else:
            items = run_apify(cfg, ec["search_keywords"], os.environ["APIFY_TOKEN"])
        log = {}
        rows = process(items, exec_key, cfg, now, log)
        rows.sort(key=lambda r: -r["score"])
        print(f"{exec_key}: {len(items)} posts searched, {len(rows)} kept. Skipped: {json.dumps(log)}")
        for r in rows[:15]:
            print(f"   {r['reactions']:>5} reactions {r['comments']:>4} comments  {(r['author_name'] or '?')[:40]:40}  {', '.join(r['topics'][:3])}")
        if not args.dry_run:
            save(rows, os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
        total += len(rows)
    print(f"Done: {total} finds {'(dry run, nothing saved)' if args.dry_run else 'added (existing ones left as they were)'}.")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code} from {e.url.split('?')[0]}: {e.read()[:500]!r}", file=sys.stderr)
        sys.exit(1)

"""
Engagement checker for the Cybrary content desk.

Once a post is live and its LinkedIn link is in the app, this job looks up the
post's public numbers (reactions, comments, reposts and the top comments) about
1, 3 and 7 days after it went up, through an Apify actor (no LinkedIn login).
Results go into the app's post_metrics table.

The finder comes first. Before every run this job asks Apify how much of the
month's free credit is used, sets aside what the finder still needs for its
remaining Monday and Wednesday runs this cycle, and only checks posts if the
rest covers it. Near the limit it keeps only the final (7-day) check. It also
stops at the spending limit and the pause switch in the app's Settings.

Environment variables (GitHub secrets, the same ones the finder uses):
  APIFY_TOKEN, SUPABASE_URL, SUPABASE_SERVICE_KEY

Local test without any accounts:
  python finder/metrics.py --sample finder/sample_metrics.json --dry-run
"""
import argparse, json, os, re, sys, urllib.parse, urllib.request
from datetime import date, datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from find_posts import http, num, pick, post_id  # noqa: E402  (same helpers as the finder)


def load_config():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    m = {
        "apify_actor": "gio21~linkedin-post-scraper",
        "checkpoints_days": [1, 3, 7],
        "grace_days": 4,
        "max_comments": 10,
        "cost_per_post_usd": 0.005,
        "min_charge_per_run_usd": 0.01,
        "max_spend_per_run_usd": 0.15,
        "monthly_credit_usd": 5.0,
        "finder_cost_per_run_usd": 0.45,
        "finder_days": [0, 2],          # Monday, Wednesday (Python: Monday = 0)
        "default_limit_usd": 4.5,
        "reduce_within_usd": 0.5,
    }
    m.update(cfg.get("metrics") or {})
    return m


# ---------------------------------------------------------------- Supabase
def sb_headers(key, extra=None):
    h = {"apikey": key, **(extra or {})}
    if not key.startswith("sb_"):
        h["Authorization"] = f"Bearer {key}"
    return h


def sb_get(url, key, path):
    return http("GET", url.rstrip("/") + "/rest/v1/" + path, None, sb_headers(key))


def sb_upsert(url, key, table, rows, conflict):
    if not rows:
        return
    endpoint = f"{url.rstrip('/')}/rest/v1/{table}?on_conflict={conflict}"
    http("POST", endpoint, rows, sb_headers(key, {"Prefer": "resolution=merge-duplicates,return=minimal"}))


def get_settings(url, key):
    rows = sb_get(url, key, "app_settings?select=key,value&key=in.(metrics_paused,metrics_limit_usd)") or []
    return {r["key"]: r["value"] for r in rows}


def save_status(url, key, status, dry):
    status["checked_at"] = datetime.now(timezone.utc).isoformat()
    print("Status:", json.dumps(status))
    if dry:
        return
    sb_upsert(url, key, "app_settings",
              [{"key": "metrics_status", "value": status, "updated_at": status["checked_at"], "updated_by": "engagement checker"}], "key")


# ---------------------------------------------------------------- what is due
def to_date(v):
    try:
        return date.fromisoformat(str(v)[:10])
    except Exception:
        return None


def due_checks(posts, done, cfg, today):
    """One check per post: the latest checkpoint that is due and not done yet."""
    cps = sorted(cfg["checkpoints_days"])
    out = []
    for p in posts:
        d = to_date(p.get("posted_date"))
        if not d or not p.get("live_url"):
            continue
        age = (today - d).days
        if age < cps[0] or age > cps[-1] + cfg["grace_days"]:
            continue
        reached = [c for c in cps if age >= c]
        cp = reached[-1]
        if f"{cp}d" in done.get(str(p["id"]), set()):
            continue
        out.append({"post": p, "checkpoint": f"{cp}d", "final": cp == cps[-1]})
    return out


# ---------------------------------------------------------------- Apify budget
def finder_runs_left(now, cycle_end, days):
    n, d = 0, now.date() + timedelta(days=1)
    while d <= cycle_end.date():
        if d.weekday() in days:
            n += 1
        d += timedelta(days=1)
    if now.weekday() in days and now.hour < 12:   # today's finder run hasn't happened yet
        n += 1
    return n


def apify_usage(token):
    r = http("GET", "https://api.apify.com/v2/users/me/limits", None, {"Authorization": f"Bearer {token}"}, timeout=60)
    d = (r or {}).get("data") or {}
    used = float(((d.get("current") or {}).get("monthlyUsageUsd")) or 0)
    end = ((d.get("monthlyUsageCycle") or {}).get("endAt")) or ""
    try:
        cycle_end = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except Exception:
        n = datetime.now(timezone.utc)
        cycle_end = (n.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(seconds=1)
    return used, cycle_end


def plan_budget(checks, cfg, used, cycle_end, limit, now):
    """Decide what can run. Returns (checks to run, state, message, numbers)."""
    credit = float(cfg["monthly_credit_usd"])
    reserve = finder_runs_left(now, cycle_end, cfg["finder_days"]) * float(cfg["finder_cost_per_run_usd"])
    room = min(credit - reserve, limit) - used
    cost = lambda n: 0 if n == 0 else max(cfg["min_charge_per_run_usd"], n * cfg["cost_per_post_usd"])
    info = {"apify_used_usd": round(used, 2), "finder_reserve_usd": round(reserve, 2), "limit_usd": round(limit, 2),
            "credit_usd": credit, "cycle_end": cycle_end.date().isoformat()}
    resume = (cycle_end + timedelta(days=1)).strftime("%b %-d")
    if not checks:
        return [], "ok", "Nothing due.", info
    if used >= limit:
        return [], "paused_budget", f"Spending limit reached (${used:.2f} of ${limit:.2f}). Checks resume {resume}.", info
    if room < cost(1):
        return [], "paused_budget", (f"Paused so the finder keeps its credit: ${used:.2f} used, ${reserve:.2f} set aside for "
                                     f"the finder's remaining runs. Checks resume {resume}."), info
    run, state, msg = checks, "ok", ""
    if room < float(cfg["reduce_within_usd"]):
        run = [c for c in checks if c["final"]]
        state, msg = "reduced", "Credit is getting low, so only the final 7-day checks are running."
    while run and cost(len(run)) > room:
        run = run[:-1]
    if len(run) < len(checks) and state == "ok":
        state, msg = "reduced", f"Credit is getting low, so {len(checks) - len(run)} check(s) were skipped."
    return run, state, msg, info


# ---------------------------------------------------------------- Apify run
def run_actor(cfg, urls, token):
    q = urllib.parse.urlencode({"timeout": 240, "maxTotalChargeUsd": cfg["max_spend_per_run_usd"]})
    body = {"mode": "posts", "postUrls": urls, "maxComments": cfg["max_comments"]}
    url = f"https://api.apify.com/v2/acts/{cfg['apify_actor']}/run-sync-get-dataset-items?{q}"
    return http("POST", url, body, {"Authorization": f"Bearer {token}"}, timeout=300) or []


def norm_comment(c):
    if not isinstance(c, dict):
        return None
    a = c.get("author") if isinstance(c.get("author"), dict) else {}
    text = pick(c, "text", "comment", "commentText", "content", default="") or ""
    if not text.strip():
        return None
    author = pick(a, "name", "fullName") or pick(c, "authorName", "author_name")
    if not author and isinstance(c.get("author"), str):
        author = c["author"]
    return {"author": author,
            "text": text[:1500],
            "date": pick(c, "datePublished", "postedAt", "date", "createdAt"),
            "likes": num(pick(c, "likes", "numLikes", "reactions", "likesCount", default=0))}


def norm_result(item):
    comments = pick(item, "comments", "topComments")
    tops = [x for x in (norm_comment(c) for c in (comments if isinstance(comments, list) else [])) if x]
    ccount = pick(item, "commentCount", "commentsCount", "numComments", "stats.comments")
    if ccount is None and not isinstance(comments, list):
        ccount = comments
    return {
        "url": pick(item, "url", "postUrl", "input", "inputUrl"),
        "reactions": num(pick(item, "reactions", "totalReactionCount", "numLikes", "stats.reactions", "likes", default=0)),
        "comments": num(ccount if ccount is not None else len(tops)),
        "reposts": num(pick(item, "shares", "reposts", "numShares", "repostsCount", "stats.reposts", default=0)),
        "top_comments": tops,
    }


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", help="read Apify results from a JSON file instead of calling Apify")
    ap.add_argument("--posts", help="read posts from a JSON file instead of Supabase (for testing)")
    ap.add_argument("--used", type=float, help="pretend this much Apify credit is used (for testing)")
    ap.add_argument("--dry-run", action="store_true", help="print what would be saved; don't write to Supabase")
    args = ap.parse_args()
    cfg = load_config()
    now = datetime.now(timezone.utc)
    today = datetime.now().date()
    url, key = os.environ.get("SUPABASE_URL", ""), os.environ.get("SUPABASE_SERVICE_KEY", "")

    # 1. posts and what's already been checked
    if args.posts:
        with open(args.posts, encoding="utf-8") as f:
            posts = json.load(f)
        done, settings = {}, {}
    else:
        since = (today - timedelta(days=max(cfg["checkpoints_days"]) + cfg["grace_days"])).isoformat()
        posts = sb_get(url, key, f"posts?select=id,exec,live_url,posted_date,status&live_url=not.is.null&posted_date=gte.{since}") or []
        ids = ",".join(str(p["id"]) for p in posts)
        done = {}
        if ids:
            for r in sb_get(url, key, f"post_metrics?select=post_id,checkpoint&source=eq.public&post_id=in.({ids})") or []:
                done.setdefault(str(r["post_id"]), set()).add(r["checkpoint"])
        settings = get_settings(url, key)

    checks = due_checks(posts, done, cfg, today)
    print(f"{len(posts)} live posts with a link in the window; {len(checks)} check(s) due.")

    # 2. pause switch and budget
    if settings.get("metrics_paused") in (True, "true"):
        return save_status(url, key, {"state": "paused_manual", "message": "Paused in Settings.", "due": len(checks)}, args.dry_run or args.posts)
    try:
        limit = float(settings.get("metrics_limit_usd") or cfg["default_limit_usd"])
    except (TypeError, ValueError):
        limit = float(cfg["default_limit_usd"])
    if args.used is not None or args.sample:
        used, cycle_end = (args.used or 0.0), (now.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(seconds=1)
    else:
        used, cycle_end = apify_usage(os.environ["APIFY_TOKEN"])
    run, state, msg, info = plan_budget(checks, cfg, used, cycle_end, limit, now)
    print(f"Apify: ${used:.2f} used, ${info['finder_reserve_usd']:.2f} set aside for the finder, limit ${limit:.2f}. Running {len(run)} of {len(checks)}.")
    if not run:
        return save_status(url, key, {"state": state, "message": msg, "due": len(checks), **info}, args.dry_run or args.posts)

    # 3. look the posts up
    if args.sample:
        with open(args.sample, encoding="utf-8") as f:
            items = json.load(f)
    else:
        items = run_actor(cfg, [c["post"]["live_url"] for c in run], os.environ["APIFY_TOKEN"])
    by_id = {}
    for it in items:
        r = norm_result(it)
        if r["url"]:
            by_id[post_id(r["url"])] = r
    rows, missing = [], []
    for c in run:
        p = c["post"]
        r = by_id.get(post_id(p["live_url"]))
        if not r:
            missing.append(p["live_url"])
            continue
        rows.append({"post_id": p["id"], "source": "public", "checkpoint": c["checkpoint"], "captured_at": now.isoformat(),
                     "reactions": r["reactions"], "comments": r["comments"], "reposts": r["reposts"], "top_comments": r["top_comments"]})
        print(f"   {c['checkpoint']:>3}  {r['reactions']:>5} reactions {r['comments']:>4} comments {r['reposts']:>4} reposts  {p['live_url'][:70]}")
    if missing:
        print(f"No result for {len(missing)} link(s); they'll be tried again tomorrow: {missing}")
        if not msg:
            state, msg = "partial", f"{len(missing)} link(s) couldn't be read. Check that the live link opens the post itself."
    if not (args.dry_run or args.posts):
        sb_upsert(url, key, "post_metrics", rows, "post_id,source,checkpoint")
    save_status(url, key, {"state": state, "message": msg or f"Checked {len(rows)} post(s).", "due": len(checks), "checked": len(rows), **info},
                args.dry_run or args.posts)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code} from {e.url.split('?')[0]}: {e.read()[:500]!r}", file=sys.stderr)
        sys.exit(1)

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

It also handles scheduled posts. On a post's post date it switches the post
from Scheduled to Live, and if a live post still has no live link it queues one
reminder email that morning and one more two days later (sent from the same
Gmail as the approval emails), so the link gets added and tracking can start.

Comments found by the checks are saved for the app's "waiting for a reply"
lists. New ones are emailed to the exec (and/or Dave, per Settings) so they
can reply on LinkedIn; a comment the exec has already replied to is marked
as replied by itself.

Environment variables (GitHub secrets, the same ones the finder uses):
  APIFY_TOKEN, SUPABASE_URL, SUPABASE_SERVICE_KEY

Local test without any accounts:
  python finder/metrics.py --sample finder/sample_metrics.json --dry-run
"""
import argparse, hashlib, json, os, re, sys, urllib.parse, urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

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
        "app_url": "https://macgyver-dave.github.io/content-desk/",
        "link_reminder_days": [0, 2],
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


def sb_patch(url, key, path, body):
    return http("PATCH", url.rstrip("/") + "/rest/v1/" + path, body, sb_headers(key, {"Prefer": "return=representation"})) or []


def sb_insert(url, key, table, rows):
    http("POST", f"{url.rstrip('/')}/rest/v1/{table}", rows, sb_headers(key, {"Prefer": "return=minimal"}))


def sb_upsert(url, key, table, rows, conflict):
    if not rows:
        return
    endpoint = f"{url.rstrip('/')}/rest/v1/{table}?on_conflict={conflict}"
    http("POST", endpoint, rows, sb_headers(key, {"Prefer": "resolution=merge-duplicates,return=minimal"}))


def get_settings(url, key):
    rows = sb_get(url, key, "app_settings?select=key,value&key=in.(metrics_paused,metrics_limit_usd,feedback_email,link_reminder_email,comment_alerts)") or []
    return {r["key"]: r["value"] for r in rows}


def save_status(url, key, status, dry):
    status["checked_at"] = datetime.now(timezone.utc).isoformat()
    print("Status:", json.dumps(status))
    if dry:
        return
    sb_upsert(url, key, "app_settings",
              [{"key": "metrics_status", "value": status, "updated_at": status["checked_at"], "updated_by": "engagement checker"}], "key")


# ---------------------------------------------------------------- scheduled posts
NAMES = {"chris": "Chris", "nick": "Nick"}


def fmt_day(d):
    d = to_date(d)
    return d.strftime("%a %b %-d") if d else ""


def go_live(url, key, today):
    """Scheduled posts whose post date has come (in the last 2 weeks) are live now."""
    # only recent posts, so older tracker history marked "Posted/Scheduled" is left as it is
    since = (today - timedelta(days=14)).isoformat()
    cand = sb_get(url, key, f"posts?select=*&status=eq.scheduled&posted_date=lte.{today.isoformat()}&posted_date=gte.{since}") or []
    rows = []
    for p in cand:
        # a post with a time today is switched by the database at that minute (update_15), not here
        if p.get("posted_time") and p.get("posted_date") == today.isoformat():
            continue
        rows += sb_patch(url, key, f"posts?id=eq.{p['id']}&status=eq.scheduled", {"status": "live"}) or []
    for r in rows:
        print(f"   Now live: {NAMES.get(r.get('exec'), r.get('exec'))} {r.get('posted_date')} {r.get('topic') or ''}")
    return len(rows)


def title_of(p):
    if p.get("kind") == "response":
        t = f"Response to {p['source_author']}" if p.get("source_author") else (p.get("topic") or "Response")
    else:
        t = p.get("topic") or "Untitled original post"
    return (f"Week {p['week']}: " if p.get("week") else "") + t


def link_reminders(url, key, cfg, settings, today):
    """Email a reminder for live posts that still have no live link: on the post date, then once more later."""
    first, again = cfg["link_reminder_days"][0], cfg["link_reminder_days"][-1]
    since = (today - timedelta(days=7)).isoformat()
    posts = sb_get(url, key, "posts?select=*"
                   f"&status=eq.live&live_url=is.null&posted_date=gte.{since}&posted_date=lte.{today.isoformat()}&order=posted_date") or []
    due = []
    for p in posts:
        age, n = (today - to_date(p["posted_date"])).days, p.get("link_reminders") or 0
        if age == 0 and p.get("posted_time"):
            continue  # the database emails at the scheduled minute instead
        if (n == 0 and age >= first) or (n == 1 and age >= again):
            due.append(p)
    if not due:
        return 0
    to = settings.get("link_reminder_email") or settings.get("feedback_email")
    if not to:
        admins = sb_get(url, key, "members?select=email&role=eq.admin&limit=1") or []
        to = admins[0]["email"] if admins else None
    if not to:
        print("No one to send the live-link reminder to (no admin on the team list).")
        return 0
    base = cfg["app_url"].rstrip("/") + "/"
    lines = []
    for p in due:
        when = "goes out today" if p["posted_date"] == today.isoformat() else f"went out {fmt_day(p['posted_date'])}"
        lines.append(f"• {NAMES.get(p['exec'], p['exec'])}: {title_of(p)} ({when})\n   {base}#post-{p['id']}")
    n = len(due)
    body = (f"{'This post is' if n == 1 else 'These posts are'} live on LinkedIn (or going out later today) "
            f"and still {'needs its' if n == 1 else 'need their'} live link in the content desk:\n\n" + "\n\n".join(lines) +
            "\n\nOnce it's up, open the post on LinkedIn, copy its link (the ••• menu > Copy link to post), "
            "and paste it into Live post link. Reactions and comments are checked from the next morning, "
            "and pasting the link also offers to send the team heads-up.")
    subject = f"Add the live link: {n} post{'s' if n != 1 else ''} went live" if n > 1 else f"Add the live link: {title_of(due[0])}"
    sb_insert(url, key, "email_outbox", [{"post_id": due[0]["id"], "post_ids": [p["id"] for p in due], "kind": "link_reminder",
                                          "to_email": to, "subject": subject, "body": body, "created_by": "engagement checker"}])
    now = datetime.now(timezone.utc).isoformat()
    for p in due:
        sb_patch(url, key, f"posts?id=eq.{p['id']}", {"link_reminders": (p.get("link_reminders") or 0) + 1, "link_reminded_at": now})
    print(f"Queued a live-link reminder to {to} for {n} post(s).")
    return n


# ---------------------------------------------------------------- comments
EXEC_NAMES = {"chris": "Chris Murphy", "nick": "Nick Misner"}


def same_person(name, exec_key):
    n = re.sub(r"\s+", " ", (name or "").lower()).strip()
    full = EXEC_NAMES.get(exec_key, "").lower()
    return bool(n) and (n == full or n.startswith(full))


def comment_rows(post, tops):
    rows = []
    for c in tops:
        if same_person(c.get("author"), post.get("exec")):
            continue   # the exec's own comment or reply
        key = hashlib.sha1(f"{(c.get('author') or '').strip().lower()}|{c['text'].strip()[:300]}".encode()).hexdigest()[:20]
        rows.append({"post_id": post["id"], "comment_key": key, "author": c.get("author"), "author_url": c.get("author_url"),
                     "text": c["text"], "commented_at": str(c.get("date") or "")[:40] or None, "likes": c.get("likes") or 0,
                     "reply_count": c.get("reply_count") or 0,
                     "exec_replied": any(same_person(a, post.get("exec")) for a in c.get("reply_authors") or [])})
    return rows


def save_comments(url, key, rows):
    if not rows:
        return
    # exec_replied only ever goes from false to true, so leave it out of rows where it's false
    yes = [r for r in rows if r["exec_replied"]]
    no = [{k: v for k, v in r.items() if k != "exec_replied"} for r in rows if not r["exec_replied"]]
    sb_upsert(url, key, "li_comments", yes, "post_id,comment_key")
    sb_upsert(url, key, "li_comments", no, "post_id,comment_key")
    sb_patch(url, key, "li_comments?exec_replied=eq.true&status=eq.new",
             {"status": "replied", "handled_by": "seen on LinkedIn", "handled_at": datetime.now(timezone.utc).isoformat()})


def comment_alerts(url, key, cfg, settings):
    """Email new comments that still need a reply: to the exec, Dave, or both (Settings)."""
    mode = settings.get("comment_alerts") or "both"
    if mode == "off":
        return 0
    new = sb_get(url, key, "li_comments?select=id,author,text,likes,post_id,posts(exec,kind,week,topic,source_author,live_url)"
                 "&status=eq.new&exec_replied=eq.false&emailed_at=is.null&order=first_seen_at") or []
    if not new:
        return 0
    dave = settings.get("link_reminder_email") or settings.get("feedback_email")
    if not dave:
        admins = sb_get(url, key, "members?select=email&role=eq.admin&limit=1") or []
        dave = admins[0]["email"] if admins else None
    base = cfg["app_url"].rstrip("/") + "/"
    sent = 0
    for x in ("chris", "nick"):
        mine = [c for c in new if (c.get("posts") or {}).get("exec") == x]
        if not mine:
            continue
        to = []
        if mode in ("exec", "both"):
            to += [(m["email"], m.get("name")) for m in (sb_get(url, key, f"members?select=email,name&role=eq.approver&exec=eq.{x}") or [])]
        if mode in ("me", "both") and dave and dave.lower() not in [t[0].lower() for t in to]:
            to.append((dave, None))
        if not to:
            continue
        by_post = {}
        for c in mine:
            by_post.setdefault(c["post_id"], []).append(c)
        parts = []
        for pid, cs in by_post.items():
            p = cs[0]["posts"]
            lines = [f"{title_of(p)}", f"Reply on LinkedIn: {p.get('live_url') or base + '#post-' + str(pid)}"]
            for c in cs:
                txt = re.sub(r"\s+", " ", c.get("text") or "").strip()
                lines.append(f"  • {c.get('author') or 'Someone'}: \"{txt[:280]}{'…' if len(txt) > 280 else ''}\"")
            parts.append("\n".join(lines))
        n = len(mine)
        first = NAMES[x]
        body = (f"Hi {first},\n\n{n} new comment{'s' if n != 1 else ''} on your LinkedIn post{'s' if len(by_post) > 1 else ''}. "
                "A short reply from you keeps the conversation going and usually helps the post reach more people.\n\n"
                + "\n\n".join(parts) +
                f"\n\nWhen you've replied, you can mark it done in the content desk (replies LinkedIn shows us get marked by themselves):\n{base}#perf-comments")
        subject = f"{n} new comment{'s' if n != 1 else ''} on your LinkedIn post{'s' if len(by_post) > 1 else ''}"
        sb_insert(url, key, "email_outbox", [{"post_id": mine[0]["post_id"], "post_ids": list(by_post), "kind": "comment_alert",
                                              "to_email": em, "to_name": nm, "subject": subject if em != dave else f"{first}: {subject}",
                                              "body": body,
                                              "created_by": "engagement checker"} for em, nm in to])
        ids = ",".join(str(c["id"]) for c in mine)
        sb_patch(url, key, f"li_comments?id=in.({ids})", {"emailed_at": datetime.now(timezone.utc).isoformat()})
        print(f"Queued a comment alert for {first} ({n} comment(s)) to {', '.join(t[0] for t in to)}.")
        sent += n
    return sent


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
    replies = c.get("replies") if isinstance(c.get("replies"), list) else []
    reply_authors = []
    for r in replies:
        if isinstance(r, dict):
            ra = r.get("author") if isinstance(r.get("author"), dict) else {}
            reply_authors.append(pick(ra, "name", "fullName") or pick(r, "authorName", "author_name") or (r.get("author") if isinstance(r.get("author"), str) else "") or "")
    return {"author": author,
            "author_url": pick(a, "url", "profileUrl", "linkedinUrl") or pick(c, "authorUrl", "author_url", "profileUrl"),
            "url": pick(c, "url", "commentUrl", "link"),
            "reply_count": num(pick(c, "replyCount", "repliesCount", "numReplies", default=len(replies))),
            "reply_authors": reply_authors,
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
def sync_comments(url, key, cfg, settings, today):
    """Save the comments from every recent check (including checks made before comment
    tracking was set up), then email the new ones. Safe to repeat: comments are stored once."""
    try:
        since = (today - timedelta(days=max(cfg["checkpoints_days"]) + cfg["grace_days"] + 7)).isoformat()
        ms = sb_get(url, key, f"post_metrics?select=post_id,top_comments,captured_at,posts(id,exec)&source=eq.public"
                              f"&captured_at=gte.{since}&order=captured_at") or []
        crow = []
        for m in ms:
            if m.get("posts") and isinstance(m.get("top_comments"), list):
                crow += comment_rows(m["posts"], [c for c in m["top_comments"] if isinstance(c, dict) and c.get("text")])
        uniq = {(r["post_id"], r["comment_key"]): r for r in crow}   # latest check wins
        save_comments(url, key, list(uniq.values()))
        if uniq:
            print(f"{len(uniq)} comment(s) from recent checks saved.")
        return comment_alerts(url, key, cfg, settings)
    except urllib.error.HTTPError as e:
        body = e.read()[:300]
        print(f"Couldn't save comments or send comment alerts: HTTP {e.code} {body!r}")
        if b"li_comments" in body:
            print("Run update_13.sql in Supabase.")
        return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", help="read Apify results from a JSON file instead of calling Apify")
    ap.add_argument("--posts", help="read posts from a JSON file instead of Supabase (for testing)")
    ap.add_argument("--used", type=float, help="pretend this much Apify credit is used (for testing)")
    ap.add_argument("--dry-run", action="store_true", help="print what would be saved; don't write to Supabase")
    args = ap.parse_args()
    cfg = load_config()
    now = datetime.now(timezone.utc)
    today = datetime.now(ZoneInfo("America/New_York")).date()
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
        if not args.dry_run:
            notes = []
            try:
                went = go_live(url, key, today)
                if went:
                    notes.append(f"{went} scheduled post(s) switched to Live")
            except urllib.error.HTTPError as e:
                print(f"Couldn't switch scheduled posts to Live: HTTP {e.code} {e.read()[:300]!r}")
            try:
                sent = link_reminders(url, key, cfg, settings, today)
                if sent:
                    notes.append(f"live-link reminder sent for {sent} post(s)")
            except urllib.error.HTTPError as e:
                msg = e.read()[:300]
                print(f"Couldn't queue the live-link reminder: HTTP {e.code} {msg!r}")
                if b"link_reminder" in msg:
                    print("Run update_11.sql in Supabase.")
            except Exception as e:  # never let a reminder problem stop the checks
                print(f"Couldn't queue the live-link reminder: {e}")
            if notes:
                print("; ".join(notes))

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
        if not (args.dry_run or args.posts):
            sync_comments(url, key, cfg, settings, today)
        return save_status(url, key, {"state": state, "message": msg, "due": len(checks), **info}, args.dry_run or args.posts)

    # 3. look the posts up
    if args.sample:
        with open(args.sample, encoding="utf-8") as f:
            items = json.load(f)
    else:
        items = run_actor(cfg, [c["post"]["live_url"] for c in run], os.environ["APIFY_TOKEN"])
    # LinkedIn gives a post two ID numbers (activity and share), so a result may come back
    # under a different link than the one in the app. Match by ID, then by the link we sent,
    # then by order when every link got exactly one result.
    results = [(it, norm_result(it)) for it in items]
    by_id, by_input = {}, {}
    for it, r in results:
        if r["url"]:
            by_id[post_id(r["url"])] = r
        for k in ("input", "inputUrl", "postUrlInput", "query"):
            if isinstance(it.get(k), str):
                by_input[it[k].strip()] = r
    in_order = len(results) == len(run)
    rows, missing = [], []
    for i, c in enumerate(run):
        p = c["post"]
        r = by_id.get(post_id(p["live_url"])) or by_input.get(p["live_url"].strip()) or (results[i][1] if in_order else None)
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
    alerted = 0
    if not (args.dry_run or args.posts):
        sb_upsert(url, key, "post_metrics", rows, "post_id,source,checkpoint")
        alerted = sync_comments(url, key, cfg, settings, today)
    elif args.dry_run or args.posts:
        for c in run:
            r = next((m for m in rows if m["post_id"] == c["post"]["id"]), None)
            if r:
                for cr in comment_rows(c["post"], r["top_comments"]):
                    print(f"   comment by {cr['author']}: {cr['text'][:60]!r} exec replied: {cr['exec_replied']}")
    if alerted and not msg:
        msg = f"Checked {len(rows)} post(s); emailed {alerted} new comment(s)."
    save_status(url, key, {"state": state, "message": msg or f"Checked {len(rows)} post(s).", "due": len(checks), "checked": len(rows), **info},
                args.dry_run or args.posts)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code} from {e.url.split('?')[0]}: {e.read()[:500]!r}", file=sys.stderr)
        sys.exit(1)

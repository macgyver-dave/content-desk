"""
Security news collector for the Cybrary content desk.

Every couple of hours it reads the news feeds of the sources listed in the app
(Settings > News sources, or finder/news_sources.json until you change them there),
tags each story with the same topics the LinkedIn finder uses, and saves the
last 10 days of stories to the app's news_items table.

You can give a source as its normal web address; the script finds the site's
news feed itself.

Environment variables (the same GitHub secrets as the finder):
  SUPABASE_URL, SUPABASE_SERVICE_KEY

Check which sources work, without saving anything:
  python finder/news.py --dry-run
"""
import argparse, hashlib, html, json, os, re, sys, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

HERE = os.path.dirname(os.path.abspath(__file__))
UA = "Mozilla/5.0 (compatible; CybraryContentDesk/1.0; +https://github.com)"
MAX_BYTES = 3_000_000
KEEP_DAYS = 10          # stories older than this aren't added
DELETE_AFTER_DAYS = 21  # stories older than this are removed
PER_SOURCE = 30
ATOM = "{http://www.w3.org/2005/Atom}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"

# ---------------------------------------------------------------- fetching
def get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, text/html;q=0.8, */*;q=0.5"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(MAX_BYTES + 1)[:MAX_BYTES]
        enc = r.headers.get_content_charset() or "utf-8"
        return r.geturl(), data.decode(enc, errors="replace")


def looks_like_feed(text):
    head = text.lstrip("﻿ \r\n\t")[:600].lower()
    return head.startswith("<?xml") and ("<rss" in head or "<feed" in head or "<rdf" in head) or head.startswith("<rss") or head.startswith("<feed")


def discover(page_url, text):
    links = []
    for tag in re.findall(r"<link\b[^>]*>", text[:400_000], flags=re.I):
        if re.search(r"""rel=["']?alternate""", tag, re.I) and re.search(r"application/(rss|atom)\+xml", tag, re.I):
            m = re.search(r"""href=["']([^"']+)["']""", tag, re.I)
            if m and "comments" not in m[1].lower():
                links.append(urllib.parse.urljoin(page_url, html.unescape(m[1])))
    return links


def find_feed(url, fetch=get):
    """Returns (feed_url, feed_text). Accepts a feed URL or a normal page."""
    final, text = fetch(url)
    if looks_like_feed(text):
        return final, text
    tried = set()
    candidates = discover(final, text)
    base = final if final.endswith("/") else final + "/"
    candidates += [base + "feed/", urllib.parse.urljoin(base, "/feed/"), urllib.parse.urljoin(base, "/rss.xml"), urllib.parse.urljoin(base, "/feed.xml")]
    for c in candidates:
        if c in tried:
            continue
        tried.add(c)
        try:
            f_final, f_text = fetch(c)
            if looks_like_feed(f_text):
                return f_final, f_text
        except Exception:
            pass
    raise ValueError("no news feed found on that page")


# ---------------------------------------------------------------- parsing
def clean(s, limit=None):
    s = re.sub(r"<(script|style)\b.*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(re.sub(r"\s+", " ", s)).strip()
    if limit and len(s) > limit:
        s = s[:limit].rsplit(" ", 1)[0] + "…"
    return s


def when(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def canonical(link):
    p = urllib.parse.urlsplit(link.strip())
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if not k.lower().startswith(("utm_", "mc_", "fbclid", "gclid"))]
    return urllib.parse.urlunsplit((p.scheme, p.netloc.lower(), p.path, urllib.parse.urlencode(q), ""))


def parse(text):
    # drop any DOCTYPE so no entity tricks can run; feeds don't need one
    text = re.sub(r"<!DOCTYPE[^>\[]*(\[.*?\])?\s*>", "", text, flags=re.S | re.I)
    root = ET.fromstring(text.encode("utf-8"))
    out = []
    for it in root.iter("item"):
        out.append({"title": it.findtext("title"), "link": it.findtext("link") or it.findtext("guid"),
                    "summary": it.findtext("description") or it.findtext(CONTENT) or "",
                    "date": it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date")})
    for it in root.iter(ATOM + "entry"):
        link = None
        for l in it.findall(ATOM + "link"):
            if l.get("rel", "alternate") == "alternate":
                link = l.get("href"); break
        out.append({"title": it.findtext(ATOM + "title"), "link": link,
                    "summary": it.findtext(ATOM + "summary") or it.findtext(ATOM + "content") or "",
                    "date": it.findtext(ATOM + "published") or it.findtext(ATOM + "updated")})
    return out


# ---------------------------------------------------------------- topics
def topic_map():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    merged = {}
    for ec in cfg["execs"].values():
        for name, terms in ec["topics"].items():
            merged.setdefault(name, set()).update(terms)
    return {k: sorted(v) for k, v in merged.items()}


def tag(text, topics):
    t = " " + text.lower() + " "
    hit = lambda term: re.search(r"(?<![a-z0-9])" + re.escape(term.strip()), t) is not None
    return [name for name, terms in topics.items() if any(hit(x) for x in terms)]


def collect(source, topics, now, fetch=get):
    feed_url, text = find_feed(source["url"], fetch)
    rows = []
    for it in parse(text):
        title, link = clean(it["title"]), (it["link"] or "").strip()
        if not title or not link.startswith(("http://", "https://")):
            continue
        d = when(it["date"]) or now
        if d < now - timedelta(days=KEEP_DAYS):
            continue
        summary = clean(it["summary"], 400)
        tps = tag(title + " " + summary, topics)
        url = canonical(link)
        rows.append({"id": hashlib.sha1(url.encode()).hexdigest()[:20], "source": source.get("name") or urllib.parse.urlsplit(source["url"]).netloc,
                     "title": title[:300], "url": url, "summary": summary, "published_at": min(d, now).isoformat(),
                     "topics": tps, "score": len(tps)})
        if len(rows) >= PER_SOURCE:
            break
    return feed_url, rows


# ---------------------------------------------------------------- Supabase
def sb(method, path, body=None):
    base = os.environ["SUPABASE_URL"].strip().rstrip("/").removesuffix("/rest/v1")
    key = os.environ["SUPABASE_SERVICE_KEY"].strip()
    headers = {"apikey": key, "Content-Type": "application/json", "Prefer": "resolution=ignore-duplicates,return=minimal"}
    if not key.startswith("sb_"):
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def load_sources(use_db):
    if use_db:
        try:
            rows = sb("GET", "/rest/v1/app_settings?select=value&key=eq.news_sources")
            if rows and isinstance(rows[0]["value"], list) and rows[0]["value"]:
                return rows[0]["value"]
        except Exception as e:
            print(f"(Couldn't read sources from the app, using the default list: {e})")
    with open(os.path.join(HERE, "news_sources.json"), encoding="utf-8") as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--sample-dir", help="read feeds from local files named after each source's domain (for testing)")
    args = ap.parse_args()
    now = datetime.now(timezone.utc)
    topics = topic_map()
    fetch = get
    if args.sample_dir:
        def fetch(url, timeout=0):
            name = re.sub(r"[^a-z0-9]+", "_", url.lower().split("://", 1)[-1]).strip("_")
            path = os.path.join(args.sample_dir, name + ".xml")
            if not os.path.exists(path):
                path = os.path.join(args.sample_dir, name + ".html")
            if not os.path.exists(path):
                raise FileNotFoundError(url)
            return url, open(path, encoding="utf-8").read()
    sources = load_sources(use_db=not (args.dry_run or args.sample_dir))
    total, ok = 0, 0
    for src in sources:
        try:
            feed_url, rows = collect(src, topics, now, fetch)
            ok += 1
            tagged = sum(1 for r in rows if r["topics"])
            print(f"ok   {src.get('name') or src['url']}: {len(rows)} recent stories ({tagged} on our topics)  [{feed_url}]")
            if rows and not args.dry_run:
                sb("POST", "/rest/v1/news_items?on_conflict=id", rows)
            total += len(rows)
        except Exception as e:
            print(f"FAIL {src.get('name') or src['url']}: {e}")
    if not args.dry_run:
        cutoff = (now - timedelta(days=DELETE_AFTER_DAYS)).isoformat()
        sb("DELETE", "/rest/v1/news_items?published_at=lt." + urllib.parse.quote(cutoff))
    print(f"Done: {ok} of {len(sources)} sources read, {total} stories {'found (dry run)' if args.dry_run else 'saved'}.")
    if sources and ok == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()

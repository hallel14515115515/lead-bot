#!/usr/bin/env python3
"""
Lead Finder Bot - מחפש אנשים שצריכים אתר.

Searches public sources (Reddit, Hacker News, Freelancer.com, Mastodon,
Bluesky, any RSS feed) for posts by people looking for someone to build a
website, scores them, and saves the results to docs/leads.json (shown by
docs/index.html on GitHub Pages). Optionally sends new leads to Telegram.

Only the Python standard library is used - no pip install needed.
"""

import base64
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "config.json")
LEADS_PATH = os.path.join(ROOT, "docs", "leads.json")
SEEN_PATH = os.path.join(ROOT, "data", "seen.json")
STATE_PATH = os.path.join(ROOT, "data", "state.json")

# A business whose only "website" is one of these is treated as having no site.
NOT_A_REAL_SITE = ("facebook.com", "fb.com", "fb.me", "instagram.com", "linktr.ee",
                   "wa.me", "whatsapp.com", "business.site", "tiktok.com", "linkedin.com",
                   "yelp.", "tripadvisor.", "easy.co.il", "b144.co.il", "d.co.il",
                   "google.com", "goo.gl", "g.page", "booking.com", "wolt.com", "10bis.co.il")


def has_real_site(url):
    return bool(url) and not any(d in url.lower() for d in NOT_A_REAL_SITE)

USER_AGENT = "python:lead-finder-bot:v1.0 (personal lead search)"
NOW = time.time()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def log(*args):
    print(*args, file=sys.stderr, flush=True)


def http(url, data=None, headers=None, timeout=25):
    """GET (or POST when data is given) and return parsed JSON or raw text."""
    h = {"User-Agent": USER_AGENT, "Accept": "application/json, */*"}
    if headers:
        h.update(headers)
    if isinstance(data, dict):
        data = json.dumps(data).encode()
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {detail}") from None
    try:
        return json.loads(body)
    except ValueError:
        return body


def clean(text):
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def to_ts(value):
    """Accept unix seconds or ISO date strings."""
    if value is None:
        return NOW
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    from email.utils import parsedate_to_datetime  # RSS dates
    try:
        return parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError):
        return NOW


def lead(source, url, title, text, author="", created=None, extra=""):
    return {
        "source": source,
        "url": url,
        "title": clean(title)[:300],
        "text": clean(text)[:1500],
        "author": author or "",
        "created": to_ts(created),
        "extra": extra,
    }


# --------------------------------------------------------------------------- #
# sources
# --------------------------------------------------------------------------- #
def src_reddit(cfg):
    """Uses OAuth if REDDIT_CLIENT_ID/SECRET are set (much more reliable on
    GitHub Actions); otherwise tries the public JSON endpoints."""
    cid, secret = os.getenv("REDDIT_CLIENT_ID"), os.getenv("REDDIT_CLIENT_SECRET")
    base, headers = "https://www.reddit.com", {}
    if cid and secret:
        auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
        tok = http(
            "https://www.reddit.com/api/v1/access_token",
            data=b"grant_type=client_credentials",
            headers={"Authorization": f"Basic {auth}",
                     "Content-Type": "application/x-www-form-urlencoded"},
        )
        headers = {"Authorization": f"Bearer {tok['access_token']}"}
        base = "https://oauth.reddit.com"
    out = []
    for sub in cfg["subreddits"]:
        try:
            data = http(f"{base}/r/{sub}/new.json?limit=100&raw_json=1", headers=headers)
            for child in data["data"]["children"]:
                p = child["data"]
                out.append(lead(
                    "Reddit", "https://www.reddit.com" + p["permalink"],
                    p.get("title", ""), p.get("selftext", ""),
                    "u/" + p.get("author", ""), p.get("created_utc"),
                    f"r/{sub}" + (f" · {p['link_flair_text']}" if p.get("link_flair_text") else ""),
                ))
        except Exception as e:  # keep going with other subreddits
            log(f"  reddit r/{sub}: {str(e)[:120]}")
            if "403" in str(e) and not headers:
                log("  reddit: blocked without a key - add REDDIT_CLIENT_ID/SECRET (see README)")
                break
        time.sleep(1.2)  # be polite / stay under rate limits
    return out


def src_hackernews(cfg, since):
    out = []
    for q in cfg["queries"]:
        url = ("https://hn.algolia.com/api/v1/search_by_date?"
               + urllib.parse.urlencode({"query": q, "tags": "(story,comment)",
                                         "numericFilters": f"created_at_i>{int(since)}",
                                         "hitsPerPage": 50}))
        for h in http(url).get("hits", []):
            out.append(lead(
                "Hacker News", f"https://news.ycombinator.com/item?id={h['objectID']}",
                h.get("title") or h.get("story_title") or "",
                h.get("story_text") or h.get("comment_text") or "",
                h.get("author", ""), h.get("created_at_i"),
            ))
    return out


def src_freelancer(cfg):
    """Freelancer.com public projects API - every result is a real job post."""
    out = []
    for q in cfg["queries"]:
        url = ("https://www.freelancer.com/api/projects/0.1/projects/active/?"
               + urllib.parse.urlencode({"query": q, "limit": 50, "full_description": "true",
                                         "sort_field": "time_updated"}))
        data = http(url)
        for p in data.get("result", {}).get("projects", []):
            budget = p.get("budget") or {}
            cur = (p.get("currency") or {}).get("code", "")
            money = f"{budget.get('minimum', '?')}-{budget.get('maximum', '?')} {cur}".strip()
            item = lead(
                "Freelancer.com", f"https://www.freelancer.com/projects/{p.get('seo_url', p['id'])}",
                p.get("title", ""), p.get("description") or p.get("preview_description", ""),
                "", p.get("time_submitted"), f"תקציב: {money}",
            )
            item["is_job_board"] = True
            out.append(item)
    return out


def src_mastodon(cfg):
    out = []
    for inst in cfg["instances"]:
        for tag in cfg["hashtags"]:
            try:
                for s in http(f"https://{inst}/api/v1/timelines/tag/{tag}?limit=40"):
                    out.append(lead(
                        "Mastodon", s.get("url") or s.get("uri"), "", s.get("content", ""),
                        "@" + s.get("account", {}).get("acct", ""), s.get("created_at"),
                        f"#{tag}",
                    ))
            except Exception as e:
                log(f"  mastodon {inst} #{tag}: {e}")
    return out


def src_bluesky(cfg):
    """Bluesky search needs a login: set BSKY_HANDLE + BSKY_APP_PASSWORD."""
    handle, pw = os.getenv("BSKY_HANDLE"), os.getenv("BSKY_APP_PASSWORD")
    if not (handle and pw):
        log("  bluesky: skipped (no BSKY_HANDLE / BSKY_APP_PASSWORD secret)")
        return []
    sess = http("https://bsky.social/xrpc/com.atproto.server.createSession",
                data={"identifier": handle, "password": pw})
    headers = {"Authorization": f"Bearer {sess['accessJwt']}"}
    out = []
    for q in cfg["queries"]:
        url = ("https://bsky.social/xrpc/app.bsky.feed.searchPosts?"
               + urllib.parse.urlencode({"q": q, "limit": 50, "sort": "latest"}))
        for p in http(url, headers=headers).get("posts", []):
            author = p.get("author", {}).get("handle", "")
            rkey = p.get("uri", "").rsplit("/", 1)[-1]
            out.append(lead(
                "Bluesky", f"https://bsky.app/profile/{author}/post/{rkey}", "",
                p.get("record", {}).get("text", ""), "@" + author,
                p.get("record", {}).get("createdAt"),
            ))
    return out


def src_rss(cfg):
    """Any RSS/Atom feed - e.g. Google Alerts feeds (see README)."""
    out = []
    for feed in cfg["feeds"]:
        try:
            raw = http(feed, headers={"Accept": "application/rss+xml, application/atom+xml, */*"})
            root = ET.fromstring(raw if isinstance(raw, str) else json.dumps(raw))
            ns = {"a": "http://www.w3.org/2005/Atom"}
            for it in root.iter("item"):
                out.append(lead("RSS", it.findtext("link", ""), it.findtext("title", ""),
                                it.findtext("description", ""), "", it.findtext("pubDate"),
                                urllib.parse.urlparse(feed).netloc))
            for it in root.findall("a:entry", ns):
                link = it.find("a:link", ns)
                href = link.get("href") if link is not None else ""
                # Google Alerts wraps links: https://www.google.com/url?...&url=REAL
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                href = qs.get("url", [href])[0]
                out.append(lead("RSS", href, it.findtext("a:title", "", ns),
                                it.findtext("a:content", "", ns), "",
                                it.findtext("a:published", None, ns) or it.findtext("a:updated", None, ns),
                                urllib.parse.urlparse(feed).netloc))
        except Exception as e:
            log(f"  rss {feed}: {e}")
    return out


# --------------------------------------------------------------------------- #
# businesses without a website
# --------------------------------------------------------------------------- #
def rotate(items, state, key, n):
    """Take the next n items, continuing where the previous run stopped, so
    every city/business type gets covered over a few runs without burning
    the whole API quota at once."""
    if not items:
        return []
    i = state.get(key, 0) % len(items)
    n = min(n, len(items))
    state[key] = (i + n) % len(items)
    return [items[(i + k) % len(items)] for k in range(n)]


def business_lead(source, name, btype, city, address, phone, site, url,
                  rating=None, reviews=0):
    s = 5
    s += min(int(reviews or 0) // 25, 5)     # more reviews = established business
    s += 2 if phone else 0
    s += 1 if rating and rating >= 4.5 else 0
    s += 1 if site else 0                    # has only Facebook/Instagram: already wants to be online
    parts = [btype, address or city]
    if rating:
        parts.append(f"⭐ {rating} ({reviews} ביקורות)")
    if phone:
        parts.append(f"📞 \u2066{phone}\u2069")  # keep LTR inside Hebrew text
    item = lead(source, url, name, " · ".join(p for p in parts if p), "", NOW,
                f"יש רק: {urllib.parse.urlparse(site).netloc or site}" if site else "אין אתר")
    item.update(kind="business", phone=phone or "", prescored=True, score=s,
                categories=["עסק בלי אתר", btype], matched=[])
    return item


GOOGLE_FIELDS = ",".join("places." + f for f in (
    "id", "displayName", "formattedAddress", "nationalPhoneNumber", "websiteUri",
    "googleMapsUri", "rating", "userRatingCount", "businessStatus"))


def src_google_places(cfg, state):
    """Google Maps (Places API, New). Needs a GOOGLE_MAPS_API_KEY secret."""
    key = os.getenv("GOOGLE_MAPS_API_KEY")
    if not key:
        log("  google_places: skipped (no GOOGLE_MAPS_API_KEY secret)")
        return []
    combos = [(t, c) for c in cfg["locations"] for t in cfg["types"]]
    out = []
    for btype, city in rotate(combos, state, "google_index", cfg.get("queries_per_run", 4)):
        body = {"textQuery": f"{btype} {city}", "languageCode": cfg.get("language", "he"),
                "pageSize": 20}
        if cfg.get("region"):
            body["regionCode"] = cfg["region"]
        try:
            data = http("https://places.googleapis.com/v1/places:searchText", data=body,
                        headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": GOOGLE_FIELDS})
        except Exception as e:
            log(f"  google '{btype} {city}': {e}")
            continue
        for p in data.get("places", []):
            site = p.get("websiteUri", "")
            phone = p.get("nationalPhoneNumber", "")
            reviews = p.get("userRatingCount", 0)
            if (p.get("businessStatus", "OPERATIONAL") != "OPERATIONAL" or has_real_site(site)
                    or (cfg.get("require_phone", True) and not phone)
                    or reviews < cfg.get("min_reviews", 0)):
                continue
            out.append(business_lead(
                "Google Maps", p.get("displayName", {}).get("text", ""), btype, city,
                p.get("formattedAddress", ""), phone, site,
                p.get("googleMapsUri") or f"https://www.google.com/maps/place/?q=place_id:{p['id']}",
                p.get("rating"), reviews))
        log(f"  google '{btype} {city}': {len(data.get('places', []))} places")
    return out


def src_apify(cfg, state):
    """Google Maps through Apify's "Google Maps Scraper" actor.
    Needs an APIFY_TOKEN secret. One actor run per bot run."""
    token = os.getenv("APIFY_TOKEN")
    if not token:
        log("  apify: skipped (no APIFY_TOKEN secret)")
        return []
    # Apify charges per scraped place, so don't run it on every bot run.
    every = cfg.get("run_every_hours", 24)
    last = state.get("apify_last_run", 0)
    if NOW - last < every * 3600 - 600:
        log(f"  apify: next search in {round((last + every * 3600 - NOW) / 3600, 1)}h "
            f"(run_every_hours={every})")
        return []
    state["apify_last_run"] = NOW
    combos = [(t, c) for c in cfg["locations"] for t in cfg["types"]]
    batch = rotate(combos, state, "apify_index", cfg.get("searches_per_run", 2))
    by_query = {f"{t} {c}": (t, c) for t, c in batch}
    actor = cfg.get("actor", "compass~crawler-google-places")
    body = {
        "searchStringsArray": list(by_query),
        "maxCrawledPlacesPerSearch": cfg.get("places_per_search", 20),
        "language": cfg.get("language", "iw"),
        "website": "withoutWebsite",   # let Apify skip places that have a website
        "skipClosedPlaces": True,
    }
    url = (f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items?"
           + urllib.parse.urlencode({"timeout": 280, "clean": "true"}))
    try:
        items = http(url, data=body, headers={"Authorization": f"Bearer {token}"}, timeout=300)
    except Exception as e:
        log(f"  apify: {e}")
        return []
    if not isinstance(items, list):
        log(f"  apify: unexpected answer: {str(items)[:200]}")
        return []
    out = []
    for p in items:
        site = p.get("website") or ""
        phone = p.get("phone") or p.get("phoneUnformatted") or ""
        reviews = p.get("reviewsCount") or 0
        if (p.get("permanentlyClosed") or p.get("temporarilyClosed") or has_real_site(site)
                or (cfg.get("require_phone", True) and not phone)
                or reviews < cfg.get("min_reviews", 0)):
            continue
        btype, city = by_query.get(p.get("searchString", ""), (p.get("categoryName", ""), ""))
        out.append(business_lead(
            "Google Maps", p.get("title", ""), btype or p.get("categoryName", ""),
            p.get("city") or city, p.get("address", ""), phone, site,
            p.get("url") or "https://www.google.com/maps/search/?" + urllib.parse.urlencode(
                {"api": 1, "query": f"{p.get('title', '')} {p.get('address', '')}"}),
            p.get("totalScore"), reviews))
    log(f"  apify {list(by_query)}: {len(items)} places, {len(out)} without a website")
    return out


OSM_TYPES = {  # OpenStreetMap tag -> Hebrew label
    "hairdresser": "מספרה", "beauty": "קוסמטיקה", "bakery": "מאפייה", "florist": "חנות פרחים",
    "clothes": "חנות בגדים", "shoes": "חנות נעליים", "jewelry": "תכשיטים", "optician": "אופטיקה",
    "car_repair": "מוסך", "car_wash": "שטיפת רכב", "restaurant": "מסעדה", "cafe": "בית קפה",
    "fast_food": "מזון מהיר", "bar": "בר", "pub": "פאב", "dentist": "רופא שיניים",
    "doctors": "מרפאה", "clinic": "מרפאה", "veterinary": "וטרינר", "pharmacy": "בית מרקחת",
    "driving_school": "בית ספר לנהיגה", "pet": "חנות חיות", "furniture": "רהיטים",
    "electronics": "אלקטרוניקה", "mobile_phone": "סלולר", "butcher": "קצביה",
    "convenience": "מכולת", "supermarket": "סופרמרקט", "tailor": "חייט", "laundry": "מכבסה",
    "dry_cleaning": "ניקוי יבש", "massage": "עיסוי", "tattoo": "קעקועים", "plumber": "שרברב",
    "electrician": "חשמלאי", "carpenter": "נגר", "photographer": "צלם", "lawyer": "עורך דין",
    "accountant": "רואה חשבון", "estate_agent": "תיווך", "insurance": "ביטוח",
    "fitness_centre": "חדר כושר", "kindergarten": "גן ילדים",
}
OSM_AMENITY = ("restaurant|cafe|bar|pub|fast_food|dentist|doctors|clinic|veterinary|"
               "pharmacy|car_repair|car_wash|driving_school|kindergarten")
NO_SITE = '[!"website"][!"contact:website"][!"url"]'


def src_osm(cfg, state):
    """OpenStreetMap via Overpass - free, no key. Less complete than Google:
    a business missing a website tag may still have one, so verify."""
    out = []
    for city in rotate(cfg["cities"], state, "osm_index", cfg.get("cities_per_run", 2)):
        q = (f'[out:json][timeout:120];area["name"="{city}"]["boundary"="administrative"]->.a;('
             f'nwr(area.a)["name"]["shop"]{NO_SITE};'
             f'nwr(area.a)["name"]["craft"]{NO_SITE};'
             f'nwr(area.a)["name"]["office"]{NO_SITE};'
             f'nwr(area.a)["name"]["healthcare"]{NO_SITE};'
             f'nwr(area.a)["name"]["leisure"="fitness_centre"]{NO_SITE};'
             f'nwr(area.a)["name"]["amenity"~"^({OSM_AMENITY})$"]{NO_SITE};'
             f');out center tags;')
        try:
            data = http(cfg.get("endpoint", "https://overpass-api.de/api/interpreter"),
                        data=urllib.parse.urlencode({"data": q}).encode(), timeout=150)
        except Exception as e:
            log(f"  osm {city}: {e}")
            continue
        n = 0
        for el in data.get("elements", []):
            t = el.get("tags", {})
            phone = t.get("phone") or t.get("contact:phone") or t.get("contact:mobile") or ""
            if cfg.get("require_phone", True) and not phone:
                continue
            raw = next((t[k] for k in ("shop", "craft", "office", "healthcare", "amenity", "leisure")
                        if k in t), "")
            name = t.get("name", "")
            addr = " ".join(x for x in (t.get("addr:street"), t.get("addr:housenumber"),
                                        t.get("addr:city") or city) if x)
            site = t.get("contact:facebook") or t.get("contact:instagram") or ""
            url = "https://www.google.com/maps/search/?" + urllib.parse.urlencode(
                {"api": 1, "query": f"{name} {city}"})
            out.append(business_lead("OpenStreetMap", name, OSM_TYPES.get(raw, raw), city,
                                     addr, phone.split(";")[0].strip(), site, url))
            n += 1
        log(f"  osm {city}: {len(data.get('elements', []))} without website tag, {n} kept")
        time.sleep(5)  # Overpass is a shared free service
    return out


# --------------------------------------------------------------------------- #
# scoring
# --------------------------------------------------------------------------- #
def score(item, cfg):
    """Return (score, matched_phrases, categories). Higher = more likely a
    real person who wants a website built."""
    text = f"{item['title']} \n {item['text']}".lower()
    title = item["title"].lower()

    for bad in cfg["exclude_phrases"]:
        if bad in title or (bad in text and not item.get("is_job_board")):
            return 0, [], []

    hits = [p for p in cfg["intent_phrases"] if p in text]
    site_hits = [w for w in cfg["website_terms"] if w in text]
    if not site_hits:
        return 0, [], []
    if not hits and not item.get("is_job_board"):
        return 0, [], []                         # nobody is actually asking for a website

    s = 2 * len(hits) + min(len(site_hits), 3)
    if any(p in title for p in hits):
        s += 2
    if item.get("is_job_board"):
        s += 3                                   # it's a paid job post by definition
    if re.search(r"[$€£₪]\s?\d|\d+\s?(usd|eur|ils|ש\"ח|שקל)", text):
        s += 2                                   # mentions a budget
    if "?" in item["title"]:
        s += 1                                   # asking a question / recommendation

    cats = [c for c, words in cfg["categories"].items() if any(w in text for w in words)]
    return s, hits + site_hits[:3], cats or ["כללי"]


# --------------------------------------------------------------------------- #
# telegram
# --------------------------------------------------------------------------- #
def notify_ntfy(new_leads):
    """Push notifications through ntfy (NTFY_TOPIC secret, optional NTFY_SERVER)."""
    topic = os.getenv("NTFY_TOPIC")
    if not (topic and new_leads):
        return
    server = (os.getenv("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    top = sorted(new_leads, key=lambda x: -x["score"])[:15]
    for l in top:
        icon = "🏪" if l.get("kind") == "business" else "🙋"
        body = {
            "topic": topic,
            "title": f"{icon} {(l['title'] or l['text'])[:80]}",
            "message": (f"⭐ {l['score']} · {l['source']} · {', '.join(l['categories'])}\n"
                        f"{l['text'][:250]}"),
            "click": l["url"],
            "priority": 4 if l["score"] >= 9 else 3,
            "tags": ["moneybag"] if l["score"] >= 9 else [],
        }
        if l.get("phone"):
            tel = "tel:" + re.sub(r"[^\d+]", "", l["phone"])
            body["actions"] = [{"action": "view", "label": "📞 התקשר", "url": tel}]
        try:
            http(server, data=body)       # JSON publish keeps Hebrew intact
            time.sleep(0.3)
        except Exception as e:
            log(f"  ntfy: {e}")
    if len(new_leads) > len(top):
        try:
            http(server, data={"topic": topic, "title": f"ועוד {len(new_leads) - len(top)} לידים",
                               "message": "כל הלידים בדף הלידים שלך", "priority": 2})
        except Exception as e:
            log(f"  ntfy: {e}")


def notify_telegram(new_leads):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (token and chat and new_leads):
        return
    for l in sorted(new_leads, key=lambda x: -x["score"])[:20]:
        msg = (f"🔎 <b>{html.escape(l['title'] or l['text'][:80])}</b>\n"
               f"⭐ {l['score']} · {html.escape(l['source'])} · {html.escape(', '.join(l['categories']))}\n"
               f"{html.escape(l['text'][:300])}\n"
               + (f"📞 {html.escape(l['phone'])}\n" if l.get("phone") else "")
               + l["url"])
        try:
            http(f"https://api.telegram.org/bot{token}/sendMessage",
                 data={"chat_id": chat, "text": msg, "parse_mode": "HTML",
                       "disable_web_page_preview": True})
            time.sleep(0.5)
        except Exception as e:
            log(f"  telegram: {e}")


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main():
    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        sys.exit("config.json is missing or invalid")
    since = NOW - cfg.get("max_age_days", 7) * 86400

    seen = set(load_json(SEEN_PATH, []))
    state = load_json(STATE_PATH, {})
    leads = load_json(LEADS_PATH, {"leads": []})["leads"]
    # Google's terms limit how long Places data may be kept: drop it after 30 days.
    leads = [l for l in leads if l["source"] != "Google Maps" or NOW - l["found"] < 30 * 86400]

    sources = {
        "reddit": lambda c: src_reddit(c),
        "hackernews": lambda c: src_hackernews(c, since),
        "freelancer": lambda c: src_freelancer(c),
        "mastodon": lambda c: src_mastodon(c),
        "bluesky": lambda c: src_bluesky(c),
        "rss": lambda c: src_rss(c),
        "google_places": lambda c: src_google_places(c, state),
        "apify_google_maps": lambda c: src_apify(c, state),
        "openstreetmap": lambda c: src_osm(c, state),
    }
    found, stats = [], {}
    for name, fn in sources.items():
        scfg = cfg["sources"].get(name, {})
        if not scfg.get("enabled"):
            continue
        log(f"Searching {name} ...")
        try:
            items = fn(scfg)
        except Exception as e:
            log(f"  {name} failed: {e}")
            items = []
        stats[name] = len(items)
        found.extend(items)

    new = []
    for item in found:
        if not item["url"] or item["created"] < since:
            continue
        key = hashlib.sha1(item["url"].encode()).hexdigest()[:16]
        if key in seen:
            continue
        if item.pop("prescored", False):          # businesses are scored by their source
            s, matched, cats = item["score"], item["matched"], item["categories"]
        else:
            s, matched, cats = score(item, cfg)
            if s < cfg.get("min_score", 3):
                continue
        seen.add(key)
        item.setdefault("kind", "post")
        item.update(id=key, score=s, matched=matched, categories=cats, found=NOW)
        item.pop("is_job_board", None)
        new.append(item)

    leads = (new + leads)[: cfg.get("max_leads_kept", 1500)]
    save_json(LEADS_PATH, {"updated": NOW, "stats": stats, "leads": leads})
    save_json(SEEN_PATH, sorted(seen))
    save_json(STATE_PATH, state)
    notify_telegram(new)
    notify_ntfy(new)

    log(f"\nChecked {len(found)} results {stats} -> {len(new)} new leads, {len(leads)} total.")
    for l in sorted(new, key=lambda x: -x["score"])[:15]:
        print(f"[{l['score']:>2}] {l['source']:<14} {(l['title'] or l['text'])[:70]}  {l['url']}")


if __name__ == "__main__":
    main()

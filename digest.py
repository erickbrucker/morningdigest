"""Morning Digest: read your news sources, have Claude pick and arrange the
stories, publish one page to GitHub Pages and send a push notification.

Page layout:
  Top left:   the 3 biggest stories in the country today (by how widely
              they're reported), linked to your paid sources first, then
              your trusted free sources (AP, The Guardian, NPR).
  Top right:  the 3 biggest headlines from your interests, free sources first.
  Below:      a roundup from your paid sources, then a roundup of your
              interests with soccer scores.

Usage:
  python digest.py            build the page into site/ and queue a notification
  python digest.py --dry-run  build the page into site/ only
  python digest.py --check    test every feed and the scoreboard; writes
                              site/check.html
  python digest.py --notify   send the notification the last run saved
                              (the workflow does this once the page is live)

Settings live in config.yaml. Secrets come from environment variables:
  ANTHROPIC_API_KEY, NTFY_TOPIC
  optional: ANTHROPIC_WORKSPACE_ID, NTFY_SERVER, CLAUDE_MODEL,
            PAGE_URL (the address of the published page, for the notification)
"""

from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus, urlparse
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml

HERE = Path(__file__).resolve().parent
SITE = HERE / "site"
DEFAULT_MODEL = "claude-sonnet-5-5"
USER_AGENT = "Mozilla/5.0 (compatible; MorningDigest/1.0; personal feed reader)"
PER_FEED_CAP = 30
PER_SEARCH_CAP = 12
NATIONAL_CAP = 25
MAX_ITEMS_TO_AI = 760
# Most stories of each kind sent to Claude, so no one kind (e.g. Friday's music
# reviews) crowds out the rest. Google's national top stories are always kept.
TIER_CAPS = {"music": 90, "section": 300, "coverage": 140, "team": 50, "other": 120, "free": 200}
PER_SECTION_CAP = 18   # newest stories kept for each daily section
GUARDIAN_API = "https://content.guardianapis.com"


# ── Data ───────────────────────────────────────────────────────

@dataclass
class Feed:
    url: str
    source: str
    tier: str = "other"        # paid | free | coverage | team | other | national
    is_search: bool = False    # a Google News search for an interest or team
    topic: str = ""
    lookback_hours: float = 0  # this source's own lookback, if longer than the default
    only: dict | None = None   # keep only matching stories: {categories: [...], title_words: [...]}


@dataclass
class Item:
    id: str
    source: str
    title: str
    summary: str
    link: str
    published: datetime | None
    tier: str
    topic: str = ""
    national_rank: int = 0     # position in Google News top stories, 1 = biggest
    coverage: int = 0          # how many outlets Google groups under this story
    image: str = ""            # photo from the feed, if any
    shown_before: bool = False # appeared on a page in the last few days


@dataclass
class FeedResult:
    feed: Feed
    ok: bool
    status: str
    items: list[Item] = field(default_factory=list)
    total_entries: int = 0
    newest: datetime | None = None


# ── Config ─────────────────────────────────────────────────────

def load_config() -> dict:
    with open(HERE / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    for key, default in (("interests", []), ("teams", []), ("avoid", []), ("sources", []),
                         ("lookback_hours", 30), ("timezone", "America/Chicago"),
                         ("title", "The Morning Read"), ("taste", ""),
                         ("paid_per_source", 3), ("interests_roundup_size", 14),
                         ("guardian_interest_search", True),
                         ("national_feed", "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en")):
        cfg.setdefault(key, default)
    cfg["interests"] = [i if isinstance(i, dict) else {"name": str(i)} for i in cfg["interests"]]
    cfg["teams"] = [t if isinstance(t, dict) else {"name": str(t)} for t in cfg["teams"]]
    for s in cfg["sources"]:
        s["type"] = s.get("type") or ("paid" if s.get("subscribed") else "free")
    return cfg


def team_names(cfg: dict) -> list[str]:
    return [t["name"] for t in cfg["teams"] if t.get("name")]


def outlet_index(cfg: dict) -> dict[str, dict]:
    """Every name an outlet goes by (lowercased) → its source entry."""
    index = {}
    for s in cfg["sources"]:
        for n in [s["name"]] + list(s.get("aliases") or []):
            index[n.lower().strip()] = s
    return index


def google_news_feed(query: str) -> str:
    q = quote_plus(f"{query} when:2d")
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


def music_day(cfg: dict, today) -> bool:
    m = cfg.get("music_roundup") or {}
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    return bool(m) and str(m.get("day", "Friday")).lower() == days[today.weekday()]


def build_feeds(cfg: dict, music: bool = False) -> list[Feed]:
    feeds: list[Feed] = []
    for s in cfg["sources"]:
        for url in s.get("feeds", []) or []:
            feeds.append(Feed(url=url, source=s["name"], tier=s["type"],
                              lookback_hours=float(s.get("lookback_days") or 0) * 24,
                              only=s.get("only")))
    if cfg.get("national_feed"):
        feeds.append(Feed(url=cfg["national_feed"], source="Top stories", tier="national"))
    guardian = next((s for s in cfg["sources"] if s["name"] == "The Guardian"), None)
    for i in cfg["interests"]:
        q = i.get("query") or i["name"]
        feeds.append(Feed(url=google_news_feed(q), source="Web search", is_search=True, topic=i["name"]))
        if guardian and cfg.get("guardian_interest_search"):
            feeds.append(Feed(url=f"{GUARDIAN_API}/search?q={quote_plus(q)}&order-by=newest",
                              source="The Guardian", tier=guardian["type"], topic=i["name"]))
    for team in cfg["teams"]:
        for url in team.get("feeds", []) or []:
            feeds.append(Feed(url=url, source=f"{team['name']} news", tier="team", topic=team["name"]))
        feeds.append(Feed(url=google_news_feed(f'"{team["name"]}"'), source="Web search",
                          is_search=True, topic=team["name"]))
    for sec in cfg.get("daily_sections") or []:
        hours = float(sec.get("lookback_days") or 0) * 24
        for src in sec.get("sources") or []:
            for url in src.get("feeds") or []:
                feeds.append(Feed(url=url, source=src["name"], tier="section", topic=sec["title"],
                                  lookback_hours=hours, only=src.get("only")))
        for q in sec.get("searches") or []:
            feeds.append(Feed(url=google_news_feed(q), source="Web search", is_search=True,
                              topic=sec["title"]))
    if music:
        m = cfg.get("music_roundup") or {}
        hours = float(m.get("lookback_days") or 7) * 24
        for src in m.get("sources") or []:
            for url in src.get("feeds") or []:
                feeds.append(Feed(url=url, source=src["name"], tier="music", lookback_hours=hours,
                                  only=src.get("only")))
        for genre in m.get("genres") or []:
            feeds.append(Feed(url=google_news_feed(f"{genre} album review"), source="Web search",
                              is_search=True, topic=f"{genre} album reviews"))
    return feeds


# ── Fetching ───────────────────────────────────────────────────

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
LI_RE = re.compile(r"<li\b", re.I)


def clean(text: str, limit: int) -> str:
    text = html.unescape(TAG_RE.sub(" ", text or ""))
    text = WS_RE.sub(" ", text).strip()
    return text[: limit - 1] + "…" if len(text) > limit else text


def entry_time(e) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        t = e.get(key)
        if t:
            try:
                return datetime(*t[:6], tzinfo=timezone.utc)
            except (TypeError, ValueError):
                pass
    return None


VIDEO_PATH_RE = re.compile(r"/(video|videos|watch|podcasts?|audio|live-video)/", re.I)
VIDEO_TITLE_RE = re.compile(r"^(video|watch|listen|podcast|live)\b\s*[:|\-–]", re.I)


def is_video_or_audio(e, title: str, link: str) -> bool:
    """Skip shows, videos and podcast episodes. Substack (e.g. The Bulwark) marks
    them with an audio or video enclosure; other sites use /video/ links."""
    media = list(e.get("enclosures") or []) + list(e.get("media_content") or [])
    for m in media:
        kind = str(m.get("type") or m.get("medium") or "").lower()
        if kind.startswith(("audio", "video")):
            return True
    if VIDEO_PATH_RE.search(urlparse(link).path):
        return True
    return bool(VIDEO_TITLE_RE.match(title))


IMG_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)", re.I)


def https_only(url: str) -> str:
    url = html.unescape(str(url or "")).strip()
    return url if url.startswith("https://") else ""


def entry_image(e, raw_summary: str) -> str:
    """The story's photo: media tags, an image enclosure, or the first <img> in it."""
    candidates = []
    for m in list(e.get("media_content") or []):
        kind = str(m.get("type") or m.get("medium") or "image").lower()
        if kind.startswith("image") or kind == "":
            candidates.append((int(m.get("width") or 0), m.get("url")))
    for m in list(e.get("media_thumbnail") or []):
        candidates.append((int(m.get("width") or 0), m.get("url")))
    for m in list(e.get("enclosures") or []):
        if str(m.get("type") or "").lower().startswith("image"):
            candidates.append((0, m.get("href") or m.get("url")))
    for c in sorted(candidates, key=lambda c: -c[0]):
        url = https_only(c[1])
        if url:
            return url
    content = " ".join(str(c.get("value", "")) for c in (e.get("content") or [])) + " " + (raw_summary or "")
    m = IMG_RE.search(content)
    return https_only(m.group(1)) if m else ""


def matches_filter(e, title: str, only: dict) -> bool:
    """For sources where you only want some sections (e.g. Lit Hub's book reviews)."""
    authors = [str(a).lower() for a in (only.get("authors") or [])]
    if authors:
        names = " ".join([str(e.get("author", ""))] + [str(a.get("name", "")) for a in (e.get("authors") or [])]).lower()
        return any(a in names for a in authors)
    cats = {str(t.get("term", "")).strip().lower() for t in (e.get("tags") or [])}
    wanted = {str(c).strip().lower() for c in (only.get("categories") or [])}
    if wanted & cats:
        return True
    low = title.lower()
    return any(str(w).lower() in low for w in (only.get("title_words") or []))


def is_google_news(url: str) -> bool:
    return urlparse(url).netloc.endswith("news.google.com")


def fetch_guardian(feed: Feed, since: datetime) -> FeedResult:
    """The Guardian's free Content API (its RSS feeds refuse automated readers)."""
    key = os.environ.get("GUARDIAN_API_KEY", "")
    url = (f"{feed.url}{'&' if '?' in feed.url else '?'}api-key={key}&page-size=30"
           f"&from-date={since.date().isoformat()}&show-fields=trailText,thumbnail")
    try:
        r = requests.get(url, timeout=20, headers={"User-Agent": USER_AGENT})
    except requests.RequestException as ex:
        return FeedResult(feed, False, f"couldn't connect ({type(ex).__name__})")
    if r.status_code != 200:
        hint = " (check GUARDIAN_API_KEY)" if r.status_code in (401, 403) else ""
        return FeedResult(feed, False, f"HTTP {r.status_code}{hint}")
    results = (r.json().get("response") or {}).get("results") or []
    items, newest = [], None
    for res in results:
        try:
            when = datetime.fromisoformat(res["webPublicationDate"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            when = None
        if when and (newest is None or when > newest):
            newest = when
        if when and when < since:
            continue
        if res.get("type") not in (None, "article", "liveblog"):
            continue
        title = clean(res.get("webTitle", ""), 220)
        link = res.get("webUrl", "")
        if not title or not link.startswith("http"):
            continue
        fields = res.get("fields") or {}
        summary = clean(fields.get("trailText", ""), 420)
        items.append(Item(id="", source=feed.source, title=title, summary=summary, link=link,
                          published=when, tier=feed.tier, topic=feed.topic,
                          image=https_only(fields.get("thumbnail", ""))))
        if len(items) >= (PER_SEARCH_CAP if feed.topic else PER_FEED_CAP):
            break
    return FeedResult(feed, True, "ok", items, len(results), newest)


def fetch_feed(feed: Feed, since: datetime) -> FeedResult:
    if feed.lookback_hours:
        since = min(since, datetime.now(timezone.utc) - timedelta(hours=feed.lookback_hours))
    if urlparse(feed.url).netloc == urlparse(GUARDIAN_API).netloc:
        return fetch_guardian(feed, since)
    google = is_google_news(feed.url)
    r = None
    for attempt in range(3):
        try:
            r = requests.get(feed.url, timeout=20, headers={"User-Agent": USER_AGENT})
        except requests.RequestException as ex:
            if attempt == 2:
                return FeedResult(feed, False, f"couldn't connect ({type(ex).__name__})")
            time.sleep(3)
            continue
        if r.status_code in (429, 503) and attempt < (1 if google else 2):
            time.sleep(8 * (attempt + 1))  # being rate limited: back off and retry
            continue
        break
    if r.status_code != 200:
        return FeedResult(feed, False, f"HTTP {r.status_code}")
    parsed = feedparser.parse(r.content)
    entries = parsed.entries or []
    if not entries:
        if feed.is_search and not parsed.bozo:
            return FeedResult(feed, True, "no results")  # a search with nothing today is normal
        return FeedResult(feed, False, "no stories in feed (may not be a feed address)")
    feed_title = clean((parsed.get("feed") or {}).get("title", ""), 60)

    cap = NATIONAL_CAP if feed.tier == "national" else PER_SEARCH_CAP if feed.is_search else PER_FEED_CAP
    items: list[Item] = []
    newest = None
    for rank, e in enumerate(entries, 1):
        when = entry_time(e)
        if when and (newest is None or when > newest):
            newest = when
        if when and when < since and feed.tier != "national":
            continue
        if when is None and len(items) >= 8:
            continue
        title = clean(e.get("title", ""), 220)
        link = e.get("link", "")
        if not title or not link.startswith("http"):
            continue
        if is_video_or_audio(e, title, link):
            continue
        if feed.only and not matches_filter(e, title, feed.only):
            continue
        raw_summary = e.get("summary", "") or e.get("description", "")
        source = feed.source
        summary = clean(raw_summary, 420)
        coverage = 0
        if google:
            src = e.get("source")
            src_title = src.get("title") if isinstance(src, dict) else None
            if src_title:
                if title.endswith(" - " + src_title):
                    title = title[: -len(" - " + src_title)]
            elif " - " in title:
                title, src_title = title.rsplit(" - ", 1)
            if feed.is_search or feed.tier == "national":
                source = src_title or source
            coverage = len(LI_RE.findall(raw_summary)) if feed.tier == "national" else 0
            summary = ""  # Google News summaries just repeat headlines
        elif feed.topic and feed_title:
            source = feed_title  # team feeds: show the outlet, e.g. "BBC Sport"
        items.append(Item(id="", source=source, title=title, summary=summary, link=link,
                          published=when, tier=feed.tier, topic=feed.topic,
                          national_rank=rank if feed.tier == "national" else 0,
                          coverage=coverage, image="" if google else entry_image(e, raw_summary)))
        if len(items) >= cap:
            break
    return FeedResult(feed, True, "ok", items, len(entries), newest)


def fetch_all(feeds: list[Feed], since: datetime) -> list[FeedResult]:
    def is_guardian(f):
        return urlparse(f.url).netloc == urlparse(GUARDIAN_API).netloc

    direct = [f for f in feeds if not is_google_news(f.url) and not is_guardian(f)]
    google = [f for f in feeds if is_google_news(f.url)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda f: fetch_feed(f, since), direct))
    # The Guardian needs a free API key, which allows about one request a second.
    for f in (f for f in feeds if is_guardian(f)):
        if not os.environ.get("GUARDIAN_API_KEY"):
            results.append(FeedResult(f, False, "needs a free GUARDIAN_API_KEY (see README)"))
            continue
        results.append(fetch_feed(f, since))
        time.sleep(1.1)
    # Google News limits rapid requests, so those go one at a time, and if it
    # refuses twice in a row we stop asking for the rest of this run.
    refusals = 0
    for f in google:
        if refusals >= 2:
            results.append(FeedResult(f, False, "skipped: Google News is limiting requests today"))
            continue
        res = fetch_feed(f, since)
        refusals = refusals + 1 if res.status in ("HTTP 429", "HTTP 503") else 0
        results.append(res)
        time.sleep(1.5)
    return results


# ── Scores and fixtures (ESPN's public scoreboard data) ────────

ESPN = "https://site.api.espn.com/apis/site/v2/sports/soccer"


def espn_get(path: str, **params) -> dict:
    r = requests.get(f"{ESPN}/{path}", params=params, timeout=20,
                     headers={"User-Agent": USER_AGENT})
    r.raise_for_status()
    return r.json()


def find_team_id(league: str, name: str) -> str | None:
    data = espn_get(f"{league}/teams")
    want = re.sub(r"[^a-z]", "", name.lower().replace("fc ", "").replace(" fc", ""))
    best = None
    for sport in data.get("sports", []):
        for lg in sport.get("leagues", []):
            for t in lg.get("teams", []):
                team = t.get("team", {})
                names = [team.get(k, "") for k in ("displayName", "name", "shortDisplayName", "location")]
                for n in names:
                    n2 = re.sub(r"[^a-z]", "", n.lower().replace("fc ", "").replace(" fc", ""))
                    if n2 and (n2 == want or want in n2 or n2 in want):
                        if n2 == want:
                            return str(team.get("id"))
                        best = best or str(team.get("id"))
    return best


def parse_event(ev: dict, team_id: str, tz: ZoneInfo) -> dict | None:
    try:
        comp = (ev.get("competitions") or [])[0]
        sides = comp.get("competitors") or []
        us = next(c for c in sides if str(c.get("team", {}).get("id")) == team_id)
        them = next(c for c in sides if c is not us)
    except (IndexError, StopIteration):
        return None

    def score(c):
        s = c.get("score")
        if isinstance(s, dict):
            s = s.get("displayValue", s.get("value"))
        return None if s in (None, "") else str(s).split(".")[0]

    when = datetime.fromisoformat(ev["date"].replace("Z", "+00:00")).astimezone(tz)
    status = (comp.get("status") or ev.get("status") or {}).get("type", {})
    home = us.get("homeAway") == "home"
    opp = them.get("team", {}).get("displayName") or them.get("team", {}).get("name", "?")
    return {"when": when, "done": bool(status.get("completed")), "home": home, "opp": opp,
            "us": score(us), "them": score(them), "winner": us.get("winner")}


def team_scoreboard(team: dict, tz: ZoneInfo) -> dict:
    league = team.get("league")
    out = {"name": team["name"], "last": "", "next": ""}
    if not league:
        return out
    try:
        tid = team.get("espn_id") or find_team_id(league, team["name"])
        if not tid:
            out["last"] = "Couldn't find this team in the scoreboard data"
            return out
        tid = str(tid)
        now = datetime.now(tz)
        past = [p for p in (parse_event(ev, tid, tz) for ev in espn_get(f"{league}/teams/{tid}/schedule").get("events", [])) if p]
        played = [p for p in past if p["done"] and p["us"] is not None]
        if played:
            g = max(played, key=lambda p: p["when"])
            try:
                a, b = int(g["us"]), int(g["them"])
                res = "W" if a > b else "L" if a < b else "D"
            except (TypeError, ValueError):
                res = "W" if g["winner"] is True else "L" if g["winner"] is False else "D"
            where = "vs" if g["home"] else "at"
            out["last"] = f"{res} {g['us']}–{g['them']} {where} {g['opp']} ({g['when'].strftime('%b')} {g['when'].day})"
        upcoming = []
        try:
            fx = espn_get(f"{league}/teams/{tid}/schedule", fixture="true").get("events", [])
            upcoming = [p for p in (parse_event(ev, tid, tz) for ev in fx) if p]
        except requests.RequestException:
            pass
        upcoming = [p for p in upcoming + past if not p["done"] and p["when"] > now]
        if upcoming:
            g = min(upcoming, key=lambda p: p["when"])
            where = "vs" if g["home"] else "at"
            hour = g["when"].strftime("%I:%M %p").lstrip("0")
            out["next"] = f"{g['when'].strftime('%a %b')} {g['when'].day}, {hour} {where} {g['opp']}"
        if not out["last"] and not out["next"]:
            out["last"] = "Offseason"
    except (requests.RequestException, ValueError, KeyError) as ex:
        out["last"] = "Scores unavailable today"
        print(f"Scoreboard failed for {team['name']}: {ex}")
    return out


def scoreboard(cfg: dict, tz: ZoneInfo) -> list[dict]:
    teams = [t for t in cfg["teams"] if t.get("league")]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(lambda t: team_scoreboard(t, tz), teams))




# ── Merging ────────────────────────────────────────────────────

def norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", t.lower())[:90]


TIER_ORDER = {"paid": 0, "free": 1, "section": 2, "music": 2, "coverage": 3, "national": 4, "team": 5, "other": 6}


LAST_POOL: list[Item] = []


def merge(results: list[FeedResult], cfg: dict) -> list[Item]:
    index = outlet_index(cfg)
    # Name each Google result by its outlet, and give known outlets their tier.
    for r in results:
        for it in r.items:
            known = index.get(it.source.lower().strip())
            if known:
                it.source = known["name"]
                it.tier = known["type"]
            elif it.tier == "national":
                it.tier = "other"
    all_items = [it for r in results for it in r.items]
    # National top stories first, so their rank survives de-duplication; then
    # paid, free, team feeds and web searches.
    all_items.sort(key=lambda it: (0 if it.national_rank else 1, TIER_ORDER.get(it.tier, 9),
                                   it.national_rank or 999))
    seen_links, seen_titles, out = set(), set(), []
    for it in all_items:
        key_t = norm_title(it.title)
        if it.link in seen_links or key_t in seen_titles:
            continue
        seen_links.add(it.link)
        seen_titles.add(key_t)
        out.append(it)
    LAST_POOL[:] = out
    # Each daily section keeps only its newest few, so no section crowds out the others.
    long_ago = datetime(1970, 1, 1, tzinfo=timezone.utc)
    by_sec: dict[str, list[Item]] = {}
    for it in out:
        if it.tier == "section" and not it.national_rank:
            by_sec.setdefault(it.topic or "", []).append(it)
    sec_caps = {str(d.get("title")): int(d.get("pool") or PER_SECTION_CAP) for d in cfg.get("daily_sections") or []}
    keep_sec = {id(it) for t, items in by_sec.items()
                for it in sorted(items, key=lambda i: i.published or long_ago, reverse=True)[:sec_caps.get(t, PER_SECTION_CAP)]}
    out = [it for it in out if it.tier != "section" or it.national_rank or id(it) in keep_sec]
    # Then every tier gets its share before the overall limit, so the
    # interest searches at the end of the list aren't the ones cut.
    counts: dict[str, int] = {}
    capped = []
    for it in out:
        cap = TIER_CAPS.get(it.tier)
        if cap is not None and not it.national_rank:
            if counts.get(it.tier, 0) >= cap:
                continue
            counts[it.tier] = counts.get(it.tier, 0) + 1
        capped.append(it)
    # Team news and interest searches come last in the order but must not be
    # the ones cut when the list runs long (Fridays add music), so they're
    # kept first and the other tiers share the rest of the room.
    keep = {id(it) for it in capped if it.tier in ("team", "other")}
    # Music stories on Fridays get room of their own rather than taking others'.
    room = MAX_ITEMS_TO_AI + sum(it.tier == "music" for it in capped) - len(keep)
    for it in capped:
        if id(it) not in keep and room > 0:
            keep.add(id(it))
            room -= 1
    out = [it for it in capped if id(it) in keep]
    for i, it in enumerate(out, 1):
        it.id = f"s{i}"
    return out


COLUMN_NEW_DAYS = 3

# ── Columns (every piece by a writer you follow) ───────────────

def fetch_columns(cfg: dict) -> list[dict]:
    out = []
    long_ago = datetime.now(timezone.utc) - timedelta(days=60)
    fresh_after = datetime.now(timezone.utc) - timedelta(hours=cfg["lookback_hours"])
    for c in cfg.get("columns") or []:
        pieces, status = [], "ok"
        for url in c.get("feeds") or []:
            only = ({"authors": c["authors"]} if c.get("authors")
                    else {"title_words": c["title_words"]} if c.get("title_words") else None)
            r = fetch_feed(Feed(url=url, source=c.get("source") or c["title"], tier="paid", only=only),
                           long_ago)
            if not r.ok:
                status = r.status
                print(f"Column feed failed ({c['title']}): {r.status} — {url}")
            pieces += r.items
        seen, unique = set(), []
        for it in sorted(pieces, key=lambda i: i.published or long_ago, reverse=True):
            if it.link not in seen:
                seen.add(it.link)
                unique.append(it)
        show = unique[: int(c.get("show") or 3)]
        out.append({"title": c["title"], "source": c.get("source", ""), "subtitle": c.get("subtitle", ""),
                    "status": status,
                    "items": [{"item": it, "new": bool(it.published and it.published >= fresh_after)}
                              for it in show]})
    return out


# ── On this day ────────────────────────────────────────────────

WIKI_ONTHISDAY = "https://api.wikimedia.org/feed/v1/wikipedia/en/onthisday/selected/{m:02d}/{d:02d}"


def fetch_animal_fact(cfg: dict, today) -> dict | None:
    """An animal of the day from a list in the config, its Wikipedia summary
    and photo, and one surprising fact that Claude picks out of the article."""
    a = cfg.get("animal_fact") or {}
    names = [str(n) for n in a.get("animals") or []]
    if not names:
        return None
    name = names[today.toordinal() % len(names)]
    title = name.replace(" ", "_")
    head = {"User-Agent": USER_AGENT + " (personal news digest)"}
    try:
        r = requests.get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{title}", timeout=20, headers=head)
        r.raise_for_status()
        summ = r.json()
        r = requests.get("https://en.wikipedia.org/w/api.php", timeout=20, headers=head, params={
            "action": "query", "prop": "extracts", "explaintext": 1, "titles": summ.get("title") or name,
            "format": "json", "formatversion": 2, "redirects": 1})
        r.raise_for_status()
        pages = r.json().get("query", {}).get("pages") or [{}]
        text = (pages[0].get("extract") or summ.get("extract") or "")[:14000]
    except Exception as ex:
        print(f"Animal fact failed ({name}): {ex}")
        return None
    out = {"name": summ.get("title") or name,
           "url": ((summ.get("content_urls") or {}).get("desktop") or {}).get("page")
                  or f"https://en.wikipedia.org/wiki/{title}",
           "image": (summ.get("thumbnail") or {}).get("source", ""),
           "blurb": summ.get("description") or "", "fact": ""}
    try:
        import anthropic
        workspace = (os.environ.get("ANTHROPIC_WORKSPACE_ID") or "").strip()
        client = anthropic.Anthropic(default_headers={"anthropic-workspace-id": workspace} if workspace else None)
        msg = client.messages.create(
            model=os.environ.get("CLAUDE_MODEL") or cfg.get("model") or DEFAULT_MODEL, max_tokens=400,
            messages=[{"role": "user", "content":
                f"Here is the Wikipedia article on {out['name']}.\n\n{text}\n\n"
                "Pick the single most surprising or delightful fact in it, one a curious reader "
                "wouldn't already know, and write it in one or two plain sentences in your own words. "
                "Use only what the article says. Reply with the fact alone."}])
        out["fact"] = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
    except Exception as ex:
        print(f"Animal fact: Claude failed ({ex}); using the summary.")
    if not out["fact"]:
        out["fact"] = (summ.get("extract") or "").strip()
    print(f"Animal of the day: {out['name']} (photo: {'yes' if out['image'] else 'no'})")
    return out if out["fact"] else None


def animal_fact_html(f: dict | None) -> str:
    if not f:
        return ""
    img = (f'<img class="fact-img" src="{esc(f["image"])}" alt="{esc(f["name"])}" loading="lazy">'
           if f.get("image") else "")
    return (f'<section class="fact">{img}<div><h3 class="group">Animal of the day: {esc(f["name"])}</h3>'
            f'<p>{esc(f["fact"])}</p><p class="note">{ext_link(f["url"], "More on Wikipedia")}'
            " · text and photo from Wikipedia (CC BY-SA)</p></div></section>")


def fetch_history(cfg: dict, today) -> dict:
    """The Times's "From the Front Page" for today's date, plus a few of
    Wikipedia's selected events for this date, spread across the centuries."""
    h = cfg.get("history") or {}
    out = {"nyt": None, "events": [], "ok": False}
    if not h:
        return out
    # The Times: its Learning Network publishes a front page from this date each day.
    since = datetime.now(timezone.utc) - timedelta(days=3)
    words = [w.lower() for w in (h.get("nyt_title_words") or ["from the front page"])]
    # The Times writes dates AP-style ("Nov. 29", "March 5"); prefer today's.
    ap = ["Jan.", "Feb.", "March", "April", "May", "June", "July", "Aug.", "Sept.", "Oct.", "Nov.", "Dec."]
    todays = f"{ap[today.month - 1]} {today.day},".lower()
    best = None
    for url in h.get("nyt_feeds") or []:
        r = fetch_feed(Feed(url=url, source="The New York Times", tier="paid"), since)
        if not r.ok:
            print(f"History feed failed (NYT): {r.status} — {url}")
            continue
        for it in r.items:
            if any(w in it.title.lower() for w in words) or "/learning/from-the-front-page" in it.link:
                rank = (todays in it.title.lower(), it.published or since)
                if best is None or rank > best_rank:
                    best, best_rank = it, rank
    out["nyt"] = best
    # Wikipedia: selected anniversaries.
    try:
        r = requests.get(WIKI_ONTHISDAY.format(m=today.month, d=today.day), timeout=20,
                         headers={"User-Agent": USER_AGENT + " (personal news digest)"})
        r.raise_for_status()
        selected = [e for e in (r.json().get("selected") or []) if e.get("year") and e.get("text")]
    except (requests.RequestException, ValueError) as ex:
        print(f"History lookup failed (Wikipedia): {ex}")
        selected = []
    # Skip the year the Times front page already covers, to avoid repeating it.
    nyt_years = set(re.findall(r"\b(1[5-9]\d\d|20\d\d)\b", best.title)) if best else set()
    selected = [e for e in selected if str(e["year"]) not in nyt_years]
    selected.sort(key=lambda e: int(e["year"]))
    n = int(h.get("wikipedia_events") or 3)
    if len(selected) > n:
        step = (len(selected) - 1) / (n - 1) if n > 1 else 0
        selected = [selected[round(i * step)] for i in range(n)]
    for e in selected:
        page = (e.get("pages") or [{}])[0]
        link = (((page.get("content_urls") or {}).get("desktop") or {}).get("page")) or ""
        out["events"].append({"year": int(e["year"]), "text": clean(e["text"], 300), "link": https_only(link)})
    out["ok"] = bool(out["nyt"] or out["events"])
    return out


def history_html(h: dict, today) -> str:
    if not h or not h.get("ok"):
        return ""
    date = today.strftime("%B ") + str(today.day)
    inner = []
    it = h.get("nyt")
    if it:
        img = ""
        if it.image:
            img = (f'<a class="photo" href="{safe_url(it.link)}" target="_blank" rel="noopener noreferrer" tabindex="-1">'
                   f'<img src="{safe_url(it.image)}" alt="" loading="lazy" referrerpolicy="no-referrer" '
                   'onerror="this.parentNode.remove()"></a>')
        inner.append(f'<article class="story">{img}<h4>{ext_link(it.link, it.title)}</h4>'
                     f'<div class="meta">{ext_link(it.link, "The New York Times →")}</div></article>')
    if h.get("events"):
        rows = "".join(
            f'<li><span class="year">{e["year"]}</span><span>'
            + (ext_link(e["link"], e["text"]) if e["link"] else esc(e["text"]))
            + "</span></li>" for e in h["events"])
        inner.append(f'<ul class="otd">{rows}</ul>'
                     '<p class="note">From Wikipedia\'s “On this day,” CC BY-SA.</p>')
    return f'<section class="roundup"><h2 class="big">On this day: {esc(date)}</h2>{"".join(inner)}</section>'


# ── Funny pages ────────────────────────────────────────────────

IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.I)
ATTR_RE = re.compile(r"""(\w+)=["']([^"']*)["']""")


def fetch_comics(cfg: dict) -> list[dict]:
    """The latest strip or post from each comic. Images are shown only for comics
    marked show_image (e.g. xkcd, which allows non-commercial reuse with credit)."""
    out = []
    fresh_after = datetime.now(timezone.utc) - timedelta(hours=cfg["lookback_hours"])
    for c in cfg.get("comics") or []:
        entry = {"name": c["name"], "home": c.get("home", ""), "title": "", "link": "", "image": "",
                 "caption": "", "new": False, "ok": False}
        if c.get("guardian"):
            out.append(fetch_guardian_comic(c, entry, fresh_after))
            continue
        try:
            r = requests.get(c["feed"], timeout=20, headers={"User-Agent": USER_AGENT})
            r.raise_for_status()
            entries = feedparser.parse(r.content).entries
        except (requests.RequestException, KeyError) as ex:
            print(f"Comic failed ({c['name']}): {ex}")
            out.append(entry)
            continue
        # Only the comic's own posts: skips things like store announcements that
        # link elsewhere (xkcd's feed once led with a post linking to its store).
        home_host = urlparse(c.get("home", "")).netloc.lower().removeprefix("www.")
        if home_host:
            entries = [x for x in entries
                       if urlparse(x.get("link", "")).netloc.lower().removeprefix("www.") == home_host]
        if entries and c.get("random_days"):
            # A random pick from the last N days, the same one all day long.
            cutoff = datetime.now(timezone.utc) - timedelta(days=float(c["random_days"]))
            recent = [x for x in entries if (entry_time(x) or cutoff) >= cutoff
                      and not is_video_or_audio(x, x.get("title", ""), x.get("link", ""))]
            seed = f"{c['name']}-{datetime.now(ZoneInfo(cfg['timezone'])).date().isoformat()}"
            entries = [random.Random(seed).choice(recent)] if recent else entries[:1]
        if entries:
            e = entries[0]
            when = entry_time(e)
            raw = " ".join(str(x.get("value", "")) for x in (e.get("content") or [])) + " " + (e.get("summary") or "")
            entry.update(ok=True, title=clean(e.get("title", ""), 160), link=e.get("link", ""),
                         new=bool(when and when >= fresh_after))
            if c.get("show_image"):
                tag = IMG_TAG_RE.search(raw)
                if tag:
                    attrs = {k.lower(): html.unescape(v) for k, v in ATTR_RE.findall(tag.group(0))}
                    entry["image"] = https_only(attrs.get("src", ""))
                    entry["caption"] = clean(attrs.get("title", ""), 400)
        out.append(entry)
    return out


def fetch_guardian_comic(c: dict, entry: dict, fresh_after: datetime) -> dict:
    """A cartoonist's latest piece from The Guardian's API. Tries the contributor
    tag first, then a search filtered by byline. Shows the API's preview image."""
    key = os.environ.get("GUARDIAN_API_KEY", "")
    if not key:
        print(f"Comic skipped ({c['name']}): needs GUARDIAN_API_KEY")
        return entry
    g = c["guardian"]
    tries = [{"tag": t} for t in (g.get("tags") or [])]
    if g.get("byline"):
        tries.append({"q": f'"{g["byline"]}"', "section": g.get("section", "")})
    byline = str(g.get("byline", "")).lower()
    best, best_when = None, None
    # Check every lookup and keep the newest match: a single lookup can miss
    # recent cartoons (they're sometimes filed without a byline or tag).
    for params in tries:
        params = {k: v for k, v in params.items() if v}
        params.update({"api-key": key, "order-by": "newest", "page-size": 30,
                       "show-fields": "thumbnail,byline", "show-tags": "contributor"})
        try:
            r = requests.get(f"{GUARDIAN_API}/search", params=params, timeout=20,
                             headers={"User-Agent": USER_AGENT})
            r.raise_for_status()
            results = (r.json().get("response") or {}).get("results") or []
        except (requests.RequestException, ValueError) as ex:
            print(f"Comic lookup failed ({c['name']}, {params.get('tag') or params.get('q')}): {ex}")
            continue
        for res in results:
            fields = res.get("fields") or {}
            names = " ".join([str(fields.get("byline", "")), str(res.get("webTitle", ""))]
                             + [str(t.get("webTitle", "")) for t in (res.get("tags") or [])]).lower()
            if byline and byline not in names:
                continue
            try:
                when = datetime.fromisoformat(res["webPublicationDate"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            if best_when is None or when > best_when:
                best, best_when = res, when
        time.sleep(1.1)  # the free key allows about one request a second
    if best:
        fields = best.get("fields") or {}
        print(f"Comic ({c['name']}): {best.get('webTitle')} ({best_when:%Y-%m-%d})")
        entry.update(ok=True, title=clean(best.get("webTitle", ""), 160), link=best.get("webUrl", ""),
                     new=best_when >= fresh_after, preview=bool(c.get("preview")),
                     image=https_only(fields.get("thumbnail", "")) if c.get("preview") else "")
        return entry
    print(f"Comic not found ({c['name']})")
    return entry


def comics_html(comics: list[dict], cfg: dict) -> str:
    if not comics and not cfg.get("funny_pages_links"):
        return ""
    cards = []
    for c in comics:
        if not c["ok"]:
            cards.append(f'<div class="comic"><h3 class="group">{esc(c["name"])}</h3>'
                         '<p class="note">Couldn\'t load today.</p></div>')
            continue
        new = '<span class="new">New</span>' if c["new"] else ""
        img = ""
        if c["image"]:
            cls = "strip preview" if c.get("preview") else "strip"
            img = (f'<a class="{cls}" href="{safe_url(c["link"])}" target="_blank" rel="noopener noreferrer">'
                   f'<img src="{safe_url(c["image"])}" alt="{esc(c["title"])}" loading="lazy" referrerpolicy="no-referrer"></a>')
        cap = f'<p class="caption">{esc(c["caption"])}</p>' if c["caption"] else ""
        cards.append(f'<div class="comic"><h3 class="group">{esc(c["name"])}</h3>'
                     f'<h4>{ext_link(c["link"], c["title"])} {new}</h4>{img}{cap}</div>')
    links = "".join(ext_link(l["url"], l["name"]) for l in (cfg.get("funny_pages_links") or []))
    more = f'<div class="subs">{links}</div>' if links else ""
    return (f'<section class="roundup"><h2 class="big">Funny pages</h2>{"".join(cards)}'
            f'{"<h2>Today&#39;s newspaper strips</h2>" + more if more else ""}</section>')


# ── What's already been shown ──────────────────────────────────

SHOWN_DAYS = 7


def load_shown() -> dict[str, str]:
    """Links shown on recent pages → the date they were shown (kept on the site)."""
    try:
        data = json.loads((SITE / "shown.json").read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_shown(shown: dict[str, str], d: dict, today: str) -> None:
    for x in (d["national"] + d["interests_top"] + d["paid"] + [y for g in d["groups"] for y in g["items"]]
              + [y for g in d.get("daily") or [] for y in g["items"]] + [y for g in d.get("music") or [] for y in g["items"]]):
        shown[x["item"].link] = today
    cutoff = (datetime.fromisoformat(today) - timedelta(days=SHOWN_DAYS)).date().isoformat()
    keep = {k: v for k, v in shown.items() if v >= cutoff}
    write_site("shown.json", json.dumps(keep, indent=0))


# ── Choosing stories with Claude ───────────────────────────────

SYSTEM = """You are the editor of a one-reader morning news page. You get a numbered list of new stories and the reader's interests, and you fill four parts of the page.

Each story line is: id | outlet [tier] [markers] | headline | summary (if any)
Tiers: [paid] = the reader's subscriptions. [free] = trusted free sources (AP, The Guardian, NPR and others the reader chose). [coverage] = major national outlets read mainly to measure how widely a story is reported. [music] = music critics and review sites (Fridays only). [section] = specialist outlets for the reader's daily sections. [team] = team news feeds. [other] = outlets found by web search.
Marker [TOP #n, k outlets] (only present on some days) = Google News US top stories: n is its rank (1 = biggest) and k is how many outlets it groups under that story.

Fill these parts, in this order, never using the same story twice:

1. "national": the 3 biggest stories in the country today, measured by how widely they are reported. Count how many DIFFERENT outlets in the list (any tier) have an item about the same event; more outlets means bigger. Use [TOP] markers as extra evidence when present. Each must be a different event. For each, link the best version of THAT event: a [paid] item if one covers it, otherwise a [free] item, otherwise a [coverage] item, otherwise any item. Add "event": a 2-to-5-word label, and "outlets": the number of different outlets you counted.

2. "interests_top": the 3 biggest headlines on the reader's interests today, from 3 different interests, about events not already in "national". Prefer [free] sources, then [other], [team] and [coverage]. Use [paid] only if nothing else covers it. Add "why": the interest it serves.

3. "paid": a roundup from the reader's subscriptions, using [paid] items only. For EACH paid outlet that has items in the list ({paid_names}), pick its best stories on any topic, up to {paid_n} per outlet, so every subscription is represented. Skip trivial items (crosswords, games, recipes, newsletters about newsletters, routine discussion threads). Add "why": a few words on the topic.

4. "interests": a roundup grouped by interest, up to {int_n} stories in total, at most 3 per interest, most important groups first. Prefer [free], [other], [team] and [coverage] sources; new outlets are welcome because the reader uses this to discover good free sources. Use the reader's interest names as group titles. Leave out sports and soccer: team, league and boxing news belongs in the daily sections. Use [paid] items here only when nothing else covers something important.

{sections_part}{music_part}
Rules:
- Only use ids from the list. Never invent stories, facts or links.
- Match interests precisely; a story must actually be about the interest.
- Summaries: one or two short sentences in your own words, based only on the headline and summary given. Don't copy sentences. Neutral tone. If the feed gives little detail, keep it short rather than guessing.
- Prefer reported pieces, analysis and explainers over hot takes and listicles.
- For "national" and "interests_top": if the item you link has no [photo] marker, add "photo_id": the id of another item about the SAME event that has [photo], if there is one.
- [shown before] items already appeared on an earlier page: don't use them again unless an outlet has nothing else. Items marked [n days old] are older pieces from outlets that publish less often; they're fine for the subscriptions roundup, but prefer fresh stories elsewhere.
- "quiet": interests with nothing worth including today.

Return ONLY a JSON object:
{{"national": [{{"id": "s1", "event": "...", "outlets": 9, "photo_id": "s7", "summary": "..."}}],
 "interests_top": [{{"id": "...", "why": "...", "summary": "..."}}],
 "paid": [{{"id": "...", "why": "...", "summary": "..."}}],
 "interests": [{{"title": "...", "items": [{{"id": "...", "summary": "..."}}]}}],
 {sections_json}{music_json}"quiet": ["..."]}}"""

SECTIONS_PART = """
"daily": the reader's daily sections. For each one below, pick its biggest stories of the day, up to the number given, most important first, from any tier (prefer [section] and [free] items, and the most widely covered events). Don't reuse stories from other parts. Use the section's title exactly. For sports sections: real news only (results, match reports, injuries, transfers, coaching, previews, fights), no betting tips, fantasy advice or clickbait; for a team section, include at least one story whenever the list has any real news about that team.
{sections}
"""

MUSIC_PART = """
5. "music": it's Friday, so add a New Music roundup: reviews of NEW albums and EPs (out this week or very recently) in these genres: {genres}. Up to {per} per genre, grouped by genre, using the genre names as titles. Only actual reviews or substantial write-ups of a specific new record, not tour dates, singles, news or lists. Prefer [music] sources (music critics and review sites), then any others. Use a range of critics: no more than 2 reviews from the same outlet in the whole roundup. Add "artist_album": "Artist – Album title" when the headline makes it clear.
"""


def describe_reader(cfg: dict) -> str:
    lines = ["Interests:"] + [f"- {i['name']}" for i in cfg["interests"]]
    lines += ["", "Soccer teams:"] + [f"- {t}" for t in team_names(cfg)]
    if cfg["avoid"]:
        lines += ["", "Avoid:"] + [f"- {a}" for a in cfg["avoid"]]
    if cfg["taste"]:
        lines += ["", "Taste: " + cfg["taste"].strip()]
    return "\n".join(lines)


def describe_items(items: list[Item]) -> str:
    rows = []
    for it in items:
        marks = f" [TOP #{it.national_rank}, {it.coverage} outlets]" if it.national_rank else ""
        if it.shown_before:
            marks += " [shown before]"
        if it.image:
            marks += " [photo]"
        if it.published:
            age = (datetime.now(timezone.utc) - it.published).total_seconds() / 3600
            if age > 36:
                marks += f" [{int(age // 24)} days old]"
        line = f"{it.id} | {it.source} [{it.tier}]{marks} | {it.title}"
        if it.summary:
            line += f" | {it.summary}"
        rows.append(line)
    return "\n".join(rows)


def extract_json(text: str) -> dict:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in model reply")
    return json.loads(text[start : end + 1])


def trim_items(items: list[Item], limit: int) -> list[Item]:
    """Keep the most useful stories: subscriptions, trusted free sources, national
    top stories and section/music/team items first; coverage and web finds last."""
    order = {"paid": 0, "free": 1, "section": 1, "music": 1, "team": 2, "national": 2, "other": 3, "coverage": 4}
    ranked = sorted(items, key=lambda it: (0 if it.national_rank else 1, order.get(it.tier, 5)))
    keep = set(id(it) for it in ranked[:limit])
    return [it for it in items if id(it) in keep]


def choose(items: list[Item], cfg: dict, music: bool = False) -> dict:
    import anthropic

    # Keys that aren't tied to a workspace need the workspace named on each request.
    workspace = (os.environ.get("ANTHROPIC_WORKSPACE_ID") or "").strip()
    client = anthropic.Anthropic(default_headers={"anthropic-workspace-id": workspace} if workspace else None)
    model = os.environ.get("CLAUDE_MODEL") or cfg.get("model") or DEFAULT_MODEL
    paid_names = ", ".join(s["name"] for s in cfg["sources"] if s["type"] == "paid")
    m = cfg.get("music_roundup") or {}
    music_part = MUSIC_PART.format(genres=", ".join(m.get("genres") or []),
                                   per=int(m.get("per_genre") or 3)) if music else ""
    music_json = ('"music": [{{"title": "Punk", "items": [{{"id": "...", "artist_album": "...", '
                  '"summary": "..."}}]}}],\n ').replace("{{", "{").replace("}}", "}") if music else ""
    secs = cfg.get("daily_sections") or []
    sections_part = SECTIONS_PART.format(sections="\n".join(
        f'- "{x["title"]}" (up to {int(x.get("count") or 3)}): {x.get("guidance", "").strip()}' for x in secs)) if secs else ""
    sections_json = '"daily": [{"title": "...", "items": [{"id": "...", "summary": "..."}]}],\n ' if secs else ""
    system = SYSTEM.format(paid_n=cfg["paid_per_source"], paid_names=paid_names,
                           int_n=cfg["interests_roundup_size"], music_part=music_part,
                           music_json=music_json, sections_part=sections_part,
                           sections_json=sections_json)
    last_err = None
    for attempt in range(3):
        # If an attempt fails, the next one sends a shorter list (dropping the
        # least important stories), which also gets around a single odd item.
        keep = items if attempt == 0 else trim_items(items, 380 if attempt == 1 else 260)
        user = describe_reader(cfg) + "\n\nToday's stories:\n" + describe_items(keep)
        try:
            # Streamed, because the SDK refuses long non-streamed requests.
            with client.messages.stream(model=model, max_tokens=24000, system=system,
                                        messages=[{"role": "user", "content": user}]) as stream:
                msg = stream.get_final_message()
            text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
            usage = getattr(msg, "usage", None)
            print(f"Claude attempt {attempt + 1}: {len(keep)} stories, stop_reason={msg.stop_reason}, "
                  f"blocks={[getattr(b, 'type', '?') for b in msg.content]}, "
                  f"tokens in/out={getattr(usage, 'input_tokens', '?')}/{getattr(usage, 'output_tokens', '?')}")
            if not text.strip():
                raise ValueError(f"empty reply (stop_reason={msg.stop_reason})")
            try:
                return extract_json(text)
            except ValueError:
                print("Reply began: " + text[:300].replace("\n", " "))
                raise
        except anthropic.APIStatusError as ex:
            if ex.status_code < 500 and ex.status_code != 429:
                raise SystemExit(f"Claude API refused the request: {ex.message}")
            print(f"Claude attempt {attempt + 1} failed: HTTP {ex.status_code} {ex.message}"[:300])
            last_err = ex
            time.sleep(10 * (attempt + 1))
        except Exception as ex:  # network hiccup or malformed JSON
            print(f"Claude attempt {attempt + 1} failed: {type(ex).__name__}: {ex}"[:300])
            last_err = ex
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Claude didn't return a usable digest: {last_err}")


# ── The 100 ───────────────────────────────────────────────────
# Twice a week, 100 one-line items from everything gathered since the last
# edition (the saved daily story pools), plus regional world feeds.

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def hundred_day(cfg: dict, today) -> bool:
    h = cfg.get("the_100") or {}
    return WEEKDAYS[today.weekday()] in (h.get("days") or [])


def hundred_dates(cfg: dict, today) -> list:
    """Issue dates this edition covers: the day after the last edition through today.
    (Each issue holds the previous day's news, so Monday's Sat-Mon issues cover Fri-Sun.)"""
    days = [WEEKDAYS.index(d) for d in (cfg.get("the_100") or {}).get("days") or []]
    back = 1
    while back < 8 and today.fromordinal(today.toordinal() - back).weekday() not in days:
        back += 1
    return [today.fromordinal(today.toordinal() - k) for k in range(back - 1, -1, -1)]


def hundred_feeds(cfg: dict, hours: float) -> list[Feed]:
    h = cfg.get("the_100") or {}
    feeds = []
    for src in h.get("sources") or []:
        for url in src.get("feeds") or []:
            feeds.append(Feed(url=url, source=src["name"], tier="other", lookback_hours=hours,
                              topic=src.get("region", "")))
    for q in h.get("searches") or []:
        days = max(1, round(hours / 24))
        feeds.append(Feed(url=f"https://news.google.com/rss/search?q={quote_plus(f'{q} when:{days}d')}&hl=en-US&gl=US&ceid=US:en",
                          source="Google News", tier="other",
                          is_search=True, lookback_hours=hours, topic=""))
    return feeds


def hundred_rows(cfg: dict, today, today_pool: list[Item], extra: list[Item]) -> list[dict]:
    """Every story from the covered days, minus sports and music, one per headline."""
    rows = []
    root = archive_dir() or (HERE / "archive")
    for d in hundred_dates(cfg, today)[:-1]:
        f = root / "pool" / f"{d.isoformat()}.json"
        try:
            rows += json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print(f"The 100: no saved pool for {d}")
    for it in list(today_pool) + list(extra):
        rows.append({"title": it.title, "source": it.source, "link": it.link, "tier": it.tier,
                     "topic": it.topic, "rank": it.national_rank, "coverage": it.coverage,
                     "summary": it.summary[:240]})
    sports = {str(x.get("title")) for x in cfg.get("daily_sections") or [] if str(x.get("tab", "")).lower() == "sports"}
    seen, out = set(), []
    for r in rows:
        if r.get("tier") in ("music", "team") or r.get("topic") in sports:
            continue
        key = re.sub(r"[^a-z0-9]+", " ", str(r.get("title", "")).lower()).strip()[:90]
        if not key or key in seen or r.get("link") in seen:
            continue
        seen.update({key, r.get("link")})
        out.append(r)
    # Widely covered stories first, so a trim keeps them.
    out.sort(key=lambda r: (-(int(r.get("coverage") or 0)), 0 if r.get("rank") else 1))
    limit = int((cfg.get("the_100") or {}).get("max_stories") or 3000)
    return out[:limit]


def previous_hundred(cfg: dict, today) -> list[str]:
    """The lines of the last edition of The 100, read from its saved issue page."""
    last = hundred_dates(cfg, today)[0]
    last = last.fromordinal(last.toordinal() - 1)
    root = archive_dir() or (HERE / "archive")
    try:
        page = (root / "issues" / f"{last.isoformat()}.html").read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for ol in re.findall(r'<ol class="hundred">(.*?)</ol>', page, flags=re.S):
        out += [html.unescape(re.sub(r"<[^>]+>", "", a)) for a in re.findall(r"<a [^>]*>(.*?)</a>", ol, flags=re.S)]
    return out


HUNDRED_SYSTEM = """You are assembling "The 100": exactly 100 one-line items covering what happened in the world over the past few days, for one curious, well-read reader. You get a numbered list of headlines gathered over those days.

Sort the 100 into these sections, in this order: {sections}. The split doesn't have to be even: give more items where more happened, but try to have at least one in every section when the list allows (Antarctica may be thin; use science or climate news set there). Place each item by where it happened; arts, science and technology, and animal stories go in their own sections wherever they happened. Middle East goes in Asia; Central America and the Caribbean in North America; Australia, New Zealand and the Pacific in Oceania; Russia in Europe.

Rules:
- No sports at all.
- One item per story: merge duplicates and follow-ups on the same subject (two items about one film, one quake or one trial are one item), picking the most informative headline's id.
- If the message lists the previous edition, don't repeat those stories; include one again only for a major new development, and then say what's new.
- Prefer real news with consequences, then the genuinely interesting; skip listicles, ads, horoscopes, podcasts, live blogs about nothing, and opinion pieces.
- Each line is your own plain, specific sentence of at most about 20 words saying what happened (who, what, where), not a copy of the headline. No editorializing.
- Use only facts in the headline and summary; don't add any.

Reply with JSON only:
{{"sections": [{{"title": "Africa", "items": [{{"id": "h12", "line": "..."}}]}}]}}"""


def choose_hundred(rows: list[dict], cfg: dict, dates: list) -> list[dict]:
    import anthropic
    h = cfg.get("the_100") or {}
    sections = h.get("sections") or []
    workspace = (os.environ.get("ANTHROPIC_WORKSPACE_ID") or "").strip()
    client = anthropic.Anthropic(default_headers={"anthropic-workspace-id": workspace} if workspace else None)
    model = os.environ.get("CLAUDE_MODEL") or cfg.get("model") or DEFAULT_MODEL
    span = f"{dates[0].strftime('%A, %B %-d')} to {dates[-1].strftime('%A, %B %-d')}"
    lines = []
    for n, r in enumerate(rows, 1):
        summ = str(r.get("summary") or "").replace("\n", " ")[:120]
        lines.append(f"h{n} | {r.get('source', '')} | {r.get('title', '')}" + (f" | {summ}" if summ else ""))
    user = f"Headlines gathered for the issues of {span}:\n" + "\n".join(lines)
    prev = previous_hundred(cfg, dates[-1])
    if prev:
        user = ("Already in the previous edition (don't repeat):\n" + "\n".join(f"- {x}" for x in prev)
                + "\n\n" + user)
    print(f"The 100: previous edition has {len(prev)} lines")
    system = HUNDRED_SYSTEM.format(sections=", ".join(sections))
    best: list[dict] = []
    for attempt in range(2):
        try:
            with client.messages.stream(model=model, max_tokens=32000, system=system,
                                        messages=[{"role": "user", "content": user}]) as stream:
                msg = stream.get_final_message()
            text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
            usage = getattr(msg, "usage", None)
            print(f"The 100: Claude attempt {attempt + 1}: {len(rows)} stories, stop_reason={msg.stop_reason}, "
                  f"tokens in/out={getattr(usage, 'input_tokens', '?')}/{getattr(usage, 'output_tokens', '?')}")
            plan = extract_json(text)
            out, used = [], set()
            for g in plan.get("sections") or []:
                picked = []
                for x in g.get("items") or []:
                    m = re.fullmatch(r"h(\d+)", str(x.get("id", "")).strip())
                    if not m or not (0 < int(m.group(1)) <= len(rows)) or m.group(1) in used:
                        continue
                    used.add(m.group(1))
                    r = rows[int(m.group(1)) - 1]
                    picked.append({"line": str(x.get("line") or r.get("title", ""))[:220],
                                   "link": r.get("link", ""), "source": r.get("source", "")})
                if picked:
                    out.append({"title": str(g.get("title", ""))[:40], "items": picked})
            n = sum(len(g["items"]) for g in out)
            if n > sum(len(g["items"]) for g in best):
                best = out
            if n >= 90:
                return out
            raise ValueError(f"only {n} usable items")
        except Exception as ex:
            print(f"The 100: attempt {attempt + 1} failed: {ex}")
            time.sleep(5)
    # A short edition beats none; a near-empty one isn't worth a tab.
    return best if sum(len(g["items"]) for g in best) >= 30 else []


def hundred_html(groups: list[dict], dates: list) -> str:
    n, inner = 0, []
    for g in groups:
        lis = []
        for x in g["items"]:
            n += 1
            lis.append(f'<li value="{n}">{ext_link(x["link"], x["line"])} <span class="src">{esc(x["source"])}</span></li>')
        inner.append(f'<h3 class="group">{esc(g["title"])}</h3><ol class="hundred">{"".join(lis)}</ol>')
    covers = (f"{(dates[0].fromordinal(dates[0].toordinal() - 1)).strftime('%A')} to "
              f"{(dates[-1].fromordinal(dates[-1].toordinal() - 1)).strftime('%A')}") if dates else ""
    return (f'<p class="note" style="margin-top:0">{n} things that happened, {esc(covers)}. '
            "Lines written by Claude from the headlines; links go to the original stories.</p>" + "".join(inner))


def group_paid(paid: list[dict], items: list[Item], cfg: dict, used_ids: set[str]) -> list[dict]:
    """Up to N stories per subscription, in the order the subscriptions are listed.
    A subscription with new stories that the AI skipped still gets its newest one."""
    per = int(cfg["paid_per_source"])
    out = []
    for s in (s for s in cfg["sources"] if s["type"] == "paid"):
        picked = [x for x in paid if x["item"].source == s["name"]][:per]
        if not picked:
            fresh = sorted((it for it in items if it.source == s["name"] and it.tier == "paid"
                            and it.id not in used_ids),
                           key=lambda it: (not it.shown_before,
                                           it.published or datetime.min.replace(tzinfo=timezone.utc)),
                           reverse=True)
            if fresh:
                used_ids.add(fresh[0].id)
                picked = [{"item": fresh[0], "label": "", "note": "", "summary": ""}]
        if picked:
            out.append({"title": s["name"], "home": s.get("home", ""), "items": picked})
    return out


def resolve(plan: dict, items: list[Item], cfg: dict | None = None) -> dict:
    """Swap ids for real stories and drop anything made up or repeated."""
    by_id = {it.id: it for it in items}
    used: set[str] = set()

    def pick(entry, only_tier: str | None = None):
        if not isinstance(entry, dict):
            return None
        it = by_id.get(str(entry.get("id", "")))
        if not it or it.id in used or (only_tier and it.tier != only_tier):
            return None
        used.add(it.id)
        label = entry.get("why") or entry.get("event") or ""
        outlets = entry.get("outlets")
        note = f"{int(outlets)} outlets" if isinstance(outlets, (int, float)) and outlets > 1 else ""
        photo = it.image
        if not photo:
            other = by_id.get(str(entry.get("photo_id", "")))
            photo = other.image if other else ""
        return {"item": it, "label": str(label)[:60], "note": note, "photo": photo,
                "summary": str(entry.get("summary", "")).strip()[:400]}

    def many(entries, limit, only_tier=None):
        out = []
        for e in entries or []:
            x = pick(e, only_tier)
            if x:
                out.append(x)
            if len(out) >= limit:
                break
        return out

    national = many(plan.get("national"), 3)
    interests_top = many(plan.get("interests_top"), 3)
    daily = []
    for g in plan.get("daily") or []:
        if isinstance(g, dict):
            picked = many(g.get("items"), 6)
            if picked:
                daily.append({"title": str(g.get("title", ""))[:40], "items": picked})
    paid = many(plan.get("paid"), 60, only_tier="paid")
    groups = []
    for g in plan.get("interests") or []:
        if not isinstance(g, dict):
            continue
        picked = many(g.get("items"), 6)
        if picked:
            groups.append({"title": str(g.get("title", "More"))[:60], "items": picked})
    music = []
    for g in plan.get("music") or []:
        if not isinstance(g, dict):
            continue
        picked = many(g.get("items"), 4)
        for x in picked:
            src = next((e for e in g.get("items") or [] if isinstance(e, dict) and str(e.get("id")) == x["item"].id), {})
            x["label"] = str(src.get("artist_album", ""))[:90]
        if picked:
            music.append({"title": str(g.get("title", "Music"))[:40], "items": picked})
    quiet = [str(q) for q in (plan.get("quiet") or [])][:15]
    paid_groups = group_paid(paid, items, cfg, used) if cfg else [{"title": "", "home": "", "items": paid}]
    return {"national": national, "interests_top": interests_top,
            "paid": [x for g in paid_groups for x in g["items"]], "paid_groups": paid_groups,
            "groups": groups, "daily": daily, "music": music, "quiet": quiet}


# ── The page ───────────────────────────────────────────────────

CSS = """
:root{color-scheme:light dark;--bg:#fff;--ink:#15171a;--soft:#5b6068;--hair:#dcdee2;--acc:#1f47c8;--tag:#eef2fd;--new:#8a4b00;--newbg:#fff3e0}
@media(prefers-color-scheme:dark){:root{--bg:#121417;--ink:#eceef1;--soft:#a2a8b1;--hair:#2c3036;--acc:#8eaaff;--tag:#1c2440;--new:#ffc46b;--newbg:#3a2a12}}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 "Public Sans",system-ui,-apple-system,"Segoe UI",sans-serif}
a{color:inherit}
.wrap{max-width:1100px;margin:0 auto;padding:0 max(4vw,16px) 40px}
header{padding:18px 0 8px;display:flex;flex-wrap:wrap;gap:6px 24px;align-items:flex-start;justify-content:space-between}
.mast{display:flex;align-items:flex-end;gap:14px}
.mascot{width:clamp(84px,13vw,132px);height:auto;display:block;margin-bottom:-4px}
@media(prefers-color-scheme:dark){.mascot{filter:brightness(1.25)}}
h1{font:700 clamp(34px,6vw,54px)/1 "Newsreader",Georgia,serif;margin:0;letter-spacing:-.01em}
.mast{padding-top:6px}
.issue{font:700 16px/1.2 "Newsreader",Georgia,serif;font-variant:small-caps;letter-spacing:.05em;color:var(--ink);text-align:right;padding:8px 0 0;border-top:1px solid var(--ink)}
.tabs{position:sticky;top:0;z-index:5;display:flex;gap:4px;overflow-x:auto;background:var(--bg);border-bottom:1px solid var(--ink);padding:8px 0;margin-bottom:4px}
.tabs a{flex:none;padding:8px 14px;min-height:40px;display:inline-flex;align-items:center;border-radius:4px;text-decoration:none;font-weight:700;font-size:15px;color:var(--soft)}
.tabs a.on{background:var(--ink);color:var(--bg)}
.pane{display:none}.pane.on{display:block}
.inside{border-bottom:1px solid var(--ink);padding:4px 0 14px}
.hundred{padding-left:2.2em;margin:4px 0 14px}.hundred li{margin:5px 0;line-height:1.4}.hundred .src{color:var(--soft);font-size:.8em}
.fact{display:flex;gap:16px;align-items:flex-start;background:var(--tag);padding:14px;border-radius:6px;margin:10px 0 18px}
.fact h3.group{margin-top:0}.fact p{margin:6px 0}.fact-img{width:140px;max-width:35%;height:auto;border-radius:4px;flex:none}
.inside-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr));gap:10px 28px}
.inside-tab>a{font:700 20px "Newsreader",Georgia,serif;text-decoration:none;color:var(--acc)}
.inside-tab ul{list-style:none;margin:6px 0 0;padding:0}.inside-tab li{font-size:15px;padding:4px 0;border-top:1px solid var(--hair)}
.inside-tab .sec{font-weight:700;color:var(--soft);font-size:13px;margin-right:4px}
.date a.past{color:var(--acc);font-weight:600;text-decoration:none}
.issues{list-style:none;margin:10px 0;padding:0}.issues li{padding:10px 0;border-top:1px solid var(--hair);display:flex;gap:14px;flex-wrap:wrap;align-items:baseline}
.issues a{font:700 19px "Newsreader",Georgia,serif;text-decoration:none}.issues span{color:var(--soft);font-size:14px}
.date{color:var(--soft);font-size:14px;border-top:1px solid var(--ink);border-bottom:4px double var(--ink);padding:7px 0 9px}.date b{color:var(--ink)}
@media(max-width:600px){header{flex-direction:column-reverse;gap:8px}.issue{border-top:0;padding:0;text-align:left}}
.top{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:0 36px;padding:8px 0 18px;border-bottom:1px solid var(--ink)}
.top section+section{border-left:1px solid var(--hair);padding-left:36px}
h2{font:700 13px/1.2 "Public Sans",system-ui,sans-serif;letter-spacing:.02em;color:var(--soft);margin:18px 0 4px}
.top h2{color:var(--acc)}
h3.group{font:700 22px/1.15 "Newsreader",Georgia,serif;margin:22px 0 2px}
.roundup{padding:6px 0 18px;border-bottom:1px solid var(--ink)}
.roundup>h2.big{font:700 28px/1.1 "Newsreader",Georgia,serif;color:var(--ink);letter-spacing:0;margin:22px 0 4px}
.story{padding:14px 0;border-top:1px solid var(--hair)}
h2+.story,h3+.story,.scores+.story{border-top:0}
.story h4{font:700 19px/1.25 "Newsreader",Georgia,serif;margin:4px 0 6px;text-wrap:balance}
.top .story h4{font-size:22px}
.photo{display:block;margin:4px 0 10px;aspect-ratio:16/9;overflow:hidden;border-radius:3px;background:var(--hair)}
.photo img{width:100%;height:100%;object-fit:cover;display:block}
.column{margin:18px 0 4px;padding:6px 20px 12px;border:1px solid var(--ink);border-top:4px solid var(--ink)}
.column>h2.big{font:700 26px/1.1 "Newsreader",Georgia,serif;color:var(--ink);margin:14px 0 6px}
.colsrc{font:400 15px "Public Sans",system-ui,sans-serif;color:var(--soft)}
.column ul{list-style:none;margin:0;padding:0}
.column li{padding:10px 0;border-top:1px solid var(--hair)}.column li:first-child{border-top:0}
.column h4{font:700 19px/1.25 "Newsreader",Georgia,serif;margin:0 0 4px}.column h4 a{text-decoration:none}
.comic{padding:4px 0 14px;border-top:1px solid var(--hair)}.comic:first-of-type{border-top:0}
.comic h4{font:700 19px/1.25 "Newsreader",Georgia,serif;margin:0 0 8px}.comic h4 a{text-decoration:none}
.comic h4 .new{font:700 12px "Public Sans",system-ui,sans-serif;vertical-align:middle}
.strip{display:block;background:#fff;padding:8px;border-radius:3px;max-width:740px}
.strip img{max-width:100%;height:auto;display:block;margin:0 auto}
.strip.preview{max-width:360px;padding:0;background:none}
.otd{list-style:none;margin:6px 0 0;padding:0}
.otd li{display:grid;grid-template-columns:4.2em minmax(0,1fr);gap:10px;padding:9px 0;border-top:1px solid var(--hair);font-size:15px}
.otd li:first-child{border-top:0}
.otd .year{font:700 18px/1.2 "Newsreader",Georgia,serif}
.otd a{text-decoration:none}.otd a:hover{text-decoration:underline}
.caption{font-size:14px;color:var(--soft);font-style:italic;max-width:740px;margin:8px 0 0}
.story h4 a{text-decoration:none}.story h4 a:hover{text-decoration:underline}
.story p{margin:0 0 6px;font-size:15px}
.meta{font-size:13px;color:var(--soft);display:flex;flex-wrap:wrap;gap:4px 8px;align-items:center}
.meta a{color:var(--acc);font-weight:600;text-decoration:none}
.label{font-weight:600;color:var(--acc);background:var(--tag);padding:1px 7px;border-radius:3px}
.count{color:var(--soft)}
.new{font-weight:700;color:var(--new);background:var(--newbg);padding:1px 7px;border-radius:3px}
.scores{width:100%;border-collapse:collapse;font-size:14px;margin:8px 0 6px}
.scores th,.scores td{text-align:left;padding:8px 6px;border-top:1px solid var(--hair);vertical-align:top}
.scores th{font-size:12px;color:var(--soft);border-top:0}
.subs{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}
.subs a{display:inline-flex;align-items:center;min-height:40px;padding:0 14px;border:1px solid var(--ink);border-radius:4px;text-decoration:none;font-weight:600;font-size:14px}
.note{font-size:13px;color:var(--soft);margin:14px 0 0}
a:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
@media(max-width:760px){.top{grid-template-columns:minmax(0,1fr)}.top section+section{border-left:0;padding-left:0;border-top:1px solid var(--ink);margin-top:10px}}
@media(max-width:560px){.scores thead{display:none}.scores tr{display:block;padding:8px 0;border-top:1px solid var(--hair)}.scores td{display:block;border:0;padding:1px 0}.scores td:first-child{font-weight:700}}
"""


def esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def safe_url(u: str) -> str:
    return esc(u) if str(u).startswith(("http://", "https://")) else "#"


def ext_link(url: str, text: str, cls: str = "") -> str:
    c = f' class="{cls}"' if cls else ""
    return f'<a href="{safe_url(url)}" target="_blank" rel="noopener noreferrer"{c}>{esc(text)}</a>'


def story_html(x: dict, photo: bool = False) -> str:
    it: Item = x["item"]
    img = ""
    picture = x.get("photo") or it.image
    if photo and picture:
        img = (f'<a class="photo" href="{safe_url(it.link)}" target="_blank" rel="noopener noreferrer" tabindex="-1">'
               f'<img src="{safe_url(picture)}" alt="" loading="lazy" referrerpolicy="no-referrer" '
               'onerror="this.parentNode.remove()"></a>')
    badges = []
    if x["label"]:
        badges.append(f'<span class="label">{esc(x["label"])}</span>')
    if x.get("note"):
        badges.append(f'<span class="count" title="Outlets covering this story">{esc(x["note"])}</span>')
    if it.tier == "other":
        badges.append('<span class="new" title="Not one of your listed sources">New source</span>')
    summary = f"<p>{esc(x['summary'])}</p>" if x["summary"] else ""
    return (f'<article class="story">{img}<h4>{ext_link(it.link, it.title)}</h4>{summary}'
            f'<div class="meta">{ext_link(it.link, it.source + " →")}{"".join(badges)}</div></article>')


def scores_html(scores: list[dict]) -> str:
    rows = "".join(f"<tr><td>{esc(s['name'])}</td><td>{esc(s['last']) or '—'}</td><td>{esc(s['next']) or '—'}</td></tr>"
                   for s in scores)
    return (f'<table class="scores"><thead><tr><th>Team</th><th>Last result</th><th>Next match</th></tr></thead>'
            f"<tbody>{rows}</tbody></table>")


def page_shell(title: str, date_line: str, body: str, issue: str = "") -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>{esc(title)}</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Newsreader:opsz,wght@6..72,700&family=Public+Sans:wght@400;600;700&display=swap" rel="stylesheet">
<style>{CSS}</style></head>
<body><div class="wrap"><header><div class="mast">{mascot_html()}<h1>{esc(title)}</h1></div>{f'<div class="issue">{esc(issue)}</div>' if issue else ""}</header>
<div class="date">{date_line}</div>
{body}</div></body></html>"""


def roman(n: int) -> str:
    out = ""
    for value, numeral in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
                           (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= value:
            out += numeral
            n -= value
    return out


def issue_label(cfg: dict, now_local: datetime) -> str:
    """Old-paper style: "Vol. I, No. 1". One issue a day; a new volume each year."""
    first = cfg.get("first_issue")
    if not first:
        return ""
    first = datetime.fromisoformat(str(first)).date()
    today = now_local.date()
    number = (today - first).days + 1
    if number < 1:
        return "Preview edition"
    volume = today.year - first.year + (1 if (today.month, today.day) >= (first.month, first.day) else 0)
    return f"Vol. {roman(max(volume, 1))}, No. {number}"


TAB_SCRIPT = """<noscript><style>.pane{display:block!important}.tabs{display:none}</style></noscript>
<script>{
const panes=[...document.querySelectorAll('.pane')],links=[...document.querySelectorAll('.tabs a')];
function show(){const want=(location.hash||'#front').slice(1);const name=panes.some(p=>p.dataset.pane===want)?want:'front';
panes.forEach(p=>p.classList.toggle('on',p.dataset.pane===name));
links.forEach(a=>a.classList.toggle('on',a.dataset.tab===name));}
window.addEventListener('hashchange',()=>{show();window.scrollTo(0,0);});show();
}</script>"""


def render_page(d: dict, cfg: dict, now_local: datetime, n_items: int, problems: list[str],
                scores: list[dict], columns: list[dict] | None = None,
                comics: list[dict] | None = None, history: dict | None = None,
                animal_fact: dict | None = None, hundred: dict | None = None) -> str:
    date = now_local.strftime("%A, %B ") + str(now_local.day) + now_local.strftime(", %Y")
    count = (len(d["national"]) + len(d["interests_top"]) + len(d["paid"])
             + sum(len(g["items"]) for g in d["groups"]))
    parts = ['<div class="top">',
             '<section><h2>Top stories nationwide</h2>' + "".join(story_html(x, photo=True) for x in d["national"]) + "</section>",
             '<section><h2>Top from your interests</h2>' + "".join(story_html(x, photo=True) for x in d["interests_top"]) + "</section>",
             "</div>"]
    for col in columns or []:
        rows = []
        for x in col["items"]:
            it = x["item"]
            when = it.published.astimezone(now_local.tzinfo) if it.published else None
            date_txt = f"{when.strftime('%b')} {when.day}" if when else ""
            new = '<span class="new">New</span>' if x["new"] else ""
            rows.append(f'<li><h4>{ext_link(it.link, it.title)}</h4>'
                        f'<div class="meta"><span>{esc(date_txt)}</span>{new}</div></li>')
        if not rows:
            continue  # nothing new from this writer today
        if col.get("subtitle"):
            src = f' <span class="colsrc">{esc(col["subtitle"])}</span>'
        else:
            src = f' <span class="colsrc">in {esc(col["source"])}</span>' if col["source"] else ""
        parts.append(f'<section class="column"><h2 class="big">{esc(col["title"])}{src}</h2>'
                     f'<ul>{"".join(rows)}</ul></section>')
    if d["paid"]:
        inner = []
        for g in d["paid_groups"]:
            if g["title"]:
                inner.append(f'<h3 class="group">{esc(g["title"])}</h3>')
            inner += [story_html(x) for x in g["items"]]
        parts.append('<section class="roundup"><h2 class="big">From your subscriptions</h2>'
                     + "".join(inner) + "</section>")
    groups = list(d["groups"])
    tab_of = {str(x.get("title", "")): str(x.get("tab") or "") for x in cfg.get("daily_sections") or []}
    tab_names = []
    for x in cfg.get("daily_sections") or []:
        if x.get("tab") and x["tab"] not in tab_names:
            tab_names.append(x["tab"])
    order = [str(t) for t in cfg.get("tabs") or []]
    tab_names.sort(key=lambda t: order.index(t) if t in order else len(order))
    sports_tab = next((t for t in tab_names if t.lower() == "sports"), None)
    if scores and not sports_tab and not any(g["title"].strip().lower() == "soccer" for g in groups):
        groups.append({"title": "Soccer", "items": []})
    inner = []
    for g in groups:
        inner.append(f'<h3 class="group">{esc(g["title"])}</h3>')
        if scores and not sports_tab and g["title"].strip().lower() == "soccer":
            inner.append(scores_html(scores))
        inner += [story_html(x) for x in g["items"]]
    if d["quiet"]:
        inner.append(f'<p class="note">Quiet today: {esc(", ".join(d["quiet"]))}.</p>')
    parts.append('<section class="roundup"><h2 class="big">Your interests</h2>' + "".join(inner) + "</section>")

    by_title = {g["title"]: g for g in d.get("daily") or []}
    for g in d.get("daily") or []:
        if tab_of.get(g["title"]):
            continue  # shown on its own tab
        parts.append(f'<section class="roundup"><h2 class="big">{esc(g["title"])}</h2>'
                     + "".join(story_html(x, photo=(i == 0)) for i, x in enumerate(g["items"])) + "</section>")
    if d.get("music"):
        inner = []
        for g in d["music"]:
            inner.append(f'<h3 class="group">{esc(g["title"])}</h3>')
            inner += [story_html(x) for x in g["items"]]
        parts.append('<section class="roundup"><h2 class="big">New Music Friday</h2>'
                     '<p class="note" style="margin-top:0">Reviews of this week\'s new records.</p>'
                     + "".join(inner) + "</section>")
    parts.append(history_html(history or {}, now_local.date()))
    parts.append(comics_html(comics or [], cfg))
    paid_sources = [s for s in cfg["sources"] if s["type"] == "paid"]
    links = "".join(ext_link(s.get("home") or (s.get("feeds") or ["#"])[0], s["name"]) for s in paid_sources)
    foot = f'<section><h2>Your subscriptions</h2><div class="subs">{links}</div>'
    if problems:
        foot += f'<p class="note">Feeds that didn\'t load today: {esc("; ".join(problems))}.</p>'
    foot += ('<p class="note">Picked and summarized by Claude from your feeds. “New source” marks outlets '
             "that aren't on your list yet.</p></section>")
    parts.append(foot)

    # Tabs: the front page, plus one pane per tab named in the daily sections.
    panes = []
    teasers = []
    for tab in tab_names:
        slug = re.sub(r"[^a-z0-9]+", "-", tab.lower()).strip("-")
        inner = []
        if tab == sports_tab and scores:
            inner.append('<h3 class="group">Scores and fixtures</h3>' + scores_html(scores))
        fact_tab = str((cfg.get("animal_fact") or {}).get("tab") or "")
        has_fact = bool(animal_fact) and tab == fact_tab
        if has_fact:
            inner.append(animal_fact_html(animal_fact))
        heads = []
        for x in cfg.get("daily_sections") or []:
            g = by_title.get(x.get("title"))
            if x.get("tab") != tab or not g or not g["items"]:
                continue
            inner.append(f'<h3 class="group">{esc(g["title"])}</h3>')
            inner += [story_html(y, photo=(i == 0 and not heads)) for i, y in enumerate(g["items"])]
            heads += [(g["title"], g["items"][0])]
        count += sum(len(by_title[x["title"]]["items"]) for x in cfg.get("daily_sections") or []
                     if x.get("tab") == tab and x.get("title") in by_title)
        if not inner:
            inner.append('<p class="note">Nothing in this section today.</p>')
        panes.append((slug, tab, f'<section class="roundup"><h2 class="big">{esc(tab)}</h2>{"".join(inner)}</section>'))
        if heads or has_fact:
            lines = "".join(f'<li><span class="sec">{esc(t)}</span> {esc(y["item"].title)}</li>' for t, y in heads[:3])
            if has_fact:
                lines += f'<li><span class="sec">Animal of the day</span> {esc(animal_fact["name"])}</li>'
            teasers.append(f'<div class="inside-tab"><a href="#{slug}">{esc(tab)} →</a><ul>{lines}</ul></div>')
    if hundred and hundred.get("groups"):
        title = hundred.get("title") or "The 100"
        panes.insert(0, ("the-100", title, f'<section class="roundup"><h2 class="big">{esc(title)}</h2>'
                      + hundred_html(hundred["groups"], hundred.get("dates") or []) + "</section>"))
        lines = "".join(f'<li><span class="sec">{esc(g["title"])}</span> {esc(g["items"][0]["line"])}</li>'
                        for g in hundred["groups"][:2])
        teasers.insert(0, f'<div class="inside-tab"><a href="#the-100">{esc(title)} →</a><ul>{lines}</ul></div>')
    if panes:
        inside = (f'<section class="inside"><h2>Inside today</h2><div class="inside-grid">{"".join(teasers)}</div></section>'
                  if teasers else "")
        # The index goes right after the two columns of top stories.
        parts.insert(parts.index("</div>") + 1, inside)
        nav = '<nav class="tabs" aria-label="Sections"><a href="#front" data-tab="front">Front page</a>' + "".join(
            f'<a href="#{slug}" data-tab="{slug}">{esc(name)}</a>' for slug, name, _ in panes) + "</nav>"
        body = (nav + '<div class="pane" data-pane="front">' + "\n".join(parts) + "</div>"
                + "".join(f'<div class="pane" data-pane="{slug}">{html_}</div>' for slug, _, html_ in panes)
                + TAB_SCRIPT)
    else:
        body = "\n".join(parts)
    date_line = (f"<b>{esc(date)}</b> · {count} stories picked from {n_items} new"
                 ' · <a class="past" href="issues/">Past issues</a>')
    return page_shell(cfg["title"], date_line, body, issue_label(cfg, now_local))


def mascot_html() -> str:
    """Lenny, if assets/lenny.png is in the repo."""
    if (HERE / "assets" / "lenny.png").exists():
        return '<img class="mascot" src="lenny.png" alt="Lenny the lemur" width="132">'
    return ""


def write_site(name: str, content: str) -> Path:
    SITE.mkdir(exist_ok=True)
    assets = HERE / "assets"
    if assets.is_dir():
        for f in assets.iterdir():
            if f.is_file():
                shutil.copyfile(f, SITE / f.name)
    path = SITE / name
    path.write_text(content, encoding="utf-8")
    return path


# ── Archive of past issues (kept on the repo's "archive" branch) ──

def archive_dir() -> Path | None:
    d = os.environ.get("ARCHIVE_DIR")
    return (HERE / d) if d else None


def archive_issue(page: str, cfg: dict, now_local: datetime, pool: list[Item]) -> None:
    """Save today's page and today's full story pool, and rebuild the list of issues."""
    root = archive_dir()
    if not root:
        return
    day = now_local.date().isoformat()
    issues = root / "issues"
    issues.mkdir(parents=True, exist_ok=True)
    # The saved copy lives one folder down, so point its links back up.
    copy = page.replace('src="lenny.png"', 'src="../lenny.png"').replace('href="issues/"', 'href="./"')
    (issues / f"{day}.html").write_text(copy, encoding="utf-8")
    # Every story gathered today, for The 100 and anything else that looks back.
    pooldir = root / "pool"
    pooldir.mkdir(parents=True, exist_ok=True)
    rows = [{"title": it.title, "source": it.source, "link": it.link, "tier": it.tier, "topic": it.topic,
             "published": it.published.isoformat() if it.published else "",
             "rank": it.national_rank, "coverage": it.coverage, "summary": it.summary[:240]}
            for it in pool]
    (pooldir / f"{day}.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    # The list of past issues, newest first.
    days = sorted((f.stem for f in issues.glob("????-??-??.html")), reverse=True)
    items = []
    for d in days:
        dt = datetime.fromisoformat(d)
        label = issue_label(cfg, dt)
        items.append(f'<li><a href="{esc(d)}.html">{esc(dt.strftime("%A, %B ") + str(dt.day) + dt.strftime(", %Y"))}</a>'
                     f"<span>{esc(label)}</span></li>")
    body = f'<section class="roundup"><h2 class="big">Past issues</h2><ul class="issues">{"".join(items)}</ul>' \
           '<p class="note"><a href="../">Back to today\'s paper</a></p></section>'
    index = page_shell(cfg["title"], "Every issue since the archive began", body)
    index = index.replace('src="lenny.png"', 'src="../lenny.png"')
    (issues / "index.html").write_text(index, encoding="utf-8")
    print(f"Archived {day}: page and {len(rows)} stories; {len(days)} issues in the archive.")


# ── Notifying ──────────────────────────────────────────────────

def page_url(name: str = "") -> str:
    base = (os.environ.get("PAGE_URL") or "").rstrip("/")
    return f"{base}/{name}" if base else ""


def notify(title: str, message: str, click: str) -> None:
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        print("NTFY_TOPIC not set; skipping the push notification.")
        return
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    headers = {"Title": title.encode("utf-8"), "Tags": "newspaper"}
    if click:
        headers["Click"] = click
    r = requests.post(f"{server}/{topic}", data=message.encode("utf-8"), timeout=20, headers=headers)
    r.raise_for_status()


PENDING = HERE / "notification.json"


def queue_notification(title: str, message: str, page: str) -> None:
    """Saved now, sent by `--notify` once the page is live."""
    PENDING.write_text(json.dumps({"title": title, "message": message, "page": page}), encoding="utf-8")


def send_pending() -> int:
    if not PENDING.exists():
        print("No notification waiting.")
        return 0
    n = json.loads(PENDING.read_text(encoding="utf-8"))
    notify(n["title"], n["message"], page_url(n["page"]))
    print("Notification sent.")
    return 0


# ── Feed check ─────────────────────────────────────────────────

def run_check(cfg: dict, dry_run: bool) -> int:
    since = datetime.now(timezone.utc) - timedelta(hours=cfg["lookback_hours"])
    feeds = [f for f in build_feeds(cfg, music=True) if not f.is_search]
    results = fetch_all(feeds, since)
    broken = sum(not r.ok for r in results)
    rows = []
    for r in results:
        newest = r.newest.strftime("%b %d, %H:%M UTC") if r.newest else "—"
        state = "OK" if r.ok else r.status
        print(f"{'OK ' if r.ok else 'BAD'} {r.feed.source:22} {len(r.items):3} new  {newest:18} {r.feed.url}"
              + ("" if r.ok else f"  ({r.status})"))
        rows.append(f"<tr><td>{'✅' if r.ok else '❌'} {esc(state)}</td><td>{esc(r.feed.source)}</td>"
                    f"<td>{len(r.items)}</td><td>{esc(newest)}</td><td style='word-break:break-all'>{esc(r.feed.url)}</td></tr>")
    h = fetch_history(cfg, datetime.now(ZoneInfo(cfg["timezone"])).date())
    print(f"HISTORY NYT: {h['nyt'].title if h['nyt'] else 'not found'} | Wikipedia: {len(h['events'])} events"
          + "".join(f" | {e['year']}: {e['text'][:60]}" for e in h["events"]))
    for c in fetch_comics(cfg):
        print(f"COMIC {c['name']}: {'OK' if c['ok'] else 'FAILED'} | {c['title']} | image: {bool(c['image'])}")
    for col in fetch_columns(cfg):
        line = f"COLUMN {col['title']}: {len(col['items'])} pieces ({col['status']})"
        print(line + "".join(f" | {x['item'].title}" for x in col["items"]))
        rows.append(f"<tr><td>{'✅' if col['items'] else '❌'} {esc(col['status'])}</td><td>Column: {esc(col['title'])}</td>"
                    f"<td>{len(col['items'])}</td><td></td><td></td></tr>")
    scores = scoreboard(cfg, ZoneInfo(cfg["timezone"]))
    for s in scores:
        print(f"SCORE {s['name']}: {s['last']} | {s['next']}")
    summary = f"{len(results) - broken} of {len(results)} feeds working."
    print(summary)
    body = (f"<p><b>{esc(summary)}</b> Delete or fix the broken ones in config.yaml.</p>"
            '<table class="scores"><thead><tr><th>Status</th><th>Source</th><th>New</th><th>Newest</th><th>Feed</th></tr></thead>'
            f"<tbody>{''.join(rows)}</tbody></table><h2>Scoreboard</h2>{scores_html(scores)}")
    write_site("check.html", page_shell("Feed check", "", body))
    if not dry_run:
        queue_notification("Feed check", summary + " Tap for details.", "check.html")
    return 0


# ── Main ───────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--notify", action="store_true", help="send the notification saved by the last run")
    args = ap.parse_args()
    if args.notify:
        return send_pending()

    cfg = load_config()
    if args.check:
        return run_check(cfg, args.dry_run)

    now_local = datetime.now(ZoneInfo(cfg["timezone"]))
    since = datetime.now(timezone.utc) - timedelta(hours=cfg["lookback_hours"])
    music = music_day(cfg, now_local.date()) or os.environ.get("FORCE_MUSIC") == "1"
    results = fetch_all(build_feeds(cfg, music=music), since)
    problems = sorted({r.feed.source for r in results if not r.ok and not r.feed.is_search})
    for r in results:
        if not r.ok:
            label = f"search: {r.feed.topic}" if r.feed.is_search else r.feed.source
            print(f"Feed failed ({label}): {r.status} — {r.feed.url}")
    columns = fetch_columns(cfg)
    column_links = {x["item"].link for c in columns for x in c["items"]}
    items = [it for it in merge(results, cfg) if it.link not in column_links]
    for n, it in enumerate(items, 1):
        it.id = f"s{n}"
    shown = load_shown()
    # A second run on the same day (a re-run after a fix) shouldn't treat this
    # morning's stories as old news.
    today_iso = now_local.date().isoformat()
    earlier = {k for k, v in shown.items() if v != today_iso}
    for it in items:
        it.shown_before = it.link in earlier
    # Columns appear only when the writer has something new: published in the
    # last few days and not on an earlier page.
    new_since = datetime.now(timezone.utc) - timedelta(days=COLUMN_NEW_DAYS)
    for col in columns:
        col["items"] = [dict(x, new=True) for x in col["items"]
                        if x["item"].published and x["item"].published >= new_since
                        and x["item"].link not in earlier]
    tiers = {t: sum(it.tier == t for it in items)
             for t in ("paid", "free", "section", "music", "coverage", "team", "other")}
    print(f"Fetched {len(items)} new stories from {sum(r.ok for r in results)} feeds: {tiers}, "
          f"{sum(1 for it in items if it.national_rank)} national top stories.")
    if not items:
        print("Nothing new today.")
        return 0

    digest = resolve(choose(items, cfg, music=music), items, cfg)
    scores = scoreboard(cfg, now_local.tzinfo)
    comics = fetch_comics(cfg)
    history = fetch_history(cfg, now_local.date())
    fact = fetch_animal_fact(cfg, now_local.date())
    hundred = None
    if hundred_day(cfg, now_local.date()) or os.environ.get("FORCE_100") == "1":
        dates = hundred_dates(cfg, now_local.date())
        regional = fetch_all(hundred_feeds(cfg, 24 * len(dates) + 12), since)
        extra = [it for r in regional if r.ok for it in r.items]
        print(f"The 100: {sum(r.ok for r in regional)} of {len(regional)} regional feeds loaded, {len(extra)} stories"
              + "".join(f"; failed {r.feed.source} {r.feed.url[:60]} ({r.status})" for r in regional if not r.ok))
        rows = hundred_rows(cfg, now_local.date(), LAST_POOL, extra)
        groups = choose_hundred(rows, cfg, dates)
        print(f"The 100: {sum(len(g['items']) for g in groups)} items in {[(g['title'], len(g['items'])) for g in groups]}")
        hundred = {"title": (cfg.get("the_100") or {}).get("title") or "The 100", "groups": groups, "dates": dates}
    page = render_page(digest, cfg, now_local, len(items), problems, scores, columns, comics, history, fact, hundred)
    write_site("index.html", page)
    archive_issue(page, cfg, now_local, LAST_POOL)
    for col in columns:
        for x in col["items"]:
            shown[x["item"].link] = now_local.date().isoformat()
    save_shown(shown, digest, now_local.date().isoformat())
    # Lets the morning schedule's backup runs see that today's issue is out.
    write_site("status.json", json.dumps({"date": now_local.date().isoformat(),
                                          "built": now_local.isoformat(timespec="minutes")}))
    print(f"Sections: daily={[(g['title'], len(g['items'])) for g in digest.get('daily') or []]}, "
          f"music={[(g['title'], len(g['items'])) for g in digest.get('music') or []]}, "
          f"columns={[(c['title'], len(c['items'])) for c in columns]}")
    print(f"Page built: {len(digest['national'])} national, {len(digest['interests_top'])} interests top, "
          f"{len(digest['paid'])} paid, {sum(len(g['items']) for g in digest['groups'])} interests; "
          f"{sum(1 for x in digest['national'] + digest['interests_top'] if x['photo'])} of 6 top stories have photos; "
          f"{sum(it.shown_before for it in items)} stories were shown before.")
    if args.dry_run:
        return 0
    message = "\n".join(f"• {x['item'].title}" for x in digest["national"])[:900] or "Your digest is ready."
    queue_notification(cfg["title"], message, "")
    return 0


if __name__ == "__main__":
    sys.exit(main())

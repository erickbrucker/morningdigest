"""Morning Digest: read your feeds, let Claude pick what matches your
interests, publish one tidy page and send a push notification.

Usage:
  python digest.py            build the digest, publish it, notify you
  python digest.py --dry-run  build it and save digest.md locally only
  python digest.py --check    test every feed; publishes a report page
                              and notifies you (add --dry-run to just print it)

Settings live in config.yaml. Secrets come from environment variables:
  ANTHROPIC_API_KEY  your Claude API key
  GIST_TOKEN         GitHub token allowed to write gists (where the page lives)
  NTFY_TOPIC         your private ntfy topic name (for the push notification)
  optional: NTFY_SERVER (default https://ntfy.sh), CLAUDE_MODEL
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml

HERE = Path(__file__).resolve().parent
DEFAULT_MODEL = "claude-sonnet-5-5"
USER_AGENT = "Mozilla/5.0 (compatible; MorningDigest/1.0; personal feed reader)"
PER_FEED_CAP = 30
PER_SEARCH_CAP = 12
MAX_ITEMS_TO_AI = 450
GIST_FILE = "morning-digest.md"
CHECK_FILE = "feed-check.md"
GIST_DESCRIPTION = "Morning Digest (private, updated daily)"


# ── Data ───────────────────────────────────────────────────────

@dataclass
class Feed:
    url: str
    source: str
    subscribed: bool = False
    is_search: bool = False
    topic: str = ""


@dataclass
class Item:
    id: str
    source: str
    title: str
    summary: str
    link: str
    published: datetime | None
    subscribed: bool
    via_search: bool = False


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
    for key, default in (("topics", []), ("teams", []), ("avoid", []), ("sources", []),
                         ("max_stories", 20), ("lookback_hours", 30),
                         ("timezone", "America/Chicago"), ("title", "The Morning Read"),
                         ("taste", "")):
        cfg.setdefault(key, default)
    # Teams can be plain names or {name, league, feeds}.
    cfg["teams"] = [t if isinstance(t, dict) else {"name": str(t)} for t in cfg["teams"]]
    return cfg


def team_names(cfg: dict) -> list[str]:
    return [t["name"] for t in cfg["teams"] if t.get("name")]


def google_news_feed(query: str) -> str:
    q = quote_plus(f"{query} when:2d")
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


def build_feeds(cfg: dict) -> list[Feed]:
    feeds: list[Feed] = []
    for s in cfg["sources"]:
        for url in s.get("feeds", []) or []:
            feeds.append(Feed(url=url, source=s["name"], subscribed=bool(s.get("subscribed"))))
    for t in cfg["topics"]:
        if isinstance(t, dict) and t.get("search"):
            feeds.append(Feed(url=google_news_feed(t.get("query") or t["name"]), source="Web search",
                              is_search=True, topic=t["name"]))
    for team in cfg["teams"]:
        for url in team.get("feeds", []) or []:
            feeds.append(Feed(url=url, source=f"{team['name']} news", topic=team["name"]))
        feeds.append(Feed(url=google_news_feed(f'"{team["name"]}"'), source="Web search",
                          is_search=True, topic=team["name"]))
    return feeds


# ── Fetching ───────────────────────────────────────────────────

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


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


def fetch_feed(feed: Feed, since: datetime) -> FeedResult:
    r = None
    for attempt in range(3):
        try:
            r = requests.get(feed.url, timeout=20, headers={"User-Agent": USER_AGENT})
        except requests.RequestException as ex:
            if attempt == 2:
                return FeedResult(feed, False, f"couldn't connect ({type(ex).__name__})")
            time.sleep(3)
            continue
        if r.status_code in (429, 503) and attempt < 2:
            time.sleep(8 * (attempt + 1))  # being rate limited: back off and retry
            continue
        break
    if r.status_code != 200:
        return FeedResult(feed, False, f"HTTP {r.status_code}")
    parsed = feedparser.parse(r.content)
    entries = parsed.entries or []
    if not entries:
        return FeedResult(feed, False, "no stories in feed (may not be a feed address)")
    feed_title = clean((parsed.get("feed") or {}).get("title", ""), 60)

    cap = PER_SEARCH_CAP if feed.is_search else PER_FEED_CAP
    items: list[Item] = []
    newest = None
    for e in entries:
        when = entry_time(e)
        if when and (newest is None or when > newest):
            newest = when
        if when and when < since:
            continue
        if when is None and len(items) >= 8:
            continue
        title = clean(e.get("title", ""), 220)
        link = e.get("link", "")
        if not title or not link.startswith("http"):
            continue
        source = feed.source
        if feed.topic and not feed.is_search and feed_title:
            source = feed_title  # team feeds: show the outlet, e.g. "BBC Sport"
        summary = clean(e.get("summary", "") or e.get("description", ""), 420)
        if feed.is_search:
            src = e.get("source")
            src_title = src.get("title") if isinstance(src, dict) else None
            if src_title:
                source = src_title
                if title.endswith(" - " + src_title):
                    title = title[: -len(" - " + src_title)]
            elif " - " in title:
                title, source = title.rsplit(" - ", 1)
            summary = ""  # Google News summaries just repeat the headline
        items.append(Item(id="", source=source, title=title, summary=summary, link=link,
                          published=when, subscribed=feed.subscribed, via_search=feed.is_search))
        if len(items) >= cap:
            break
    return FeedResult(feed, True, "ok", items, len(entries), newest)


def fetch_all(feeds: list[Feed], since: datetime) -> list[FeedResult]:
    regular = [f for f in feeds if not f.is_search]
    searches = [f for f in feeds if f.is_search]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda f: fetch_feed(f, since), regular))
    # Google News limits rapid requests, so web searches go one at a time.
    for f in searches:
        results.append(fetch_feed(f, since))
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


def norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", t.lower())[:90]


def merge(results: list[FeedResult], cfg: dict) -> list[Item]:
    subscribed_names = {s["name"].lower() for s in cfg["sources"] if s.get("subscribed")}
    seen_links, seen_titles, out = set(), set(), []
    # Your own sources first, so a duplicate keeps the subscription version.
    for r in sorted(results, key=lambda r: r.feed.is_search):
        for it in r.items:
            key_t = norm_title(it.title)
            if it.link in seen_links or key_t in seen_titles:
                continue
            seen_links.add(it.link)
            seen_titles.add(key_t)
            if it.via_search and it.source.lower() in subscribed_names:
                it.subscribed = True
            out.append(it)
    out = out[:MAX_ITEMS_TO_AI]
    for i, it in enumerate(out, 1):
        it.id = f"s{i}"
    return out


# ── Choosing stories with Claude ───────────────────────────────

SYSTEM = """You are the editor of a one-reader morning news digest. You get a numbered list of new stories (headline, outlet, feed summary) and the reader's interests. Pick the stories this reader would want and organize them.

Rules:
- Only choose from the list. Refer to stories by id. Never invent stories, facts or links.
- First, group everything worth including into 3 to 6 sections with short plain titles (e.g. "Politics & policy", "Healthcare", "Books & comics", "Soccer", "Music & style").
- Then pick "top": the 3 biggest, most newsworthy stories of the day for this reader, each from a DIFFERENT section. "Biggest" means real news significance: a major government action, a big development on a niche topic they follow, a coach hired or fired at one of their teams. Not merely the most interesting read. If fewer than 3 sections have genuinely big news, pick fewer.
- Stories in "top" must not appear again in "sections".
- The reader always wants soccer news about their teams. Whenever the list has any real news about them (match reports, previews, injuries, transfers, coaching or ownership news), include a section titled exactly "Soccer" with the best 3 to 6 of those stories, at most 2 per team, skipping gambling tips and clickbait.
- Match interests precisely. A niche interest like "rural health care" needs a story that is actually about it, not general health news.
- Prefer analysis, explainers and original reporting. Drop near-duplicates: when several outlets cover one event, keep the best one, preferring the reader's subscriptions.
- Summaries: one or two short sentences in your own words, based only on the headline and summary given. Don't copy sentences. Neutral tone. If the feed gives little detail, keep it short rather than guessing.
- "why": a few words naming the interest it serves, e.g. "Rural health care" or "DC United".
- If an interest has nothing worth including today, list it in "quiet".

Return ONLY a JSON object, no other text:
{"top": [{"id": "s1", "section": "Politics & policy", "why": "...", "summary": "..."}],
 "sections": [{"title": "...", "items": [{"id": "...", "why": "...", "summary": "..."}]}],
 "quiet": ["interest", "..."]}"""


def describe_interests(cfg: dict) -> str:
    topics = [t["name"] if isinstance(t, dict) else str(t) for t in cfg["topics"]]
    lines = ["Interests:"] + [f"- {t}" for t in topics]
    lines += ["", "Teams (soccer):"] + [f"- {t}" for t in team_names(cfg)]
    if cfg["avoid"]:
        lines += ["", "Avoid:"] + [f"- {a}" for a in cfg["avoid"]]
    subs = [s["name"] for s in cfg["sources"] if s.get("subscribed")]
    lines += ["", "Subscriptions (prefer when on-topic): " + ", ".join(subs)]
    if cfg["taste"]:
        lines += ["", "Taste: " + cfg["taste"].strip()]
    lines += ["", f"Aim for about {cfg['max_stories']} stories in total, fewer if the day is thin."]
    return "\n".join(lines)


def describe_items(items: list[Item]) -> str:
    rows = []
    for it in items:
        flag = " [subscription]" if it.subscribed else ""
        line = f"{it.id} | {it.source}{flag} | {it.title}"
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


def choose(items: list[Item], cfg: dict) -> dict:
    import anthropic

    # Keys that aren't tied to a workspace need the workspace named on each request.
    workspace = (os.environ.get("ANTHROPIC_WORKSPACE_ID") or "").strip()
    headers = {"anthropic-workspace-id": workspace} if workspace else None
    client = anthropic.Anthropic(default_headers=headers)
    model = os.environ.get("CLAUDE_MODEL") or cfg.get("model") or DEFAULT_MODEL
    user = describe_interests(cfg) + "\n\nToday's stories:\n" + describe_items(items)
    last_err = None
    for attempt in range(3):
        try:
            msg = client.messages.create(model=model, max_tokens=6000, system=SYSTEM,
                                         messages=[{"role": "user", "content": user}])
            text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
            return extract_json(text)
        except anthropic.APIStatusError as ex:
            if ex.status_code < 500 and ex.status_code != 429:
                raise SystemExit(f"Claude API refused the request: {ex.message}")
            last_err = ex
            time.sleep(10 * (attempt + 1))
        except Exception as ex:  # network hiccup or malformed JSON
            last_err = ex
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Claude didn't return a usable digest: {last_err}")


def resolve(plan: dict, items: list[Item]) -> dict:
    """Swap ids for real stories and drop anything the model made up."""
    by_id = {it.id: it for it in items}
    used: set[str] = set()

    def pick(entry):
        if not isinstance(entry, dict):
            return None
        it = by_id.get(str(entry.get("id", "")))
        if not it or it.id in used:
            return None
        used.add(it.id)
        return {"item": it, "why": str(entry.get("why", ""))[:60],
                "section": str(entry.get("section", ""))[:60],
                "summary": str(entry.get("summary", "")).strip()[:400]}

    top = [x for x in (pick(e) for e in (plan.get("top") or [])[:3]) if x]
    sections = []
    for s in plan.get("sections") or []:
        picked = [x for x in (pick(e) for e in s.get("items") or []) if x]
        if picked:
            sections.append({"title": str(s.get("title", "More"))[:60], "items": picked})
    quiet = [str(q) for q in (plan.get("quiet") or [])][:12]
    return {"top": top, "sections": sections, "quiet": quiet}


# ── The page (Markdown, shown as a private GitHub gist) ────────

def md_escape(s: str) -> str:
    return re.sub(r"([\\`*_\[\]<>|])", r"\\\1", str(s or ""))


def md_story(x: dict, heading: str) -> str:
    it: Item = x["item"]
    label = x["why"] or x.get("section") or ""
    sub = " · your subscription" if it.subscribed else ""
    lines = [f"{heading} [{md_escape(it.title)}]({it.link})"]
    if x["summary"]:
        lines.append(md_escape(x["summary"]))
    meta = f"*{md_escape(it.source)}{sub}*"
    if label:
        meta += f" · {md_escape(label)}"
    lines.append(meta)
    return "\n\n".join(lines)


def render_markdown(d: dict, cfg: dict, now_local: datetime, n_items: int, problems: list[str],
                    scores: list[dict] | None = None) -> str:
    count = len(d["top"]) + sum(len(s["items"]) for s in d["sections"])
    date = now_local.strftime("%A, %B ") + str(now_local.day) + now_local.strftime(", %Y")
    out = [f"# {md_escape(cfg['title'])}",
           f"**{date}** · {count} stories picked from {n_items} new", ""]
    if d["top"]:
        out += ["## Top of the morning", ""]
        out += [md_story(x, "###") + "\n" for x in d["top"]]

    table = []
    if scores:
        table = ["| Team | Last result | Next match |", "|---|---|---|"]
        table += [f"| **{md_escape(s['name'])}** | {md_escape(s['last']) or '—'} | {md_escape(s['next']) or '—'} |"
                  for s in scores]
        table.append("")
    sections = list(d["sections"])
    if table and not any(s["title"].strip().lower() == "soccer" for s in sections):
        sections.insert(0, {"title": "Soccer", "items": []})
    for s in sections:
        out += ["---", f"## {md_escape(s['title'])}", ""]
        if table and s["title"].strip().lower() == "soccer":
            out += table
            if not s["items"]:
                out += ["*No big team news today.*", ""]
        out += [md_story(x, "####") + "\n" for x in s["items"]]
    if d["quiet"]:
        out += ["---", f"*Quiet today: {md_escape(', '.join(d['quiet']))}.*", ""]
    subs = [s for s in cfg["sources"] if s.get("subscribed")]
    if subs:
        links = " · ".join(f"[{md_escape(s['name'])}]({s.get('home') or (s.get('feeds') or [''])[0]})"
                           for s in subs)
        out += ["---", "**Your subscriptions:** " + links, ""]
    if problems:
        out += [f"*Feeds that didn't load today: {md_escape('; '.join(problems))}. "
                "Run the feed check for details.*", ""]
    out.append("*Picked and summarized by Claude from your feeds. Links open the original pieces.*")
    return "\n".join(out)


# ── Publishing and notifying ───────────────────────────────────

def gist_headers() -> dict:
    token = os.environ.get("GIST_TOKEN")
    if not token:
        raise SystemExit("GIST_TOKEN is not set, so there's nowhere to publish the page.")
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def find_gist(headers: dict) -> dict | None:
    page = 1
    while page <= 10:
        r = requests.get("https://api.github.com/gists", headers=headers,
                         params={"per_page": 100, "page": page}, timeout=20)
        r.raise_for_status()
        gists = r.json()
        for g in gists:
            if g.get("description") == GIST_DESCRIPTION or GIST_FILE in (g.get("files") or {}):
                return g
        if len(gists) < 100:
            return None
        page += 1
    return None


def publish(filename: str, content: str) -> str:
    """Write the page to your private (secret) gist and return its link."""
    headers = gist_headers()
    gist = find_gist(headers)
    files = {filename: {"content": content}}
    if gist:
        r = requests.patch(f"https://api.github.com/gists/{gist['id']}", headers=headers,
                           json={"files": files}, timeout=30)
    else:
        if filename != GIST_FILE:  # the gist's first file names it in lists
            files[GIST_FILE] = {"content": "Your first digest will appear here."}
        r = requests.post("https://api.github.com/gists", headers=headers, timeout=30,
                          json={"description": GIST_DESCRIPTION, "public": False, "files": files})
    if r.status_code in (401, 403, 404):
        raise SystemExit(
            f"GitHub refused to save the page (HTTP {r.status_code}). Check that GIST_TOKEN is "
            "current and has the Gists permission set to 'Read and write'.")
    r.raise_for_status()
    url = r.json()["html_url"]
    anchor = re.sub(r"[^a-z0-9]+", "-", filename.lower()).strip("-")
    return f"{url}#file-{anchor}"


def notify(title: str, message: str, click: str) -> None:
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        print("NTFY_TOPIC not set; skipping the push notification.")
        return
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    r = requests.post(f"{server}/{topic}", data=message.encode("utf-8"), timeout=20,
                      headers={"Title": title.encode("utf-8"), "Click": click,
                               "Tags": "newspaper", "Priority": "default"})
    r.raise_for_status()


def notification_text(d: dict) -> str:
    if not d["top"]:
        return "Your digest is ready."
    return "\n".join(f"• {x['item'].title}" for x in d["top"])[:900]


# ── Feed check ─────────────────────────────────────────────────

def run_check(cfg: dict, dry_run: bool) -> int:
    since = datetime.now(timezone.utc) - timedelta(hours=cfg["lookback_hours"])
    feeds = [f for f in build_feeds(cfg) if not f.is_search]
    results = fetch_all(feeds, since)
    broken = sum(not r.ok for r in results)
    rows = ["| | Source | New today | Newest story | Feed |", "|---|---|---|---|---|"]
    for r in results:
        newest = r.newest.strftime("%b %d, %H:%M UTC") if r.newest else "—"
        state = "✅ OK" if r.ok else f"❌ {md_escape(r.status)}"
        rows.append(f"| {state} | {md_escape(r.feed.source)} | {len(r.items)} | {newest} | {r.feed.url} |")
    report = "\n".join([f"# Feed check", "",
                        f"**{len(results) - broken} of {len(results)} feeds working.** "
                        "Delete or fix the broken ones in config.yaml.", ""] + rows)
    scores = scoreboard(cfg, ZoneInfo(cfg["timezone"]))
    if scores:
        report += "\n\n## Scoreboard\n\n| Team | Last result | Next match |\n|---|---|---|\n" + "\n".join(
            f"| {md_escape(s['name'])} | {md_escape(s['last']) or '—'} | {md_escape(s['next']) or '—'} |"
            for s in scores)
    print(report)
    if dry_run:
        return 0
    link = publish(CHECK_FILE, report)
    notify("Feed check", f"{len(results) - broken} of {len(results)} feeds working. Tap for details.", link)
    print("Published:", link)
    return 0


# ── Main ───────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    if args.check:
        return run_check(cfg, args.dry_run)

    now_local = datetime.now(ZoneInfo(cfg["timezone"]))
    since = datetime.now(timezone.utc) - timedelta(hours=cfg["lookback_hours"])
    results = fetch_all(build_feeds(cfg), since)
    problems = sorted({r.feed.source for r in results if not r.ok and not r.feed.is_search})
    for r in results:
        if not r.ok:
            label = f"search: {r.feed.topic}" if r.feed.is_search else r.feed.source
            print(f"Feed failed ({label}): {r.status} — {r.feed.url}")
    items = merge(results, cfg)
    print(f"Fetched {len(items)} new stories from {sum(r.ok for r in results)} feeds.")
    if not items:
        print("Nothing new today.")
        return 0

    digest = resolve(choose(items, cfg), items)
    scores = scoreboard(cfg, now_local.tzinfo)
    page = render_markdown(digest, cfg, now_local, len(items), problems, scores)
    (HERE / "digest.md").write_text(page, encoding="utf-8")
    if args.dry_run:
        print("Dry run: saved digest.md, nothing published.")
        return 0

    link = publish(GIST_FILE, page)
    notify(cfg["title"], notification_text(digest), link)
    print("Published:", link)
    return 0


if __name__ == "__main__":
    sys.exit(main())

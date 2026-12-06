"""Collect the day's candidates into one compact block for the select session.

The caller supplies X results (bird JSON) so this module never handles X credentials.
Every public source is fetched here through the URL policy in digest_common.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
import json
from pathlib import Path
import re
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

import digest_common as common


CONFIG = Path(__file__).with_name("digest_feeds.json")
TCO = re.compile(r"https?://t\.co/[A-Za-z0-9]+")
STATUS = re.compile(r"^/(?:[A-Za-z0-9_]+|i(?:/web)?)/status/(\d+)")
MAX_LINK_RESOLUTIONS = 150
ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV = "{http://arxiv.org/schemas/atom}"


@dataclass
class Candidate:
    id: str
    category: str
    date: str
    engagement: int
    engagement_label: str
    author: str
    url: str
    text: str
    source: str
    x_ids: List[str] = field(default_factory=list)


class Collector:
    def __init__(self, window: Tuple[datetime, datetime], fetch: Callable[..., bytes],
                 resolve: Callable[[str], Optional[str]]):
        self.start, self.end = window
        self.start_date = self.start.astimezone(common.IST).date().isoformat()
        self.fetch = fetch
        self.resolve = resolve
        self.resolved: Dict[str, Optional[str]] = {}
        self.statuses: List[dict] = []
        self.candidates: List[Candidate] = []

    def in_window(self, moment: Optional[datetime]) -> bool:
        return moment is None or moment >= self.start

    def record(self, name: str, items: Optional[List[Candidate]] = None, error: Optional[str] = None) -> None:
        if error is None:
            self.candidates.extend(items or [])
            self.statuses.append({"source": name, "ok": True, "count": len(items or [])})
        else:
            self.statuses.append({"source": name, "ok": False, "error": common.compact(error, 160)})

    def run_source(self, name: str, read: Callable[[], List[Candidate]]) -> None:
        try:
            items = read()
        except Exception as error:  # one failed source never stops the others
            self.record(name, error=f"{type(error).__name__}: {error}")
        else:
            self.record(name, items)

    # X -------------------------------------------------------------------------------------

    def expand(self, link: str) -> Optional[str]:
        if link not in self.resolved:
            if len(self.resolved) >= MAX_LINK_RESOLUTIONS:
                return None
            try:
                self.resolved[link] = self.resolve(link)
            except Exception:
                self.resolved[link] = None
        return self.resolved[link]

    def x_posts(self, posts: list, category: str, min_likes: int, source: str) -> List[Candidate]:
        items = []
        for post in posts:
            if not isinstance(post, dict) or not str(post.get("id", "")).isdigit():
                continue
            moment = parse_x_time(post.get("createdAt"))
            likes = int(post.get("likeCount") or 0)
            if not self.in_window(moment) or likes < min_likes:
                continue
            username = (post.get("author") or {}).get("username", "")
            text = str(post.get("text", ""))
            article = post.get("article") or {}
            if article.get("title"):
                text = f"{article['title']}: {article.get('previewText') or text}"
            primary = None
            for link in TCO.findall(text):
                target = self.expand(link)
                if target and status_id(target) is None:
                    primary = target
                    break
            text = TCO.sub("", text)
            url = primary or f"https://x.com/{username or 'i'}/status/{post['id']}"
            items.append(Candidate(
                id=f"x{post['id']}",
                category="repositories" if github_repo(url) else category,
                date=common.ist_date(moment) if moment else "",
                engagement=likes,
                engagement_label=f"{likes} likes {int(post.get('retweetCount') or 0)} rt",
                author=f"@{username}",
                url=url,
                text=text,
                source=source,
                x_ids=[str(post["id"])],
            ))
        return items

    # Public sources ------------------------------------------------------------------------

    def hacker_news(self, settings: dict) -> List[Candidate]:
        hits = json.loads(self.fetch(settings["url"], accept="application/json"))["hits"]
        items = []
        for hit in hits:
            points = int(hit.get("points") or 0)
            moment = datetime.fromtimestamp(int(hit.get("created_at_i") or 0), timezone.utc)
            if points < settings["min_points"] or not self.in_window(moment):
                continue
            item_url = f"https://news.ycombinator.com/item?id={hit['objectID']}"
            items.append(Candidate(
                id=f"hn{hit['objectID']}", category=settings["category"], date=common.ist_date(moment),
                engagement=points, engagement_label=f"{points} pts {int(hit.get('num_comments') or 0)} comments",
                author=str(hit.get("author", "")), url=hit.get("url") or item_url,
                text=f"{hit.get('title', '')} (discussion {item_url})", source="hacker news"))
        return items

    def github_trending(self, settings: dict) -> List[Candidate]:
        page = self.fetch(settings["url"], accept="text/html").decode("utf-8", "replace")
        items = []
        for block in page.split('<article class="Box-row">')[1:]:
            repo = re.search(r'<h2[^>]*>.*?href="/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"', block, re.S)
            stars = re.search(r"([\d,]+) stars today", block)
            if not repo or not stars:
                continue
            today = int(stars.group(1).replace(",", ""))
            if today < settings["min_stars_today"]:
                continue
            description = re.search(r'<p class="col-9[^"]*">(.*?)</p>', block, re.S)
            name = repo.group(1)
            items.append(Candidate(
                id=f"gh:{name}", category=settings["category"], date=self.end.astimezone(common.IST).date().isoformat(),
                engagement=today, engagement_label=f"{today} stars today", author=name.split("/")[0],
                url=f"https://github.com/{name}", text=f"{name}: {strip_tags(description.group(1)) if description else ''}",
                source="github trending"))
        return items

    def arxiv(self, settings: dict) -> List[Candidate]:
        """One query for every category (arXiv answers a quick second query with 429).

        A paper goes to the first group that lists any of its categories.
        """
        groups = settings["groups"]
        query = "+OR+".join(f"cat:{name}" for group in groups for name in group["categories"])
        url = (f"https://export.arxiv.org/api/query?search_query={query}"
               f"&sortBy=submittedDate&sortOrder=descending&max_results={settings['max_results']}")
        root = ET.fromstring(self.fetch(url, accept="application/atom+xml"))
        items = []
        for entry in root.findall(f"{ATOM}entry"):
            moment = parse_iso(entry.findtext(f"{ATOM}published"))
            if not self.in_window(moment):
                continue
            terms = [node.get("term", "") for node in entry.findall(f"{ATOM}category")]
            primary = entry.find(f"{ARXIV}primary_category")
            if primary is not None:
                terms.insert(0, primary.get("term", ""))
            group = next((g for g in groups if set(g["categories"]) & set(terms)), groups[-1])
            paper = re.sub(r"v\d+$", "", entry.findtext(f"{ATOM}id", "").rsplit("/abs/", 1)[-1])
            authors = [a.findtext(f"{ATOM}name", "") for a in entry.findall(f"{ATOM}author")]
            items.append(Candidate(
                id=f"arxiv:{paper}", category=group["category"], date=common.ist_date(moment) if moment else "",
                engagement=0, engagement_label=terms[0] if terms else "arxiv",
                author=authors[0] + (" et al." if len(authors) > 1 else "") if authors else "",
                url=f"https://arxiv.org/abs/{paper}",
                text=f"{entry.findtext(f'{ATOM}title', '')}: {entry.findtext(f'{ATOM}summary', '')}",
                source="arxiv"))
        return items

    def github_advisories(self, settings: dict) -> List[Candidate]:
        advisories = json.loads(self.fetch(settings["url"], accept="application/vnd.github+json"))
        items = []
        for advisory in advisories:
            moment = parse_iso(advisory.get("published_at"))
            severity = str(advisory.get("severity", ""))
            if severity not in settings["severities"] or not self.in_window(moment):
                continue
            packages = ", ".join(
                f"{v['package'].get('ecosystem', '')}/{v['package'].get('name', '')}"
                for v in advisory.get("vulnerabilities") or [] if v.get("package"))
            label = advisory.get("cve_id") or advisory["ghsa_id"]
            items.append(Candidate(
                id=f"ghsa:{advisory['ghsa_id']}", category=settings["category"],
                date=common.ist_date(moment) if moment else "", engagement=0, engagement_label=severity,
                author="GitHub advisory", url=advisory.get("html_url") or f"https://github.com/advisories/{advisory['ghsa_id']}",
                text=f"{label} {packages}: {advisory.get('summary', '')}", source="github advisories"))
        return items

    def cisa_kev(self, settings: dict) -> List[Candidate]:
        catalog = json.loads(self.fetch(settings["url"], accept="application/json"))
        items = []
        for entry in catalog.get("vulnerabilities", []):
            added = str(entry.get("dateAdded", ""))
            if added < self.start_date:
                continue
            cve = entry["cveID"]
            items.append(Candidate(
                id=f"kev:{cve}", category=settings["category"], date=added, engagement=0,
                engagement_label="known exploited", author=str(entry.get("vendorProject", "")),
                url=f"https://nvd.nist.gov/vuln/detail/{cve}",
                text=f"{cve} {entry.get('vendorProject', '')} {entry.get('product', '')}: "
                     f"{entry.get('vulnerabilityName', '')}. {entry.get('shortDescription', '')}",
                source="cisa kev"))
        return items

    def feed(self, settings: dict) -> List[Candidate]:
        root = ET.fromstring(self.fetch(settings["url"], accept="application/rss+xml, application/atom+xml"))
        items = []
        for item in list(root.iter("item")) + list(root.iter(f"{ATOM}entry")):
            title = item.findtext("title") or item.findtext(f"{ATOM}title") or ""
            link = item.findtext("link") or ""
            if not link:
                node = item.find(f"{ATOM}link")
                link = node.get("href", "") if node is not None else ""
            moment = (parse_rfc822(item.findtext("pubDate"))
                      or parse_iso(item.findtext(f"{ATOM}published") or item.findtext(f"{ATOM}updated")))
            if not link or moment is None or not self.in_window(moment):
                continue
            summary = item.findtext("description") or item.findtext(f"{ATOM}summary") or ""
            items.append(Candidate(
                id="feed:" + hashlib.sha1(canonical(link).encode()).hexdigest()[:8], category=settings["category"],
                date=common.ist_date(moment), engagement=0, engagement_label="feed", author=settings["name"],
                url=link.strip(), text=f"{title}: {strip_tags(summary)}", source=settings["name"]))
        return items


# Parsing helpers -----------------------------------------------------------------------------

def parse_x_time(value) -> Optional[datetime]:
    try:
        return datetime.strptime(str(value), "%a %b %d %H:%M:%S %z %Y")
    except ValueError:
        return None


def parse_iso(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def parse_rfc822(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        moment = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def strip_tags(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", text or ""))


def status_id(url: str) -> Optional[str]:
    parts = urlsplit(url)
    if (parts.hostname or "").lower().removeprefix("www.").removeprefix("mobile.") not in ("x.com", "twitter.com"):
        return None
    match = STATUS.match(parts.path)
    return match.group(1) if match else None


def github_repo(url: str) -> Optional[str]:
    parts = urlsplit(url)
    if (parts.hostname or "").lower().removeprefix("www.") != "github.com":
        return None
    segments = [s for s in parts.path.split("/") if s]
    if len(segments) < 2 or segments[0] in ("orgs", "topics", "trending", "advisories", "sponsors", "features"):
        return None
    return f"{segments[0]}/{segments[1]}".lower()


def canonical(url: str) -> str:
    """One key per story: repo root for GitHub, status ID for X, otherwise the cleaned URL."""
    repo = github_repo(url)
    if repo:
        return f"github.com/{repo}"
    post = status_id(url)
    if post:
        return f"x.com/status/{post}"
    parts = urlsplit(url.strip())
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if not k.lower().startswith("utm_")])
    host = (parts.hostname or "").lower().removeprefix("www.")
    return urlunsplit(("", host, parts.path.rstrip("/"), query, "")).lstrip("/")


def merge(candidates: List[Candidate]) -> List[Candidate]:
    merged: Dict[str, Candidate] = {}
    for item in candidates:
        key = canonical(item.url)
        kept = merged.get(key)
        if kept is None:
            merged[key] = item
            continue
        for post in item.x_ids:
            if post not in kept.x_ids:
                kept.x_ids.append(post)
        if item.engagement > kept.engagement:
            kept.engagement, kept.engagement_label = item.engagement, item.engagement_label
    return list(merged.values())


def ranked(candidates: List[Candidate]) -> Dict[str, List[Candidate]]:
    groups: Dict[str, List[Candidate]] = {name: [] for name in common.CATEGORIES}
    for item in sorted(candidates, key=lambda c: (c.engagement > 0, c.engagement, c.date), reverse=True):
        group = groups.setdefault(item.category, [])
        if len(group) < common.PER_CATEGORY:
            group.append(item)
    total = 0
    for name in groups:
        groups[name] = groups[name][: max(0, common.TOTAL_CANDIDATES - total)]
        total += len(groups[name])
    return groups


def line(item: Candidate) -> str:
    posts = f" posts {','.join(item.x_ids)}" if len(item.x_ids) > 1 else ""
    return common.compact(f"{item.id} | {item.date} | {item.engagement_label}{posts} | {item.author} | {item.url} | {item.text}")


# Novelty -------------------------------------------------------------------------------------

MARKER = re.compile(r"^<!-- story-id: ([a-z0-9-]+) -->$")
LINK = re.compile(r"\]\((https?://[^)\s]+)\)")


def novelty(mirror: Path) -> List[str]:
    lines = []
    for day in reversed(common.edition_dates(mirror)[-common.NOVELTY_EDITIONS:]):
        text = (mirror / "digests" / f"x-ai-{day}.md").read_text(encoding="utf-8")
        rows = text.splitlines()
        for index, row in enumerate(rows):
            match = MARKER.match(row.strip())
            if not match:
                continue
            headline = rows[index - 1].lstrip("#").strip() if index else ""
            url = ""
            for later in rows[index + 1:]:
                if later.startswith("#"):
                    break
                found = LINK.search(later)
                if found:
                    url = found.group(1)
                    break
            lines.append(common.compact(f"{day} | {match.group(1)} | {headline} | {url}", 200))
    return lines


# Entry point ---------------------------------------------------------------------------------

def collect(layout: common.Layout, x_results: Dict[str, dict], now: datetime,
            fetch: Optional[Callable[..., bytes]] = None,
            resolve: Optional[Callable[[str], Optional[str]]] = None,
            config: Optional[dict] = None) -> Tuple[str, int]:
    """Collect every source, write collection.json and return the printed block and exit code.

    `x_results` maps "home" and each search name to {"tweets": [...]} or {"error": "..."}.
    """
    config = config or json.loads(CONFIG.read_text(encoding="utf-8"))
    window = common.news_window(layout.mirror, now)
    collector = Collector(window, fetch or common.http_get, resolve or common.redirect_target)

    x_sources = [("home", config["x"]["home"])] + [(s["name"], s) for s in config["x"]["searches"]]
    for name, settings in x_sources:
        result = x_results.get(name) or {"error": "not collected"}
        if "error" in result:
            collector.record(f"x {name}", error=str(result["error"]))
        else:
            collector.run_source(f"x {name}", lambda r=result, s=settings, n=name: collector.x_posts(
                r.get("tweets") or [], s["category"], s["min_likes"], f"x {n}"))

    collector.run_source("hacker news", lambda: collector.hacker_news(config["hacker_news"]))
    collector.run_source("github trending", lambda: collector.github_trending(config["github_trending"]))
    collector.run_source("arxiv", lambda: collector.arxiv(config["arxiv"]))
    collector.run_source("github advisories", lambda: collector.github_advisories(config["github_advisories"]))
    collector.run_source("cisa kev", lambda: collector.cisa_kev(config["cisa_kev"]))
    for settings in config["feeds"]:
        collector.run_source(settings["name"], lambda s=settings: collector.feed(s))

    groups = ranked(merge(collector.candidates))
    recent = novelty(layout.mirror)
    start = window[0].astimezone(common.IST).strftime("%Y-%m-%d %H:%M")

    out = [f"# Candidates for {layout.date}, news since {start} IST", ""]
    used = 0
    for name, items in groups.items():
        out.append(f"## {name} ({len(items)})")
        for item in items:
            text = line(item)
            if used + len(text) + 1 > common.BLOCK_CHARS:
                break
            out.append(text)
            used += len(text) + 1
        out.append("")
    failed = [s for s in collector.statuses if not s["ok"]]
    out.append("## Sources")
    out.append(common.compact("ok: " + ", ".join(f"{s['source']} {s['count']}" for s in collector.statuses if s["ok"]), 2000))
    for status in failed:
        out.append(f"failed: {status['source']}: {status['error']}")
    out += ["", f"# Stories in the last {len(set(r.split(' | ')[0] for r in recent))} editions", *recent]

    common.ensure_directory(layout.work_root)
    common.ensure_directory(layout.work)
    common.write_json(layout.collection, {
        "date": layout.date,
        "window": [window[0].isoformat(), window[1].isoformat()],
        "sources": collector.statuses,
        "candidates": {name: [asdict(c) for c in items] for name, items in groups.items()},
        "novelty": recent,
    })
    code = 1 if collector.statuses and len(failed) == len(collector.statuses) else 0
    return "\n".join(out) + "\n", code

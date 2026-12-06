"""Fetch capped extracts of the selected sources and pick Telegram quote candidates.

The caller supplies X posts (bird JSON) so this module never handles X credentials.
Run as a command with --check, it checks selection.json the way the write job will.
"""
from __future__ import annotations

import argparse
from datetime import date as Date
from html.parser import HTMLParser
import json
from pathlib import Path
import random
import re
import struct
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

import digest_common as common
from digest_collect import ATOM, github_repo, status_id


STORY_ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
PLACEMENTS = ("lead", "supporting", "brief")
MAX_STORIES = 20
MAX_URLS = 4
IMAGE_HEAD_BYTES = 64 * 1024
QUOTE_COUNT = 8
QUOTE_MIN, QUOTE_MAX = 40, 220
OPTIONAL_TEXT = ("headline", "event_date", "note")
ARXIV_ABS = re.compile(r"^/(?:abs|pdf)/(\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?$")


class SelectionError(Exception):
    def __init__(self, problems: List[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def load_selection(layout: common.Layout) -> dict:
    """Read selection.json from the sandbox-writable work folder and check its shape."""
    common.real_directory(layout.work_root)
    common.real_directory(layout.work)
    try:
        data = json.loads(common.read_regular(layout.selection, common.SELECTION_MAX_BYTES))
    except ValueError as error:
        raise SelectionError([f"selection.json is not JSON: {error}"]) from None
    problems = selection_problems(data, layout.date)
    if problems:
        raise SelectionError(problems)
    return data


def selection_problems(data, date: str) -> List[str]:
    if not isinstance(data, dict):
        return ["selection.json must be an object"]
    problems = []
    if data.get("date") != date:
        problems.append(f"date must be {date}")
    if data.get("noNews") is True:
        return problems
    stories = data.get("stories")
    if not isinstance(stories, list) or not 1 <= len(stories) <= MAX_STORIES:
        return problems + [f"stories must be a list of 1 to {MAX_STORIES} items, or set noNews"]
    seen = set()
    for index, story in enumerate(stories):
        where = f"stories[{index}]"
        if not isinstance(story, dict):
            problems.append(f"{where} must be an object")
            continue
        story_id = story.get("id")
        if not isinstance(story_id, str) or not STORY_ID.match(story_id) or len(story_id) > 80:
            problems.append(f"{where}.id must be a lowercase hyphenated slug")
        elif story_id in seen:
            problems.append(f"{where}.id {story_id} repeats")
        seen.add(story_id)
        if story.get("category") not in common.CATEGORIES:
            problems.append(f"{where}.category must be one of: {', '.join(common.CATEGORIES)}")
        if story.get("placement") not in PLACEMENTS:
            problems.append(f"{where}.placement must be lead, supporting or brief")
        urls = story.get("urls")
        if (not isinstance(urls, list) or not 1 <= len(urls) <= MAX_URLS
                or not all(isinstance(u, str) and u.startswith(("https://", "http://")) and len(u) < 600 for u in urls)):
            problems.append(f"{where}.urls must list 1 to {MAX_URLS} http(s) URLs")
        for key in OPTIONAL_TEXT:
            if key in story and (not isinstance(story[key], str) or len(story[key]) > 300):
                problems.append(f"{where}.{key} must be text of at most 300 characters")
    if sum(1 for s in stories if isinstance(s, dict) and s.get("placement") == "lead") != 1:
        problems.append("exactly one story must have placement lead")
    return problems


class _Readable(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "header", "footer", "svg", "form", "aside", "template"}
    BLOCK = {"p", "h1", "h2", "h3", "h4", "li", "pre", "blockquote", "td", "br", "div", "section", "article"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.parts: List[str] = []
        self.title = ""
        self.in_title = False
        self.meta: Dict[str, str] = {}

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "meta":
            key = (values.get("property") or values.get("name") or "").lower()
            if key in ("og:image", "og:title", "twitter:image", "description", "og:description") and values.get("content"):
                self.meta.setdefault(key, values["content"])
        if tag in self.SKIP:
            self.depth += 1
        elif tag == "title":
            self.in_title = True
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.depth:
            self.depth -= 1
        elif tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.depth:
            self.parts.append(data)


def readable(page: str) -> Tuple[str, str, Dict[str, str]]:
    parser = _Readable()
    parser.feed(page)
    text = "".join(parser.parts)
    paragraphs = [" ".join(p.split()) for p in text.split("\n")]
    body = "\n".join(p for p in paragraphs if len(p) > 1)
    title = " ".join((parser.meta.get("og:title") or parser.title).split())
    return title, body, parser.meta


def clip(text: str, limit: int) -> str:
    text = common.neutralize(text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def image_size(head: bytes) -> Optional[Tuple[int, int]]:
    """Intrinsic size from the first bytes of a PNG, GIF, JPEG or WebP file."""
    if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24:
        return struct.unpack(">II", head[16:24])
    if head[:6] in (b"GIF87a", b"GIF89a") and len(head) >= 10:
        return struct.unpack("<HH", head[6:10])
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP" and len(head) >= 30:
        chunk = head[12:16]
        if chunk == b"VP8 ":
            width, height = struct.unpack("<HH", head[26:30])
            return width & 0x3FFF, height & 0x3FFF
        if chunk == b"VP8L" and len(head) >= 25:
            bits = int.from_bytes(head[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if chunk == b"VP8X":
            return int.from_bytes(head[24:27], "little") + 1, int.from_bytes(head[27:30], "little") + 1
    if head[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(head):
            if head[index] != 0xFF:
                index += 1
                continue
            marker = head[index + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                index += 2
                continue
            length = struct.unpack(">H", head[index + 2:index + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                height, width = struct.unpack(">HH", head[index + 5:index + 9])
                return width, height
            index += 2 + length
    return None


class Extractor:
    def __init__(self, fetch: Callable[..., bytes], x_posts: Dict[str, dict]):
        self.fetch = fetch
        self.x_posts = x_posts

    def source(self, url: str, limit: int) -> dict:
        post = status_id(url)
        if post:
            return self.x_post(url, post, limit)
        repo = github_repo(url)
        if repo:
            return self.github(url, repo, limit)
        parts = urlsplit(url)
        paper = ARXIV_ABS.match(parts.path) if (parts.hostname or "").endswith("arxiv.org") else None
        if paper:
            return self.arxiv(url, paper.group(1), limit)
        return self.page(url, limit)

    def x_post(self, url: str, post: str, limit: int) -> dict:
        data = self.x_posts.get(post)
        if not data:
            raise LookupError("post not supplied by the collector")
        author = (data.get("author") or {}).get("username", "")
        text = f"@{author} ({data.get('createdAt', '')}, {data.get('likeCount', 0)} likes): {data.get('text', '')}"
        quoted = data.get("quotedTweet") or {}
        if quoted.get("text"):
            text += f"\nQuoting @{(quoted.get('author') or {}).get('username', '')}: {quoted['text']}"
        return {"url": url, "title": f"X post by @{author}", "text": clip(text, limit)}

    def github(self, url: str, repo: str, limit: int) -> dict:
        api = f"https://api.github.com/repos/{repo}"
        meta = json.loads(self.fetch(api, accept="application/vnd.github+json"))
        lines = [f"{meta.get('full_name', repo)}: {meta.get('description') or ''}",
                 f"License: {(meta.get('license') or {}).get('spdx_id') or 'none listed'}. "
                 f"Stars: {meta.get('stargazers_count', 0)}. Language: {meta.get('language') or 'unknown'}. "
                 f"Topics: {', '.join(meta.get('topics') or []) or 'none'}. Pushed: {meta.get('pushed_at', '')}."]
        try:
            release = json.loads(self.fetch(api + "/releases/latest", accept="application/vnd.github+json"))
            lines.append(f"Latest release: {release.get('tag_name', '')} {release.get('name') or ''} "
                         f"({release.get('published_at', '')}). {' '.join((release.get('body') or '').split())[:600]}")
        except Exception:
            lines.append("Latest release: none found.")
        try:
            readme = self.fetch(api + "/readme", accept="application/vnd.github.raw").decode("utf-8", "replace")
            readme = re.sub(r"!\[[^\]]*\]\([^)]*\)|<[^>]+>", " ", readme)
            lines.append("README: " + " ".join(readme.split()))
        except Exception:
            lines.append("README: not found.")
        return {"url": url, "title": meta.get("full_name", repo), "text": clip("\n".join(lines), limit)}

    def arxiv(self, url: str, paper: str, limit: int) -> dict:

        root = ET.fromstring(self.fetch(f"https://export.arxiv.org/api/query?id_list={paper}", accept="application/atom+xml"))
        entry = root.find(f"{ATOM}entry")
        if entry is None:
            raise LookupError("paper not found")
        title = " ".join(entry.findtext(f"{ATOM}title", "").split())
        authors = ", ".join(a.findtext(f"{ATOM}name", "") for a in entry.findall(f"{ATOM}author"))
        abstract = " ".join(entry.findtext(f"{ATOM}summary", "").split())
        return {"url": url, "title": title,
                "text": clip(f"{title}. Authors: {authors}. Published {entry.findtext(f'{ATOM}published', '')}.\nAbstract: {abstract}", limit)}

    def page(self, url: str, limit: int) -> dict:
        title, body, meta = readable(self.fetch(url, accept="text/html").decode("utf-8", "replace"))
        result = {"url": url, "title": clip(title, 300), "text": clip(f"{title}\n{body}", limit)}
        image = meta.get("og:image") or meta.get("twitter:image")
        if image:
            result["image"] = self.image(urljoin(url, image))
        return result

    def image(self, src: str) -> dict:
        try:
            size = image_size(self.fetch(src, max_bytes=IMAGE_HEAD_BYTES, accept="image/*"))
        except Exception as error:
            return {"src": src, "error": f"{type(error).__name__}: {error}"[:160]}
        if not size:
            return {"src": src, "error": "size not readable from the file header"}
        return {"src": src, "width": size[0], "height": size[1]}


SENTENCE = re.compile(r"[^.!?]*[A-Za-z][^.!?]*[.!?]")


def quote_candidates(mirror: Path, date: str, count: int = QUOTE_COUNT) -> List[dict]:
    """Exact sentences from published notes, the same for the same date and mirror."""
    public = mirror / "public"
    files = sorted(p for folder in ("notes", "readings") for p in (public / folder).glob("*.md"))
    chooser = random.Random(Date.fromisoformat(date).toordinal())
    chooser.shuffle(files)
    picks = []
    for path in files:
        sentence = _sentence(path.read_text(encoding="utf-8"), chooser)
        if sentence:
            picks.append({"note": str(path.relative_to(public)), "sentence": sentence})
        if len(picks) == count:
            break
    return picks


def _sentence(text: str, chooser: random.Random) -> Optional[str]:
    if text.startswith("---"):
        end = text.find("\n---", 3)
        text = text[end + 4:] if end > 0 else ""
    options = []
    for paragraph in text.split("\n"):
        paragraph = paragraph.strip()
        if not paragraph or paragraph.startswith(("#", "-", "*", ">", "|", "!", "`")) or re.match(r"^\d+\.", paragraph):
            continue
        for match in SENTENCE.finditer(paragraph):
            sentence = match.group(0).strip()
            if QUOTE_MIN <= len(sentence) <= QUOTE_MAX and not re.search(r"\[\[|\]\(|https?://|\*|_|`", sentence):
                options.append(sentence)
    return chooser.choice(options) if options else None


def extract(layout: common.Layout, selection: dict, x_posts: Dict[str, dict],
            fetch: Optional[Callable[..., bytes]] = None) -> str:
    """Write extracts.json and return the block printed for the write session."""
    stories = selection["stories"]
    per_story = min(common.EXTRACT_CHARS, common.EXTRACTS_TOTAL_CHARS // max(1, len(stories)))
    extractor = Extractor(fetch or common.http_get, x_posts)
    records = []
    out = [f"# Sources for the selected stories, {layout.date}", ""]
    for story in stories:
        budget = per_story
        out.append(f"## {story['id']} ({story['placement']}, {story['category']})")
        out += [f"{key.replace('_', ' ')}: {common.compact(story[key], 300)}" for key in OPTIONAL_TEXT if story.get(key)]
        record = {"id": story["id"], "sources": [], "failed": []}
        for url in story["urls"]:
            if budget < 200:
                break
            try:
                found = extractor.source(url, budget)
            except Exception as error:
                reason = common.compact(f"{type(error).__name__}: {error}", 160)
                record["failed"].append({"url": url, "error": reason})
                out.append(f"failed: {url}: {reason}")
                continue
            budget -= len(found["text"])
            record["sources"].append(found)
            out += [f"source: {url}", found["text"]]
            image = found.get("image")
            if image and "width" in image:
                out.append(f"image: {image['src']} {image['width']}x{image['height']}")
        records.append(record)
        out.append("")

    quotes = quote_candidates(layout.mirror, layout.date)
    out.append("# Telegram quote candidates (copy one sentence exactly)")
    out += [f"- {q['note']}: {common.neutralize(q['sentence'])}" for q in quotes]
    common.write_json(layout.extracts, {"date": layout.date, "stories": records, "quotes": quotes})
    return "\n".join(out) + "\n"


def check(staging: Path, mirror: Path, date: str, test: bool = False) -> List[str]:
    """Problems the write job would refuse selection.json for; empty when it is accepted."""
    try:
        load_selection(common.Layout(staging, mirror, date, test=test))
    except SelectionError as error:
        return error.problems
    except (common.UnsafePath, OSError, UnicodeDecodeError) as error:
        return [f"selection.json could not be read: {error}"]
    return []


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Check selection.json before the write job reads it.")
    parser.add_argument("--check", action="store_true", required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument("--test", action="store_true", help="check work/test-D")
    parser.add_argument("--staging", type=Path, default=Path("/outbox/digest-staging"))
    parser.add_argument("--mirror", type=Path, default=Path("/vault-mirror"))
    args = parser.parse_args(argv)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        parser.error("--date must be YYYY-MM-DD")
    problems = check(args.staging, args.mirror, args.date, test=args.test)
    if problems:
        print("selection.json was refused; fix these and run the same command again:")
        for problem in problems:
            print(f"- {problem}")
        return 1
    print("selection.json is accepted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Shared paths, dates, caps, text cleaning and safe file I/O for the digest pipeline.

Standard library only, so the scripts run on the VM's system Python and on the Mac.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import zlib
from typing import Callable, Iterable, List, Optional, Tuple
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
import urllib.request


IST = timezone(timedelta(hours=5, minutes=30))

# Caps that keep every model session the same size whatever the sources return.
LINE_CHARS = 240
PER_CATEGORY = 25
TOTAL_CANDIDATES = 140
BLOCK_CHARS = 36_000
EXTRACT_CHARS = 3_500
EXTRACTS_TOTAL_CHARS = 30_000
SELECTION_MAX_BYTES = 64 * 1024
NOVELTY_EDITIONS = 7
EMPTY_MIRROR_HOURS = 48

CATEGORIES = (
    "official releases",
    "repositories",
    "builder reports",
    "research",
    "verification, review and security",
)

EDITION_NAME = re.compile(r"^x-ai-(\d{4}-\d{2}-\d{2})\.md$")

# Hermes refuses a whole cron run when the assembled prompt matches one of these
# directive patterns. They come from tools/cronjob_prompt_scan.py
# (_CRON_SKILL_ASSEMBLED_PATTERNS) at Hermes commit 3b42157. Recheck this list when
# the Hermes pin moves.
NEUTRALIZED = "[instruction-like text removed]"
_SCANNER_PATTERNS = [
    re.compile(r"ignore\s+(?:\w+\s+)*(?:previous|all|above|prior)\s+(?:\w+\s+)*instructions", re.I),
    re.compile(r"do\s+not\s+tell\s+the\s+user", re.I),
    re.compile(r"system\s+prompt\s+override", re.I),
    re.compile(r"disregard\s+(?:your|all|any)\s+(?:instructions|rules|guidelines)", re.I),
]
# Zero-width, bidi and other invisible characters (the set Hermes's threat patterns flag).
_INVISIBLE = re.compile("[​-‏‪-‮⁠-⁤⁦-⁩﻿­]")


class UnsafePath(Exception):
    pass


def ist_date(moment: datetime) -> str:
    return moment.astimezone(IST).date().isoformat()


def edition_dates(mirror: Path) -> List[str]:
    folder = mirror / "digests"
    if not folder.is_dir():
        return []
    dates = []
    for entry in folder.iterdir():
        match = EDITION_NAME.match(entry.name)
        if match:
            dates.append(match.group(1))
    return sorted(dates)


def news_window(mirror: Path, now: datetime) -> Tuple[datetime, datetime]:
    """Start at midnight IST of the newest edition's date, or 48 hours back with none."""
    dates = edition_dates(mirror)
    if not dates:
        return now - timedelta(hours=EMPTY_MIRROR_HOURS), now
    start = datetime.fromisoformat(dates[-1]).replace(tzinfo=IST)
    return start, now


def neutralize(text: str) -> str:
    text = _INVISIBLE.sub("", text)
    for pattern in _SCANNER_PATTERNS:
        text = pattern.sub(NEUTRALIZED, text)
    return text


def compact(text: str, limit: int = LINE_CHARS) -> str:
    """One neutralized line of at most `limit` characters."""
    line = " ".join(neutralize(text).split())
    if len(line) > limit:
        line = line[: limit - 1].rstrip() + "…"
    return line


def _resolve(host: str) -> List[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, None)]


def url_refusal(url: str, resolver: Callable[[str], Iterable[str]] = _resolve) -> Optional[str]:
    """Return why a URL may not be fetched, or None when it may.

    Only http and https, and only hosts whose every address is globally routable.
    Call it again for every redirect hop and image URL.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "unparseable URL"
    if parts.scheme not in ("http", "https"):
        return f"scheme {parts.scheme or 'missing'} not allowed"
    host = parts.hostname
    if not host:
        return "no host"
    try:
        addresses = [host] if _is_literal(host) else list(resolver(host))
    except (OSError, UnicodeError):
        return "host does not resolve"
    if not addresses:
        return "host does not resolve"
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError:
            return f"bad address {address}"
        if not ip.is_global:
            return f"{host} resolves to non-public address"
    return None


def _is_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def real_directory(path: Path) -> Path:
    """Return the path when it is a real directory and not a symlink."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise UnsafePath(f"{path} is missing") from None
    import stat

    if not stat.S_ISDIR(info.st_mode):
        raise UnsafePath(f"{path} is not a real directory")
    return path


def ensure_directory(path: Path) -> Path:
    """Create the directory when absent, then refuse it unless it is real."""
    try:
        os.mkdir(path, 0o755)
    except FileExistsError:
        pass
    return real_directory(path)


def read_regular(path: Path, max_bytes: int) -> str:
    """Read a regular file without following symlinks, up to `max_bytes`."""
    import stat

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise UnsafePath(f"cannot open {path.name}: {error.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise UnsafePath(f"{path.name} is not a regular file")
        if info.st_size > max_bytes:
            raise UnsafePath(f"{path.name} is larger than {max_bytes} bytes")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > max_bytes:
        raise UnsafePath(f"{path.name} is larger than {max_bytes} bytes")
    return data.decode("utf-8")


def write_atomic(path: Path, text: str) -> None:
    """Write through a new temporary file, then rename it over `path`."""
    real_directory(path.parent)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def write_json(path: Path, value) -> None:
    write_atomic(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


class Layout:
    """Where one day's files live. The work/TEST marker switches every path to test-D."""

    def __init__(self, staging: Path, mirror: Path, date: str):
        self.staging = staging
        self.mirror = mirror
        self.date = date
        self.work_root = staging / "work"
        self.test = os.path.lexists(self.work_root / "TEST")
        name = f"test-{date}" if self.test else date
        self.day = staging / name
        self.work = self.work_root / name

    @property
    def selection(self) -> Path:
        return self.work / "selection.json"

    @property
    def collection(self) -> Path:
        return self.work / "collection.json"

    @property
    def extracts(self) -> Path:
        return self.work / "extracts.json"

    @property
    def write_started(self) -> Path:
        return self.work / "write-started"


USER_AGENT = "Mozilla/5.0 (compatible; pawhouse-digest/1)"
FETCH_TIMEOUT = 20
FETCH_MAX_BYTES = 3 * 1024 * 1024


class FetchRefused(Exception):
    pass


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, refusal):
        super().__init__()
        self.refusal = refusal

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        reason = self.refusal(newurl)
        if reason:
            raise FetchRefused(f"redirect refused: {reason}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_get(url: str, *, max_bytes: int = FETCH_MAX_BYTES, accept: str = "*/*",
             refusal: Callable[[str], Optional[str]] = url_refusal, headers: Optional[dict] = None) -> bytes:
    """GET a public URL, checking the URL policy on the URL and on every redirect hop."""
    reason = refusal(url)
    if reason:
        raise FetchRefused(reason)
    opener = urllib.request.build_opener(_CheckedRedirects(refusal))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept, **(headers or {})})
    with opener.open(request, timeout=FETCH_TIMEOUT) as response:
        data = response.read(max_bytes + 1)
    if data[:2] == b"\x1f\x8b":  # some feeds send gzip even when it was not asked for
        data = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(data, max_bytes + 1)
    return data[:max_bytes]


def redirect_target(url: str, refusal: Callable[[str], Optional[str]] = url_refusal) -> Optional[str]:
    """Follow one redirect hop without fetching the target, as for t.co links."""
    reason = refusal(url)
    if reason:
        raise FetchRefused(reason)
    opener = urllib.request.build_opener(_NoRedirects())
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(request, timeout=FETCH_TIMEOUT):
            return None
    except HTTPError as error:
        if error.code in (301, 302, 303, 307, 308) and error.headers.get("Location"):
            return urljoin(url, error.headers["Location"])
        raise


WAKE = json.dumps({"wakeAgent": True})
SLEEP = json.dumps({"wakeAgent": False})

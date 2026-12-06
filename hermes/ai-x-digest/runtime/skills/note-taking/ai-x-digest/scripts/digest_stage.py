#!/usr/bin/env python3
"""Stage a written edition for the Mac publisher, or refuse and say why.

The write session puts edition.md, review.md and telegram.txt in
/outbox/digest-staging/work/D/ and runs this once. The script builds the staged
folder: the edition, any changed month or year index, the previous edition with only
its Next line changed, telegram.txt and review.md. It checks them with the installed
verifier, story_identity and the Telegram rules, and writes READY.json last.

While /outbox/digest-staging/work/TEST exists, or with --test, it writes test-D/ and
READY.preview.json and never READY.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Dict, List, Optional

import digest_common as common


HERE = Path(__file__).resolve().parent
OBSIDIAN_SCRIPTS = HERE.parents[1] / "obsidian" / "scripts"
VERIFIER = OBSIDIAN_SCRIPTS / "verify-x-ai-digest-format.py"
READER = "https://daily.nishantkhurana.me/editions/{date}/"
TELEGRAM_MAX_CHARS = 1000
QUOTE = re.compile(r"[\"“]([^\"”]{20,})[\"”]")
INPUT_MAX_BYTES = 512 * 1024


def _identity_module():
    folder = OBSIDIAN_SCRIPTS if (OBSIDIAN_SCRIPTS / "story_identity.py").exists() else HERE.parents[4]
    sys.path.insert(0, str(folder))
    import story_identity

    return story_identity


def link(name: str, label: str) -> str:
    return f"- [[digests/{name}|{label}]]"


def insert_link(text: str, heading: str, line: str) -> str:
    """Put `line` first in the list under `## heading`, unless the list already has it."""
    if line in text.splitlines():
        return text
    rows = text.split("\n")
    try:
        start = rows.index(f"## {heading}")
    except ValueError:
        raise StageError(f"index has no '## {heading}' section")
    index = start + 1
    while index < len(rows) and not rows[index].startswith("- [[") and not rows[index].startswith("## "):
        index += 1
    if index == len(rows) or rows[index].startswith("## "):
        rows[start + 1:start + 1] = ["", line]
    else:
        rows.insert(index, line)
    return "\n".join(rows)


def month_index(year: str, month: str, day_line: str) -> str:
    return (f'---\ntitle: "X-AI-{year}-{month}"\ndate: {year}-{month}-01\ntags: [AI, digest, x, index]\n'
            f"type: digest-month-index\nyear: {year}\nmonth: {month}\n---\n\n# X-AI-{year}-{month}\n"
            f"## Daily digests\n\n{day_line}\n\n## Backlinks\n\n- [[index|Mindscape]]\n"
            f"{link(f'x-ai-{year}', f'X-AI {year}')}\n")


def year_index(year: str, month_line: str, day_line: str) -> str:
    return (f'---\ntitle: "X-AI {year}"\ndate: {year}-01-01\ntags: [AI, digest, x, index]\n'
            f"type: digest-year-index\nyear: {year}\n---\n\n# X-AI {year}\n## Monthly indexes\n\n{month_line}\n\n"
            f"## Recent daily digests\n\n{day_line}\n\n## Backlinks\n\n- [[index|Mindscape]]\n")


class StageError(Exception):
    pass


def staged_files(mirror: Path, date: str, edition: str) -> Dict[str, str]:
    """The edition plus every vault file it changes, keyed by file name."""
    digests = mirror / "digests"
    year, month = date[:4], date[5:7]
    day_line = link(f"x-ai-{date}", f"X-AI-{date}")
    month_line = link(f"x-ai-{year}-{month}", f"X-AI-{year}-{month}")
    files = {f"x-ai-{date}.md": edition}

    month_path = digests / f"x-ai-{year}-{month}.md"
    if month_path.exists():
        current = month_path.read_text(encoding="utf-8")
        updated = insert_link(current, "Daily digests", day_line)
        if updated != current:
            files[month_path.name] = updated
    else:
        files[month_path.name] = month_index(year, month, day_line)

    year_path = digests / f"x-ai-{year}.md"
    if year_path.exists():
        current = year_path.read_text(encoding="utf-8")
        if month_line not in current.splitlines():
            updated = insert_link(current, "Monthly indexes", month_line)
            if "## Recent daily digests" in updated.split("\n"):
                updated = insert_link(updated, "Recent daily digests", day_line)
            files[year_path.name] = updated
    else:
        files[year_path.name] = year_index(year, month_line, day_line)

    earlier = [d for d in common.edition_dates(mirror) if d < date]
    if earlier:
        previous = earlier[-1]
        path = digests / f"x-ai-{previous}.md"
        current = path.read_text(encoding="utf-8")
        updated, count = re.subn(r"^- Next: .*$", f"- Next: [[digests/x-ai-{date}|X-AI-{date}]]", current, flags=re.M)
        if count != 1:
            raise StageError(f"x-ai-{previous}.md has {count} Next lines, expected 1")
        if updated != current:
            files[path.name] = updated
    return files


def edition_problems(mirror: Path, date: str, edition: str) -> List[str]:
    problems = []
    earlier = [d for d in common.edition_dates(mirror) if d < date]
    expected = f"- Previous: [[digests/x-ai-{earlier[-1]}|X-AI-{earlier[-1]}]]" if earlier else "- Previous: None"
    if expected not in edition.splitlines():
        problems.append(f"edition.md Navigation must contain the line: {expected}")
    if "- Next: None" not in edition.splitlines():
        problems.append("edition.md Navigation must contain the line: - Next: None")
    existing = mirror / "digests" / f"x-ai-{date}.md"
    if existing.exists():
        try:
            _identity_module().validate_revision(existing.read_text(encoding="utf-8"), edition)
        except ValueError as error:
            problems.append(f"story identity: {error}")
    return problems


def telegram_problems(mirror: Path, date: str, text: str) -> List[str]:
    problems = []
    lines = [row for row in text.splitlines() if row.strip()]
    if not 2 <= len(lines) <= 5:
        problems.append(f"telegram.txt has {len(lines)} lines, it needs 2 to 5")
    if len(text) >= TELEGRAM_MAX_CHARS:
        problems.append(f"telegram.txt is {len(text)} characters, it must be under {TELEGRAM_MAX_CHARS}")
    url = READER.format(date=date)
    if text.count(url) != 1:
        problems.append(f"telegram.txt must contain {url} exactly once")
    quotes = [" ".join(q.split()) for q in QUOTE.findall(text)]
    if not quotes:
        problems.append("telegram.txt needs one quoted snippet from a published note")
    elif not _in_notes(mirror, quotes):
        problems.append("the quoted snippet in telegram.txt is not word for word in any note under /vault-mirror/public/")
    return problems


def _in_notes(mirror: Path, quotes: List[str]) -> bool:
    """True when any quote appears word for word in a published note. Reads each note once."""
    for path in (mirror / "public").rglob("*.md"):
        text = " ".join(path.read_text(encoding="utf-8").split())
        if any(quote in text for quote in quotes):
            return True
    return False


def run_verifier(files_dir: Path) -> List[str]:
    result = subprocess.run([sys.executable, str(VERIFIER), "--digest-dir", str(files_dir)],
                            capture_output=True, text=True, timeout=120)
    if result.returncode == 0:
        return []
    lines = [row[2:] for row in result.stdout.splitlines() if row.startswith("- ")]
    return [f"verifier: {row}" for row in lines] or [f"verifier exited {result.returncode}: {result.stderr.strip()[-300:]}"]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def clear_files(folder: Path) -> None:
    common.ensure_directory(folder)
    for entry in os.scandir(folder):
        if entry.is_symlink() or not entry.is_file():
            raise StageError(f"{folder}/{entry.name} is not a regular file")
        os.unlink(entry.path)


def stage(staging: Path, mirror: Path, date: str, *, test: bool = False, no_news: bool = False) -> List[str]:
    """Stage date `date`. Return the problems found; an empty list means staged."""
    layout = common.Layout(staging, mirror, date, test=test)
    test, day, work = layout.test, layout.day, layout.work
    name = day.name
    ready = day / ("READY.preview.json" if test else "READY.json")
    if not test and os.path.lexists(day / "READY.json"):
        print(f"{date} is already staged; nothing changed")
        return []
    common.real_directory(work)

    def read(file_name: str) -> str:
        return common.read_regular(work / file_name, INPUT_MAX_BYTES)

    review = read("review.md")
    common.ensure_directory(day)
    record = {"schemaVersion": 1, "date": date, "kind": "scheduled"}
    if no_news:
        if (day / "files").exists():
            clear_files(day / "files")
            os.rmdir(day / "files")
        common.write_atomic(day / "review.md", review)
        common.write_json(ready, {**record, "files": {}, "noNews": True})
        print(f"staged no-news day {name}")
        return []

    edition, telegram = read("edition.md"), read("telegram.txt")
    problems = edition_problems(mirror, date, edition) + telegram_problems(mirror, date, telegram)
    try:
        files = staged_files(mirror, date, edition)
    except StageError as error:
        return problems + [str(error)]
    clear_files(day / "files")
    for file_name, text in files.items():
        common.write_atomic(day / "files" / file_name, text)
    problems += run_verifier(day / "files")
    if problems:
        return problems
    common.write_atomic(day / "telegram.txt", telegram)
    common.write_atomic(day / "review.md", review)
    hashes = {n: sha256((day / "files" / n).read_bytes()) for n in sorted(files)}
    common.write_json(ready, {**record, "files": hashes, "telegram": sha256((day / "telegram.txt").read_bytes())})
    print(f"staged {name}: {', '.join(sorted(files))}" + (" (test, READY.preview.json only)" if test else ""))
    return []


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--date", required=True)
    parser.add_argument("--test", action="store_true", help="stage to test-D with READY.preview.json")
    parser.add_argument("--no-news", action="store_true", help="stage only review.md and a no-news READY.json")
    parser.add_argument("--staging", type=Path, default=Path("/outbox/digest-staging"))
    parser.add_argument("--mirror", type=Path, default=Path("/vault-mirror"))
    args = parser.parse_args(argv)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        parser.error("--date must be YYYY-MM-DD")
    try:
        problems = stage(args.staging, args.mirror, args.date, test=args.test, no_news=args.no_news)
    except (common.UnsafePath, StageError) as error:
        problems = [str(error)]
    if problems:
        print("not staged; fix these and run the same command again:")
        for problem in problems:
            print(f"- {problem}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

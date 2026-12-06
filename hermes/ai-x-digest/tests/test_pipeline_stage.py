import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest


PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / "runtime/skills/note-taking/ai-x-digest/scripts"))
import digest_stage as stage


FIXTURE = (PACKAGE.parents[1] / "apps/daily/tests/fixtures/editorial-v2-four-stories.md").read_text(encoding="utf-8")
QUOTE = "Sometimes it needs to become simpler, and that is a different kind of work."
DIGEST_NAME = re.compile(r"^x-ai-[0-9]{4}(-[0-9]{2}){0,2}\.md$")  # the Mac publisher's rule


def edition_for(day, previous):
    month = day[:7]
    return (FIXTURE.replace("2026-10-15", day).replace("2026-10-14", previous)
            .replace("2026-10", month).replace("x-ai-2026|X-AI 2026", f"x-ai-{day[:4]}|X-AI {day[:4]}"))


MONTH = """---
title: "X-AI-2026-12"
date: 2026-12-01
tags: [AI, digest, x, index]
type: digest-month-index
year: 2026
month: 12
---

# X-AI-2026-12
## Daily digests

- [[digests/x-ai-2026-12-05|X-AI-2026-12-05]]

## Backlinks

- [[index|Mindscape]]
- [[digests/x-ai-2026|X-AI 2026]]
"""

YEAR = """---
title: "X-AI 2026"
date: 2026-01-01
tags: [AI, digest, x, index]
type: digest-year-index
year: 2026
---

# X-AI 2026
## Monthly indexes

- [[digests/x-ai-2026-12|X-AI-2026-12]]
- [[digests/x-ai-2026-11|X-AI-2026-11]]

## Recent daily digests

- [[digests/x-ai-2026-12-01|X-AI-2026-12-01]]

## Backlinks

- [[index|Mindscape]]"""


def telegram(day="2026-12-06", url_times=1, quote=QUOTE):
    url = f"https://daily.nishantkhurana.me/editions/{day}/"
    return "Today: three stories.\n" + f'From your notes: "{quote}"\n' + "\n".join([url] * url_times) + "\n"


class Fixture:
    def __init__(self, day="2026-12-06", previous="2026-12-05", month=MONTH, year=YEAR):
        self.day = day
        self.mirror = Path(tempfile.mkdtemp())
        self.staging = Path(tempfile.mkdtemp())
        digests = self.mirror / "digests"
        digests.mkdir()
        (digests / f"x-ai-{previous}.md").write_text(edition_for(previous, "2026-12-04"), encoding="utf-8")
        if month is not None:
            (digests / "x-ai-2026-12.md").write_text(month, encoding="utf-8")
        (digests / "x-ai-2026.md").write_text(year, encoding="utf-8")
        notes = self.mirror / "public" / "notes"
        notes.mkdir(parents=True)
        (notes / "simple.md").write_text(f"---\ntitle: s\n---\n\nA hard life does not always need to become easier. {QUOTE}\n", encoding="utf-8")
        self.work = self.staging / "work" / day
        self.work.mkdir(parents=True)

    def write(self, edition=None, telegram_text=None, review="Review notes.\n"):
        (self.work / "edition.md").write_text(edition or edition_for(self.day, "2026-12-05"), encoding="utf-8")
        (self.work / "telegram.txt").write_text(telegram_text or telegram(self.day), encoding="utf-8")
        (self.work / "review.md").write_text(review, encoding="utf-8")
        return self

    def run(self, *flags):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = stage.main(["--date", self.day, "--staging", str(self.staging), "--mirror", str(self.mirror), *flags])
        return code, output.getvalue()


def snapshot(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


class StageTest(unittest.TestCase):
    def test_valid_edition_stages_indexes_previous_and_ready(self):
        fx = Fixture().write()
        code, output = fx.run()
        self.assertEqual(code, 0, output)
        day = fx.staging / "2026-12-06"
        staged = sorted(p.name for p in (day / "files").iterdir())
        self.assertEqual(staged, ["x-ai-2026-12-05.md", "x-ai-2026-12-06.md", "x-ai-2026-12.md"])
        month = (day / "files" / "x-ai-2026-12.md").read_text()
        self.assertLess(month.index("x-ai-2026-12-06"), month.index("x-ai-2026-12-05"))
        before = (fx.mirror / "digests" / "x-ai-2026-12-05.md").read_text().splitlines()
        after = (day / "files" / "x-ai-2026-12-05.md").read_text().splitlines()
        changed = [(a, b) for a, b in zip(before, after) if a != b]
        self.assertEqual(changed, [("- Next: None", "- Next: [[digests/x-ai-2026-12-06|X-AI-2026-12-06]]")])
        ready = json.loads((day / "READY.json").read_text())
        self.assertEqual((ready["schemaVersion"], ready["date"], ready["kind"]), (1, "2026-12-06", "scheduled"))
        for name, digest in ready["files"].items():
            self.assertRegex(name, DIGEST_NAME)
            self.assertEqual(hashlib.sha256((day / "files" / name).read_bytes()).hexdigest(), digest)
        self.assertEqual(hashlib.sha256((day / "telegram.txt").read_bytes()).hexdigest(), ready["telegram"])
        self.assertTrue((day / "review.md").exists())

    def test_new_month_creates_month_index_and_updates_year(self):
        fx = Fixture(day="2027-01-02", previous="2026-12-31", month=None)
        fx.write(edition=edition_for("2027-01-02", "2026-12-31"))
        code, output = fx.run()
        self.assertEqual(code, 0, output)
        files = fx.staging / "2027-01-02" / "files"
        self.assertIn("- [[digests/x-ai-2027-01-02|X-AI-2027-01-02]]", (files / "x-ai-2027-01.md").read_text())
        self.assertIn("- [[digests/x-ai-2027-01|X-AI-2027-01]]", (files / "x-ai-2027.md").read_text())

    def test_verifier_rejection_leaves_no_ready(self):
        broken = edition_for("2026-12-06", "2026-12-05").replace("## Backlinks", "## Links")
        fx = Fixture().write(edition=broken)
        code, output = fx.run()
        self.assertEqual(code, 1)
        self.assertIn("verifier:", output)
        self.assertFalse((fx.staging / "2026-12-06" / "READY.json").exists())

    def test_quote_not_in_notes_is_refused(self):
        fx = Fixture().write(telegram_text=telegram(quote="A sentence nobody ever wrote in any note at all."))
        code, output = fx.run()
        self.assertEqual(code, 1)
        self.assertIn("not word for word", output)
        self.assertFalse((fx.staging / "2026-12-06" / "READY.json").exists())

    def test_edition_url_twice_is_refused(self):
        fx = Fixture().write(telegram_text=telegram(url_times=2))
        code, output = fx.run()
        self.assertEqual(code, 1)
        self.assertIn("exactly once", output)

    def test_changed_story_id_is_refused(self):
        fx = Fixture().write()
        (fx.mirror / "digests" / "x-ai-2026-12-06.md").write_text(edition_for("2026-12-06", "2026-12-05"), encoding="utf-8")
        revised = edition_for("2026-12-06", "2026-12-05").replace("story-id: gloss-x-import", "story-id: gloss-renamed")
        fx.write(edition=revised)
        code, output = fx.run()
        self.assertEqual(code, 1)
        self.assertIn("story identity: removed story-id gloss-x-import", output)

    def test_wrong_previous_link_is_refused(self):
        fx = Fixture().write(edition=edition_for("2026-12-06", "2026-12-01"))
        code, output = fx.run()
        self.assertEqual(code, 1)
        self.assertIn("- Previous: [[digests/x-ai-2026-12-05|X-AI-2026-12-05]]", output)

    def test_test_flag_writes_preview_only(self):
        fx = Fixture()
        fx.work = fx.staging / "work" / "test-2026-12-06"
        fx.work.mkdir(parents=True)
        fx.write()
        code, output = fx.run("--test")
        self.assertEqual(code, 0, output)
        self.assertTrue((fx.staging / "test-2026-12-06" / "READY.preview.json").exists())
        self.assertFalse(list(fx.staging.rglob("READY.json")))
        self.assertFalse((fx.staging / "2026-12-06").exists())

    def test_marker_forces_test_mode_without_flag(self):
        fx = Fixture()
        (fx.staging / "work" / "TEST").write_text("", encoding="utf-8")
        fx.work = fx.staging / "work" / "test-2026-12-06"
        fx.work.mkdir(parents=True)
        fx.write()
        code, output = fx.run()
        self.assertEqual(code, 0, output)
        self.assertTrue((fx.staging / "test-2026-12-06" / "READY.preview.json").exists())
        self.assertFalse(list(fx.staging.rglob("READY.json")))

    def test_existing_ready_leaves_folder_unchanged(self):
        fx = Fixture().write()
        self.assertEqual(fx.run()[0], 0)
        day = fx.staging / "2026-12-06"
        before = snapshot(day)
        fx.write(edition="changed", telegram_text="changed")
        code, output = fx.run()
        self.assertEqual(code, 0)
        self.assertIn("already staged", output)
        self.assertEqual(snapshot(day), before)

    def test_no_news_stages_review_and_flag_only(self):
        fx = Fixture()
        (fx.work / "review.md").write_text("Nothing qualified.\n", encoding="utf-8")
        code, output = fx.run("--no-news")
        self.assertEqual(code, 0, output)
        day = fx.staging / "2026-12-06"
        ready = json.loads((day / "READY.json").read_text())
        self.assertEqual((ready["files"], ready["noNews"]), ({}, True))
        self.assertFalse((day / "files").exists())
        self.assertFalse((day / "telegram.txt").exists())

    def test_symlinked_input_is_refused(self):
        fx = Fixture().write()
        os.unlink(fx.work / "review.md")
        os.symlink(fx.mirror / "public" / "notes" / "simple.md", fx.work / "review.md")
        code, output = fx.run()
        self.assertEqual(code, 1)
        self.assertIn("review.md", output)


if __name__ == "__main__":
    unittest.main()

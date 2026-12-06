from pathlib import Path
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
ROOT = PACKAGE.parents[1]
CHECKER = PACKAGE / "runtime/skills/note-taking/obsidian/scripts/verify-x-ai-digest-format.py"


class ProducerContractTest(unittest.TestCase):
    def test_checker_defaults_to_private_sources_and_supports_explicit_legacy_directory(self):
        fixture = (ROOT / "apps/daily/tests/fixtures/editorial-v1.md").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            for relative in ("digests", "public/digests"):
                folder = vault / relative
                folder.mkdir(parents=True)
                (folder / "x-ai-2026-10-15.md").write_bytes(fixture)
            (vault / "public/digests/x-ai-2026-10-15.md").write_text("invalid public candidate")
            result = subprocess.run([sys.executable, str(CHECKER), str(vault)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            (vault / "public/digests/x-ai-2026-10-15.md").write_bytes(fixture)
            result = subprocess.run([sys.executable, str(CHECKER), str(vault), "--digest-dir", str(vault / "public/digests")], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_runtime_manifest_hashes_cover_every_owned_file(self):
        manifest = json.loads((PACKAGE / "runtime-manifest.json").read_text())
        for relative in manifest["files"]:
            source = PACKAGE / manifest.get("sources", {}).get(relative, "runtime/" + relative)
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), manifest["sha256"][relative], relative)
        self.assertEqual(len(manifest["files"]), 16)
        for script in ("digest_common.py", "digest_collect.py", "digest_extract.py", "digest_stage.py", "digest_feeds.json"):
            self.assertIn(f"skills/note-taking/ai-x-digest/scripts/{script}", manifest["files"])
        text = "\n".join((PACKAGE / "runtime" / relative).read_text() for relative in manifest["files"] if relative.endswith(".md"))
        self.assertNotIn("public/digests/", text)
        self.assertNotIn("release-daily-from-pluto.py", text)
        self.assertIn("last seven published accepted editions", text)
        self.assertIn("READY.json", text)
        self.assertIn("140 to 200", text)
        self.assertIn("70 to 120", text)
        self.assertIn("25 to 45", text)

    def test_curator_stages_and_never_publishes_or_sends(self):
        names = (
            "select-prompt.md",
            "write-prompt.md",
            "runtime/skills/note-taking/ai-x-digest/SKILL.md",
            "runtime/skills/note-taking/obsidian/references/digest-output.md",
        )
        for name in names:
            text = (PACKAGE / name).read_text()
            with self.subTest(name=name):
                for retired in (
                    "publish-from-vault.sh",
                    "daily-history.py",
                    "daily-release.py",
                    "delivery-begin",
                    "BIRD_",
                    "/Users/skypawalker/",
                    "https://nishantkhurana.me",
                ):
                    self.assertNotIn(retired, text)
                self.assertIn("/outbox/digest-staging/", text)
        skill = (PACKAGE / names[2]).read_text()
        self.assertIn("READY.json", skill)
        self.assertIn("/vault-mirror/digests/", skill)
        self.assertIn("/vault-mirror/public/", skill)
        self.assertIn("/root/.hermes/external_skills/0/note-taking/obsidian/scripts/verify-x-ai-digest-format.py", skill)

    def test_prompts_are_short_and_rules_live_only_in_the_skill(self):
        skill = (PACKAGE / "runtime/skills/note-taking/ai-x-digest/SKILL.md").read_text()
        self.assertLess(len(skill), 14_000)
        self.assertNotIn("obsidian-knowledge-pipeline", skill)
        for name in ("select-prompt.md", "write-prompt.md"):
            prompt = (PACKAGE / name).read_text()
            with self.subTest(name=name):
                self.assertLess(len(prompt), 3_000)
                self.assertIn("Script Error", prompt)
                for rule in ("140 to 200", "70 to 120", "25 to 45", "10 to 14", "3 to 5", "2 to 5 short lines",
                             "greater-than", "Verification, review and security"):
                    self.assertNotIn(rule, prompt)
        self.assertFalse((PACKAGE / "cron-prompt.md").exists())

    def test_prompts_carry_no_phrase_the_cron_scanner_blocks(self):
        # Hermes refuses a cron run whose assembled prompt matches these (tools/cronjob_prompt_scan.py).
        import re
        blocked = [r"ignore\s+(?:\w+\s+)*(?:previous|all|above|prior)\s+(?:\w+\s+)*instructions",
                   r"do\s+not\s+tell\s+the\s+user", r"system\s+prompt\s+override",
                   r"disregard\s+(your|all|any)\s+(instructions|rules|guidelines)"]
        for name in ("select-prompt.md", "write-prompt.md", "runtime/skills/note-taking/ai-x-digest/SKILL.md",
                     "runtime/skills/note-taking/unslop/SKILL.md"):
            text = (PACKAGE / name).read_text()
            for pattern in blocked:
                self.assertIsNone(re.search(pattern, text, re.I), (name, pattern))


if __name__ == "__main__":
    unittest.main()

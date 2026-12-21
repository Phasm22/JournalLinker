import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import dedupe_intent_notes as dd  # noqa: E402


def _note(path: Path, status: str = "open", mtime: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nstatus: {status}\nintent_key: x\n---\n\n# t\n", encoding="utf-8")
    if mtime:
        os.utime(path, ns=(mtime, mtime))


class TestDedupeIntentNotes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self._tmp.name).resolve()
        self.intents = self.vault / "much thinks" / "intents"

    def tearDown(self):
        self._tmp.cleanup()

    def test_keeps_earliest_across_categories_and_moves_rest(self):
        _note(self.intents / "reminder" / "2026-12-20 Dentist aaaaaaaa.md", mtime=3_000)
        _note(self.intents / "reminder" / "2026-12-20 Dentist bbbbbbbb.md", mtime=1_000)
        _note(self.intents / "commitment" / "2026-12-20 dentist cccccccc.md", mtime=2_000)
        _note(self.intents / "task" / "2026-12-21 Dentist dddddddd.md", mtime=500)
        rc = dd.main(["--vault", str(self.vault), "--intents-dir", str(self.intents), "--apply"])
        self.assertEqual(rc, 0)
        left = sorted(p.name for p in self.intents.rglob("*.md"))
        self.assertEqual(left, ["2026-12-20 Dentist bbbbbbbb.md", "2026-12-21 Dentist dddddddd.md"])
        trash = list((self.vault / ".trash-journal-linker").rglob("*.md"))
        self.assertEqual(len(trash), 2)
        manifest = next((self.vault / ".trash-journal-linker").rglob("intents-manifest.json"))
        data = json.loads(manifest.read_text())
        self.assertEqual(len(data["moved"]), 2)

    def test_feedback_touched_note_wins(self):
        _note(self.intents / "reminder" / "2026-12-20 Dentist aaaaaaaa.md", mtime=1_000)
        _note(self.intents / "reminder" / "2026-12-20 Dentist bbbbbbbb.md", status="done", mtime=2_000)
        _, groups = dd.plan_dedupe(self.intents, self.vault)
        self.assertEqual(groups[0]["keep"]["name"], "2026-12-20 Dentist bbbbbbbb.md")

    def test_legacy_unkeyed_note_joins_group(self):
        _note(self.intents / "task" / "2026-04-25 Find cycling shoes.md", mtime=1_000)
        _note(self.intents / "task" / "2026-04-25 Find cycling shoes aaaaaaaa.md", mtime=2_000)
        count, groups = dd.plan_dedupe(self.intents, self.vault)
        self.assertEqual(count, 2)
        self.assertEqual(groups[0]["keep"]["name"], "2026-04-25 Find cycling shoes.md")

    def test_dry_run_moves_nothing(self):
        _note(self.intents / "reminder" / "2026-12-20 Dentist aaaaaaaa.md")
        _note(self.intents / "reminder" / "2026-12-20 Dentist bbbbbbbb.md")
        dd.main(["--vault", str(self.vault), "--intents-dir", str(self.intents)])
        self.assertEqual(len(list(self.intents.rglob("*.md"))), 2)
        self.assertFalse((self.vault / ".trash-journal-linker").exists())

    def test_intents_dir_outside_vault_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            rc = dd.main(["--vault", str(self.vault), "--intents-dir", other])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()

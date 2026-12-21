#!/usr/bin/env python3
"""Collapse duplicate intent notes that share a date and title.

Before key v4 (2026-12-21) a journal note saved repeatedly while being
written produced one cortex note per save, often across categories:
``reminder/<date> <title> <key8>.md`` several times over, plus copies
under other categories. This keeps one note per (date, title) and moves the
rest out of the intents tree.

Dry-run by default. Prints each group, the file it keeps and the files it
would move. The keeper is a note whose status is no longer ``open`` (feedback
touched it) if there is one, else the earliest-written file.

--apply moves the others to
``<vault>/.trash-journal-linker/<YYYY-MM-DD>/intents/<category>/`` and writes
``intents-manifest.json`` there. It never deletes a note.

Paths are confined to the vault the same way as dedupe_wellness_notes.py.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import date
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from dedupe_wellness_notes import PathViolation, _has_dotdot, _unique_dest, confine  # noqa: E402

NOTE_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (.+?)(?: ([0-9a-f]{8}|note))?\.md$")
STATUS_RE = re.compile(r"^status:\s*(\S+)", re.MULTILINE)


def _read_note(path: Path, category: str) -> dict | None:
    m = NOTE_NAME_RE.match(path.name)
    if not m:
        return None
    text = path.read_text(encoding="utf-8")
    status_m = STATUS_RE.search(text.split("\n---", 1)[0]) if text.startswith("---") else None
    return {
        "path": path,
        "name": path.name,
        "category": category,
        "date": m.group(1),
        "title": m.group(2),
        "status": (status_m.group(1) if status_m else "open"),
        "mtime_ns": path.stat().st_mtime_ns,
    }


def choose_keeper(records: list[dict]) -> tuple[dict, list[dict]]:
    touched = [r for r in records if r["status"] != "open"]
    pool = touched or records
    keep = min(pool, key=lambda r: (r["mtime_ns"], r["category"], r["name"]))
    return keep, [r for r in records if r["path"] != keep["path"]]


def plan_dedupe(intents_dir: Path, vault: Path) -> tuple[int, list[dict]]:
    note_count = 0
    grouped: dict[tuple[str, str], list[dict]] = {}
    for cat_dir in sorted(p for p in intents_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
        for path in sorted(cat_dir.glob("*.md")):
            confined = confine(vault, path)
            if not confined.is_file():
                continue
            record = _read_note(confined, cat_dir.name)
            if record is None:
                continue
            note_count += 1
            grouped.setdefault((record["date"], record["title"].casefold()), []).append(record)
    groups: list[dict] = []
    for key in sorted(grouped):
        records = grouped[key]
        if len(records) < 2:
            continue
        keep, moves = choose_keeper(records)
        groups.append({"date": key[0], "title": keep["title"], "keep": keep, "moves": moves})
    return note_count, groups


def format_report(note_count: int, groups: list[dict], *, apply: bool) -> str:
    lines = [
        "apply" if apply else "dry-run",
        f"intent_notes: {note_count}",
        f"groups: {len(groups)}",
        f"move: {sum(len(g['moves']) for g in groups)}",
    ]
    for g in groups:
        lines.append(f"GROUP {g['date']} {g['title']!r} files={1 + len(g['moves'])}")
        k = g["keep"]
        lines.append(f"  KEEP {k['category']}/{k['name']} status={k['status']}")
        for r in sorted(g["moves"], key=lambda r: (r["category"], r["name"])):
            lines.append(f"  MOVE {r['category']}/{r['name']} status={r['status']}")
    return "\n".join(lines)


def apply_moves(vault: Path, groups: list[dict], run_date: str | None = None) -> Path:
    day = run_date or date.today().isoformat()
    base = confine(vault, vault / ".trash-journal-linker" / day / "intents")
    base.mkdir(parents=True, exist_ok=True)
    moved: list[dict] = []
    for g in groups:
        for r in g["moves"]:
            dest_dir = confine(vault, base / r["category"])
            dest_dir.mkdir(parents=True, exist_ok=True)
            src = confine(vault, r["path"])
            dest = confine(vault, _unique_dest(dest_dir, r["name"]))
            shutil.move(str(src), str(dest))
            moved.append({
                "file": src.relative_to(vault).as_posix(),
                "to": dest.relative_to(vault).as_posix(),
                "kept": g["keep"]["path"].relative_to(vault).as_posix(),
            })
    manifest_path = _unique_dest(base, "intents-manifest.json")
    manifest_path.write_text(
        json.dumps({
            "reason": "duplicate intent notes (same date+title) from pre-v4 intent keys",
            "moved": moved,
            "kept": [g["keep"]["path"].relative_to(vault).as_posix() for g in groups],
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dedupe intent notes. Dry-run unless --apply.")
    parser.add_argument("--vault", required=True, help="Vault root. Every path must stay inside it.")
    parser.add_argument("--intents-dir", required=True, help="Intents (cortex) directory inside the vault.")
    parser.add_argument("--apply", action="store_true", help="Move duplicates into .trash-journal-linker/")
    args = parser.parse_args(argv)
    try:
        raw_vault = Path(args.vault).expanduser()
        if _has_dotdot(raw_vault) or raw_vault.is_symlink() or not raw_vault.is_dir():
            raise PathViolation("bad vault path")
        vault = raw_vault.resolve(strict=True)
        intents = confine(vault, Path(args.intents_dir).expanduser())
        if not intents.is_dir():
            raise PathViolation("intents dir is not a directory")
        note_count, groups = plan_dedupe(intents, vault)
        print(format_report(note_count, groups, apply=args.apply))
        if args.apply and groups:
            manifest = apply_moves(vault, groups)
            print(f"manifest: {manifest.relative_to(vault).as_posix()}")
    except PathViolation as exc:
        print(f"rejected: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

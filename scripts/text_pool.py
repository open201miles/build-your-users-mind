#!/usr/bin/env python3
"""Private pool of the user's own texts and corrections, for writing in their style.

    text_pool.py --pool DIR add sample.json
    text_pool.py --pool DIR query --unit headline --genre social-post --topic economy
    text_pool.py --pool DIR export OUT
    text_pool.py --pool DIR revoke T_0123456789abcdef0123

The pool never lives in a git repository. Samples are redacted before they are stored."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date
from pathlib import Path

from pipeline_common import (
    DEFAULT_REDACTIONS,
    atomic_write_jsonl,
    atomic_write_text,
    load_jsonl,
    load_redaction_rules,
    redact,
)

UNITS = ("headline", "hook", "closing", "subject", "body", "full")
AUTHORSHIP = ("edited_llm", "self", "llm_approved")  # also the order of preference in a query
CONSENT = ("public", "private-ok", "pending")
LESSON_STATUS = ("hypothesis", "confirmed")
REQUIRED = {"unit", "genre", "date", "authorship", "consent", "third_parties", "text"}
OPTIONAL = {"topics", "register", "draft", "parent", "source_ref", "lesson", "lesson_status"}
TAG = re.compile(r"[a-z0-9äöüß]+(?:-[a-z0-9äöüß]+)*")
SAMPLE_ID = re.compile(r"T_[0-9a-f]{20}")
EXPORT_MARK = ".text-pool-export"
STAGES = ("exact", "other topic", "other genre")


def outside_git(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    for folder in (resolved, *resolved.parents):
        git = folder / ".git"
        if git.is_file() or (git / "HEAD").exists():  # a file in worktrees and submodules; an empty folder is no repository
            raise ValueError(f"private texts must not live in a git repository: {folder}")
    return resolved


def validate(sample: dict[str, object]) -> None:
    """Messages name the field, never its content."""
    if missing := sorted(REQUIRED - sample.keys()):
        raise ValueError(f"missing fields: {', '.join(missing)}")
    if unknown := sample.keys() - REQUIRED - OPTIONAL:
        raise ValueError(f"{len(unknown)} unknown field(s); allowed: {', '.join(sorted(REQUIRED | OPTIONAL))}")
    for field, allowed in (("unit", UNITS), ("authorship", AUTHORSHIP), ("consent", CONSENT)):
        if sample[field] not in allowed:
            raise ValueError(f"{field} must be one of: {', '.join(allowed)}")
    for field in ("genre", "topics"):
        tags = sample.get(field, [])
        if not isinstance(tags, list) or not all(isinstance(t, str) and TAG.fullmatch(t) for t in tags):
            raise ValueError(f"{field} must be a list of lower-case tags such as social-post")
    if not sample["genre"]:
        raise ValueError("genre needs at least one tag")
    if "register" in sample and not (isinstance(sample["register"], str) and TAG.fullmatch(sample["register"])):
        raise ValueError("register must be a lower-case tag")
    for field in ("text", "draft", "source_ref", "lesson"):
        if field in sample and not (isinstance(sample[field], str) and sample[field].strip()):
            raise ValueError(f"{field} must be non-empty text")
    if ("draft" in sample) != (sample["authorship"] == "edited_llm"):
        raise ValueError("draft belongs to authorship edited_llm, and only there")
    if sample.get("draft") == sample["text"]:
        raise ValueError("draft and text are equal: use authorship llm_approved")
    if not isinstance(sample["third_parties"], bool):
        raise ValueError("third_parties must be true or false")
    if ("lesson" in sample) != ("lesson_status" in sample) or sample.get("lesson_status", "hypothesis") not in LESSON_STATUS:
        raise ValueError(f"lesson needs lesson_status: {' or '.join(LESSON_STATUS)}")
    if "parent" in sample and not (isinstance(sample["parent"], str) and SAMPLE_ID.fullmatch(sample["parent"])):
        raise ValueError("parent must be the id of a sample")
    try:
        valid_date = date.fromisoformat(sample["date"]).isoformat() == sample["date"]  # type: ignore[arg-type]
    except (TypeError, ValueError):
        valid_date = False
    if not valid_date:
        raise ValueError("date must be YYYY-MM-DD")


class Pool:
    def __init__(self, folder: Path):
        self.path = outside_git(folder) / "samples.jsonl"
        self.samples = load_jsonl(self.path) if self.path.exists() else []

    def save(self) -> None:
        atomic_write_jsonl(self.path, self.samples)

    def add(self, sample: dict[str, object], redaction_rules: str = "") -> dict[str, object]:
        validate(sample)
        rules = load_redaction_rules(redaction_rules)
        if sample["third_parties"] and len(rules) == len(DEFAULT_REDACTIONS):
            raise ValueError("texts that mention other people need --redaction-rules for their names")
        stored, count = dict(sample), 0
        for field in ("text", "draft", "source_ref", "lesson"):
            if field in stored:
                stored[field], hits = redact(str(stored[field]), rules)
                count += hits
        content = json.dumps([stored["unit"], stored["text"], stored.get("draft", "")], ensure_ascii=False)
        stored = {"id": "T_" + hashlib.sha256(content.encode("utf-8")).hexdigest()[:20], **stored, "redactions": count}
        ids = {s["id"] for s in self.samples}
        if stored["id"] in ids:
            raise ValueError(f"already in the pool: {stored['id']}")
        if "parent" in stored and stored["parent"] not in ids:
            raise ValueError("parent is not in the pool")
        self.samples.append(stored)
        self.save()
        return stored

    def revoke(self, sample_id: str) -> int:
        """Deletes a sample and everything cut out of it."""
        gone = {sample_id} & {s["id"] for s in self.samples}
        if not gone:
            raise ValueError("no sample with this id")
        while more := {s["id"] for s in self.samples if s.get("parent") in gone} - gone:
            gone |= more
        self.samples = [s for s in self.samples if s["id"] not in gone]
        self.save()
        return len(gone)

    def usable(self) -> list[dict[str, object]]:
        """Samples with consent. A part of a text without consent has none either."""
        by_id = {s["id"]: s for s in self.samples}

        def allowed(sample: dict[str, object] | None) -> bool:
            while sample:
                if sample["consent"] not in ("public", "private-ok"):
                    return False
                sample = by_id.get(sample.get("parent"))
            return True

        return [s for s in self.samples if allowed(s)]

    def query(self, unit: str, genre: str = "", topics: tuple[str, ...] = (), count: int = 5) -> dict[str, object]:
        """Fills up with less fitting samples instead of returning nothing, and says so."""
        ranked = []
        for sample in self.usable():
            if sample["unit"] != unit:
                continue
            hits = len(set(topics) & set(sample.get("topics", [])))  # type: ignore[call-overload]
            stage = 2 if genre and genre not in sample["genre"] else 1 if topics and not hits else 0  # type: ignore[operator]
            newest_first = -date.fromisoformat(str(sample["date"])).toordinal()
            ranked.append(((stage, AUTHORSHIP.index(str(sample["authorship"])), -hits, newest_first, sample["id"]), sample))
        ranked.sort(key=lambda item: item[0])
        fields = ("id", "text", "draft", "authorship", "genre", "topics", "date", "source_ref", "lesson", "lesson_status")
        matches = [{"match": STAGES[key[0]], **{f: s[f] for f in fields if f in s}} for key, s in ranked[:count]]
        notes = ["Take over how it is built, not the words."]
        exact = sum(key[0] == 0 for key, _ in ranked)
        if exact < count:
            notes.append(f"Thin pool: {exact} exact match(es) for this query.")
        return {"samples": matches, "notes": notes}

    def export(self, out: Path, genre: str = "") -> dict[str, int]:
        """Writes the two inputs of a style ranker: own texts, and pairs of draft and approved version."""
        out = outside_git(out)
        folder = outside_git(out / "samples")  # could be a link to somewhere else
        mark = out / EXPORT_MARK
        if out.exists() and any(out.iterdir()) and not mark.exists():
            raise ValueError(f"not empty and not an earlier export: {out}")
        atomic_write_text(mark, "Written by text_pool.py export, which replaces the files here.\n")
        chosen = [s for s in self.usable() if not genre or genre in s["genre"]]  # type: ignore[operator]
        whole = {s["id"] for s in chosen if s["authorship"] == "self"}
        own = [s for s in chosen if s["id"] in whole and s.get("parent") not in whole]  # do not count a part twice
        pairs = [s for s in chosen if s["authorship"] == "edited_llm"]
        for old in folder.glob("T_*.txt"):  # a revoked sample must not survive in an older export
            if SAMPLE_ID.fullmatch(old.stem):
                old.unlink()
        for sample in own:
            atomic_write_text(folder / f"{sample['id']}.txt", str(sample["text"]) + "\n")
        atomic_write_jsonl(out / "pairs.jsonl", [{"draft": s["draft"], "final": s["text"]} for s in pairs])
        return {"samples": len(own), "pairs": len(pairs), "sample_words": sum(len(str(s["text"]).split()) for s in own)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--pool", type=Path, required=True, help="private folder outside every git repository")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="redact and store one sample")
    add.add_argument("sample", type=Path, help="JSON file, see schemas/text-sample.schema.json")
    add.add_argument("--redaction-rules", default="", help="custom JSON rules, in addition to the built-in ones")
    query = commands.add_parser("query", help="find examples for a text part")
    query.add_argument("--unit", choices=UNITS, required=True)
    query.add_argument("--genre", default="")
    query.add_argument("--topic", action="append", default=[])
    query.add_argument("--k", type=int, default=5)
    export = commands.add_parser("export", help="write samples/ and pairs.jsonl for a style ranker")
    export.add_argument("out", type=Path)
    export.add_argument("--genre", default="")
    revoke = commands.add_parser("revoke", help="delete a sample and its parts")
    revoke.add_argument("id")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        pool = Pool(args.pool)
        if args.command == "add":
            try:
                sample = json.loads(args.sample.read_text(encoding="utf-8-sig"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"sample is not valid JSON (line {exc.lineno})") from None
            if not isinstance(sample, dict):
                raise ValueError("sample must be a JSON object")
            stored = pool.add(sample, args.redaction_rules)
            result: object = {"id": stored["id"], "redactions": stored["redactions"]}
        elif args.command == "query":
            if args.k < 1:
                raise ValueError("--k must be at least 1")
            result = pool.query(args.unit, args.genre, tuple(args.topic), args.k)
        elif args.command == "export":
            result = pool.export(args.out, args.genre)
        else:
            result = {"deleted": pool.revoke(args.id), "note": "Run export again to update earlier exports."}
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

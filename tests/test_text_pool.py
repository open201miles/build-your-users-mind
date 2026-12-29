from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import text_pool as tp  # noqa: E402


def sample(**changes: object) -> dict[str, object]:
    base: dict[str, object] = {
        "unit": "headline", "genre": ["social-post"], "topics": ["economy"], "date": "2026-01-01",
        "authorship": "self", "consent": "private-ok", "third_parties": False, "text": "A headline",
    }
    return {k: v for k, v in (base | changes).items() if v is not None}


def repository(folder: Path) -> Path:
    (folder / ".git").mkdir(parents=True)
    (folder / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return folder


class PoolCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.pool = tp.Pool(self.tmp / "pool")

    def run_cli(self, *args: object) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tp.main(["--pool", str(self.tmp / "pool"), *map(str, args)])
        return code, out.getvalue(), err.getvalue()


class Storage(PoolCase):
    def test_add_redacts_every_text_field_before_storing(self) -> None:
        self.pool.add(sample(authorship="edited_llm", text="Write to a@example.org", draft="Mail b@example.org",
                             source_ref="mail from c@example.org", lesson="not d@example.org", lesson_status="hypothesis"))
        stored = self.pool.path.read_text(encoding="utf-8")
        self.assertNotIn("example.org", stored)
        self.assertEqual(json.loads(stored)["redactions"], 4)

    def test_refuses_git_repositories_for_pool_and_export(self) -> None:
        repository(self.tmp / "repo")
        (self.tmp / "worktree").mkdir()
        (self.tmp / "worktree" / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
        for call in (lambda: tp.Pool(self.tmp / "repo" / "private" / "pool"),
                     lambda: tp.Pool(self.tmp / "worktree" / "pool"),
                     lambda: self.pool.export(self.tmp / "repo" / "out")):
            with self.assertRaisesRegex(ValueError, "git repository"):
                call()
        self.assertFalse((self.tmp / "repo" / "out").exists())

    def test_an_empty_git_folder_is_no_repository(self) -> None:
        (self.tmp / "synced" / ".git" / "info").mkdir(parents=True)
        self.assertEqual(tp.Pool(self.tmp / "synced" / "pool").add(sample())["redactions"], 0)

    def test_refuses_a_linked_samples_folder_inside_a_repository(self) -> None:
        self.pool.add(sample())
        target, out = self.tmp / "repo" / "data", self.tmp / "out"
        repository(self.tmp / "repo")
        target.mkdir()
        out.mkdir()
        old = target / ("T_" + "0" * 20 + ".txt")
        old.write_text("keep", encoding="utf-8")
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(out / "samples"), str(target)], check=True, capture_output=True)
        else:
            (out / "samples").symlink_to(target, target_is_directory=True)
        (out / tp.EXPORT_MARK).touch()
        with self.assertRaisesRegex(ValueError, "git repository"):
            self.pool.export(out)
        self.assertEqual([p.name for p in target.iterdir()], [old.name])

    def test_other_people_need_custom_rules(self) -> None:
        rules = self.tmp / "rules.json"
        rules.write_text("[]", encoding="utf-8")
        for path in ("", str(rules)):
            with self.assertRaisesRegex(ValueError, "redaction-rules"):
                self.pool.add(sample(third_parties=True), path)
        rules.write_text('[{"pattern": "Erika", "replacement": "[NAME]"}]', encoding="utf-8")
        stored = self.pool.add(sample(third_parties=True, text="Hello Erika"), str(rules))
        self.assertEqual(stored["text"], "Hello [NAME]")

    def test_rejects_duplicates_and_unknown_parents(self) -> None:
        self.pool.add(sample())
        with self.assertRaisesRegex(ValueError, "already"):
            self.pool.add(sample(topics=["other"]))
        with self.assertRaisesRegex(ValueError, "parent"):
            self.pool.add(sample(text="x", parent="T_" + "0" * 20))

    def test_revoke_deletes_the_sample_and_all_its_parts(self) -> None:
        post = self.pool.add(sample(unit="full", text="Whole post"))
        part = self.pool.add(sample(unit="body", text="Part", parent=post["id"]))
        self.pool.add(sample(text="Part of part", parent=part["id"]))
        other = self.pool.add(sample(text="Other"))
        self.assertEqual(self.pool.revoke(str(post["id"])), 3)
        self.assertEqual([s["id"] for s in tp.Pool(self.tmp / "pool").samples], [other["id"]])
        with self.assertRaisesRegex(ValueError, "no sample"):
            self.pool.revoke(str(post["id"]))


class Validation(unittest.TestCase):
    def test_accepts_the_plain_sample(self) -> None:
        tp.validate(sample())

    def test_rejects_wrong_values_without_quoting_them(self) -> None:
        for changes in (
            {"unit": "SECRET"}, {"genre": []}, {"genre": "SECRET"}, {"genre": ["SECRET"]}, {"topics": [1]},
            {"register": "SECRET X"}, {"date": "2026-1-1"}, {"date": "SECRET"}, {"date": 5}, {"date": None},
            {"consent": "revoked"}, {"authorship": "SECRET"}, {"third_parties": "no"}, {"text": " "}, {"text": 3},
            {"draft": "SECRET"}, {"authorship": "edited_llm"}, {"authorship": "edited_llm", "draft": "A headline"},
            {"lesson": "SECRET"}, {"lesson": "x", "lesson_status": "SECRET"}, {"parent": "SECRET"}, {"SECRET": 1},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError) as caught:
                tp.validate(sample(**changes))
            self.assertNotIn("SECRET", str(caught.exception))

    def test_schema_and_script_name_the_same_fields_and_values(self) -> None:
        schema = json.loads((ROOT / "schemas" / "text-sample.schema.json").read_text(encoding="utf-8"))
        properties = schema["properties"]
        self.assertEqual(set(schema["required"]), tp.REQUIRED)
        self.assertEqual(set(properties), tp.REQUIRED | tp.OPTIONAL)
        for field, values in (("unit", tp.UNITS), ("authorship", tp.AUTHORSHIP), ("consent", tp.CONSENT),
                              ("lesson_status", tp.LESSON_STATUS)):
            self.assertEqual(set(properties[field]["enum"]), set(values))
        self.assertEqual(schema["$defs"]["tag"]["pattern"], f"^{tp.TAG.pattern.replace('?:', '')}$")
        self.assertEqual(properties["parent"]["pattern"], f"^{tp.SAMPLE_ID.pattern}$")


class Query(PoolCase):
    def texts(self, *args: object, **kwargs: object) -> list[tuple[str, str]]:
        found = self.pool.query(*args, **kwargs)["samples"]  # type: ignore[arg-type]
        return [(s["text"], s["match"]) for s in found]  # type: ignore[index, union-attr]

    def test_corrections_first_then_topic_then_newer(self) -> None:
        self.pool.add(sample(text="approved", authorship="llm_approved", date="2026-09-01"))
        self.pool.add(sample(text="own old", date="2025-01-01"))
        self.pool.add(sample(text="own new", date="2026-05-01"))
        self.pool.add(sample(text="own two topics", date="2024-01-01", topics=["economy", "pension"]))
        self.pool.add(sample(text="corrected", authorship="edited_llm", draft="before", date="2023-01-01"))
        self.assertEqual(
            [text for text, _ in self.texts("headline", "social-post", ("economy", "pension"))],
            ["corrected", "own two topics", "own new", "own old", "approved"],
        )

    def test_fills_up_and_marks_how_far_it_went(self) -> None:
        self.pool.add(sample(text="essay", genre=["essay"], authorship="edited_llm", draft="x"))
        self.pool.add(sample(text="other topic", topics=["health"]))
        self.pool.add(sample(text="fits", genre=["social-post", "essay"]))
        self.pool.add(sample(text="wrong part", unit="body"))
        self.assertEqual(self.texts("headline", "social-post", ("economy",)),
                         [("fits", "exact"), ("other topic", "other topic"), ("essay", "other genre")])
        self.assertIn("1 exact", " ".join(self.pool.query("headline", "social-post", ("economy",))["notes"]))  # type: ignore[arg-type]
        self.assertEqual(len(self.texts("headline", count=2)), 2)

    def test_pending_samples_never_leave_the_pool(self) -> None:
        self.pool.add(sample(consent="pending"))
        self.pool.add(sample(consent="pending", authorship="edited_llm", draft="x", text="y"))
        self.assertEqual(self.texts("headline"), [])
        self.assertEqual(self.pool.export(self.tmp / "out"), {"samples": 0, "pairs": 0, "sample_words": 0})
        self.assertEqual((self.tmp / "out" / "pairs.jsonl").read_text(encoding="utf-8"), "")

    def test_parts_of_a_pending_text_stay_in_the_pool_too(self) -> None:
        post = self.pool.add(sample(unit="full", text="Whole", consent="pending"))
        part = self.pool.add(sample(unit="body", text="Part", parent=post["id"]))
        self.pool.add(sample(text="Part of part", parent=part["id"]))
        self.assertEqual(self.pool.usable(), [])


class Export(PoolCase):
    def test_writes_own_texts_and_pairs_but_no_model_text_as_own(self) -> None:
        post = self.pool.add(sample(unit="full", text="My whole post"))
        self.pool.add(sample(text="My whole", parent=post["id"]))
        self.pool.add(sample(text="Größer", draft="Big", authorship="edited_llm", genre=["mail"]))
        self.pool.add(sample(text="Model text", authorship="llm_approved"))
        out = self.tmp / "out"
        self.assertEqual(self.pool.export(out), {"samples": 1, "pairs": 1, "sample_words": 3})
        self.assertEqual([p.read_text(encoding="utf-8") for p in (out / "samples").iterdir()], ["My whole post\n"])
        self.assertEqual(json.loads((out / "pairs.jsonl").read_text(encoding="utf-8")), {"draft": "Big", "final": "Größer"})
        self.assertEqual(self.pool.export(out, "mail"), {"samples": 0, "pairs": 1, "sample_words": 0})

    def test_export_again_removes_revoked_samples_and_nothing_else(self) -> None:
        stored = self.pool.add(sample())
        out = self.tmp / "out"
        self.pool.export(out)
        (out / "samples" / "T_mine.txt").write_text("not ours", encoding="utf-8")
        self.pool.revoke(str(stored["id"]))
        self.pool.export(out)
        self.assertEqual([p.name for p in (out / "samples").iterdir()], ["T_mine.txt"])


    def test_does_not_touch_a_folder_with_other_files(self) -> None:
        out = self.tmp / "mine"
        out.mkdir()
        (out / "pairs.jsonl").write_text("mine", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not empty"):
            self.pool.export(out)
        self.assertEqual([(p.name, p.read_text(encoding="utf-8")) for p in out.iterdir()], [("pairs.jsonl", "mine")])


class CommandLine(PoolCase):
    def test_round_trip(self) -> None:
        source = self.tmp / "sample.json"
        source.write_text("\ufeff" + json.dumps(sample(text="Schön")), encoding="utf-8")
        code, out, _ = self.run_cli("add", source)
        self.assertEqual(code, 0)
        sample_id = json.loads(out)["id"]
        code, out, _ = self.run_cli("query", "--unit", "headline", "--genre", "social-post", "--topic", "economy")
        self.assertEqual((code, json.loads(out)["samples"][0]["text"]), (0, "Schön"))
        self.assertEqual(self.run_cli("export", self.tmp / "out")[0], 0)
        self.assertEqual(json.loads(self.run_cli("revoke", sample_id)[1])["deleted"], 1)

    def test_errors_do_not_quote_the_sample(self) -> None:
        source = self.tmp / "sample.json"
        for content in ('{"text": "SECRET"', '["SECRET"]', json.dumps(sample(unit="SECRET"))):
            source.write_text(content, encoding="utf-8")
            code, out, err = self.run_cli("add", source)
            self.assertEqual((code, out), (2, ""))
            self.assertNotIn("SECRET", err)
        self.assertEqual(self.run_cli("query", "--unit", "headline", "--k", 0)[0], 2)


if __name__ == "__main__":
    unittest.main()

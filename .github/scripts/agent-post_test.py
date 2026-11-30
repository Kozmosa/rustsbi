#!/usr/bin/env python3
# SPDX-License-Identifier: MulanPSL-2.0
"""Unit tests for the pure parts of agent-post.py.

Run with: python3 .github/scripts/agent-post_test.py
"""

import importlib.util
import json
import os
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load_module(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


post = load_module("agent-post")


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class ChangedLines(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = self.dir.name
        git("init", "-q", cwd=self.root)
        git("config", "user.email", "t@example.com", cwd=self.root)
        git("config", "user.name", "T", cwd=self.root)
        with open(os.path.join(self.root, "a.rs"), "w", encoding="utf-8") as f:
            f.write("one\ntwo\nthree\nfour\nfive\nsix\nseven\n")
        with open(os.path.join(self.root, "gone.rs"), "w", encoding="utf-8") as f:
            f.write("bye\n")
        git("add", ".", cwd=self.root)
        git("commit", "-qm", "base", cwd=self.root)
        self.base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, check=True,
                                   capture_output=True, text=True).stdout.strip()
        with open(os.path.join(self.root, "a.rs"), "w", encoding="utf-8") as f:
            f.write("ONE\ntwo\nthree\nFOUR\nfive\nsix\nseven\n")
        os.remove(os.path.join(self.root, "gone.rs"))
        with open(os.path.join(self.root, "new.rs"), "w", encoding="utf-8") as f:
            f.write("n\n")
        git("add", "-A", cwd=self.root)
        git("commit", "-qm", "head", cwd=self.root)
        self.head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, check=True,
                                   capture_output=True, text=True).stdout.strip()

    def tearDown(self):
        self.dir.cleanup()

    def test_ranges_cover_only_changed_lines_of_added_and_modified_files(self):
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            ranges = post.changed_lines(self.base, self.head)
        finally:
            os.chdir(cwd)
        self.assertEqual(ranges, {"a.rs": [(1, 1), (4, 4)], "new.rs": [(1, 1)]})
        self.assertNotIn("gone.rs", ranges)

    def test_anchor_prefers_the_exact_line_then_the_nearest_changed_one(self):
        ranges = {"a.rs": [(1, 1), (4, 4)], "new.rs": [(1, 1)]}
        self.assertEqual(post.anchor("a.rs", 4, ranges), 4)
        self.assertEqual(post.anchor("a.rs", 6, ranges), 4)
        self.assertEqual(post.anchor("a.rs", 2, ranges), 1)
        self.assertIsNone(post.anchor("b.rs", 9, ranges))
        self.assertIsNone(post.anchor(None, 9, ranges))
        self.assertIsNone(post.anchor("a.rs", "9", ranges))
        self.assertIsNone(post.anchor("a.rs", None, ranges))
        self.assertIsNone(post.anchor("c.rs", 3, {"c.rs": []}), "a deleted-only file has no line to anchor to")

    def test_comments_on_commit_messages_do_not_anchor(self):
        ranges = {"a.rs": [(1, 1)]}
        self.assertIsNone(post.anchor("commit 0123 message", None, ranges))


class ExtractJson(unittest.TestCase):
    def test_accepts_a_bare_object_and_a_fenced_one(self):
        bare = '{"title": "t", "labels": ["C-bug"]}'
        self.assertEqual(post.extract_json(bare), json.loads(bare))
        fenced = "Here it is:\n" + post.FENCE + "json\n" + bare + "\n" + post.FENCE + "\ndone"
        self.assertEqual(post.extract_json(fenced), json.loads(bare))

    def test_strips_html_comments_first(self):
        self.assertEqual(post.extract_json("<!-- x -->{\"a\": 1}"), {"a": 1})

    def test_rejects_missing_or_invalid_json(self):
        with self.assertRaises(SystemExit):
            post.extract_json("no json here")
        with self.assertRaises(SystemExit):
            post.extract_json("{not json}")


class GhCommand(unittest.TestCase):
    def test_method_becomes_a_flag_and_the_body_goes_through_input(self):
        self.assertEqual(post.gh_command(("user",), False), ["gh", "api", "user"])
        self.assertEqual(post.gh_command(("GET", "repos/o/r/issues", "q=1"), False),
                         ["gh", "api", "repos/o/r/issues", "q=1"])
        self.assertEqual(post.gh_command(("POST", "repos/o/r/issues/1/comments"), True),
                         ["gh", "api", "-X", "POST", "--input", "-", "repos/o/r/issues/1/comments"])
        self.assertEqual(post.gh_command(("DELETE", "repos/o/r/pulls/comments/9"), False),
                         ["gh", "api", "-X", "DELETE", "repos/o/r/pulls/comments/9"])


class Report(unittest.TestCase):
    def test_strip_frontmatter_removes_only_the_leading_block(self):
        text = "---\ndate: 2026-11-30\nhead: abc\n---\n\n## Section\n\n---\nrule\n"
        self.assertEqual(post.strip_frontmatter(text), "## Section\n\n---\nrule\n")
        self.assertEqual(post.strip_frontmatter("no frontmatter"), "no frontmatter")

    def test_verdict_is_read_from_the_top_level_and_tolerates_nesting(self):
        flat = {"overall": "failed", "review_allowed": True, "blocking_reason": ""}
        self.assertEqual(post.verdict_of(flat), flat)
        nested = {"verdict": flat}
        self.assertEqual(post.verdict_of(nested), flat)

    def test_head_falls_back_to_the_pull_request_head(self):
        self.assertEqual(post.head_of({"head": "a"}, "b"), "a")
        self.assertEqual(post.head_of({"scope": {"head": "c"}}, "b"), "c")
        self.assertEqual(post.head_of({}, "b"), "b")


class Rendering(unittest.TestCase):
    def test_neutralise_strips_html_comments_and_mentions(self):
        text = "<!-- SUMMARY -->ping @luojia65 and @someone-ok but keep a@b and " + post.BT + "@code" + post.BT
        out = post.neutralise(text)
        self.assertNotIn("<!--", out)
        self.assertIn(post.BT + "@luojia65" + post.BT, out)
        self.assertIn("a@b", out)
        self.assertIn(post.BT + "@code" + post.BT, out)

    def test_inline_comment_carries_grounding_problem_snippet_and_fix(self):
        c = {"file": "library/x.rs", "line": 3, "grounding": "justify-unsafe-use", "rule_gist": "Justify unsafe",
             "severity": "major", "problem": "no SAFETY comment @reviewer", "fix": "Add one.",
             "diff": "+ unsafe { }"}
        out = post.render_inline(c)
        self.assertTrue(out.startswith("**justify-unsafe-use** (major) — *Justify unsafe*"))
        self.assertIn(post.BT + "@reviewer" + post.BT, out)
        self.assertIn(post.FENCE + "rustdiff\n+ unsafe { }\n" + post.FENCE, out)
        self.assertIn("**Fix.** Add one.", out)

    def test_review_body_keeps_the_marker_and_replaces_the_summary(self):
        report = "---\ndate: x\n---\n\n<!-- SUMMARY -->\n\n## Section\n\nMention @someone here. <!-- hidden -->"
        body = post.review_body(report, "SUMMARY TEXT")
        self.assertTrue(body.startswith(post.MARKER + "\n"))
        self.assertNotIn("<!-- SUMMARY -->", body)
        self.assertIn("SUMMARY TEXT\n\n## Section", body)
        self.assertNotIn("<!-- hidden -->", body)
        self.assertIn(post.BT + "@someone" + post.BT, body)
        bare = "## Only a section"
        self.assertTrue(post.review_body(bare, "S").startswith(post.MARKER + "\nS\n\n## Only"))

    def test_summary_text_neutralises_the_pull_request_title(self):
        text = post.summary_text({"title": "Add @luojia65 <!-- x -->", "url": "u"}, {"base": "b", "head": "h"}, [], {}, "m", "combined", 0)
        self.assertIn(post.BT + "@luojia65" + post.BT, text)
        self.assertNotIn("<!--", text)

    def test_counts_and_summary_table(self):
        comments = [{"severity": "critical"}, {"severity": "nit"}, {"severity": "nit"}, {}]
        self.assertEqual(post.counts(comments), {"critical": 1, "major": 0, "minor": 1, "nit": 2})
        pr = {"title": "T", "url": "u"}
        meta = {"base": "b" * 40, "head": "h" * 40}
        checks = {"verdict": {"overall": "passed"}}
        text = post.summary_text(pr, meta, comments, checks, "deepseek/deepseek-chat", "combined", 2)
        self.assertTrue(text.startswith("## Agent review of"))
        self.assertIn("| 1 | 0 | 1 | 2 | 2 |", text)
        self.assertIn("**passed**", text)


if __name__ == "__main__":
    unittest.main()

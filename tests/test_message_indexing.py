"""How much of each message reaches the index.

_single_line defaults to 400 characters, which is the right length for a preview line and the
wrong one for an index. Called without an explicit limit, it silently truncated every message
at 400: on a real corpus that is 41% of messages cut short and only 19% of all transcript text
searchable. A table or a summary a few hundred characters into a reply was simply absent, so
no ranking change could ever surface it.
"""

import json
import os
import tempfile
import unittest

from load_agsearch import load_agsearch


def _write_session(ag, sid, texts):
    d = tempfile.mkdtemp()
    path = os.path.join(d, f"{sid}.jsonl")
    with open(path, "w") as fh:
        for i, t in enumerate(texts):
            fh.write(json.dumps({
                "type": "assistant", "sessionId": sid, "cwd": "/repo",
                "timestamp": f"2026-08-19T00:00:0{i}",
                "message": {"role": "assistant", "content": t},
            }) + "\n")
    return path


class MessageIndexingTests(unittest.TestCase):
    def test_content_past_400_characters_is_indexed(self):
        ag = load_agsearch()
        buried = "x" * 900 + " secrets-scan merges gitleaks and trufflehog"
        _sid, rows = ag.parse_session(_write_session(ag, "sid1", [buried]))
        text = rows[0][7]
        self.assertIn("trufflehog", text, "content past 400 chars must reach the index")
        self.assertGreater(len(text), 400)

    def test_the_cap_is_explicit_and_still_bounded(self):
        ag = load_agsearch()
        self.assertGreaterEqual(ag.MSG_INDEX_CHARS, 4_000)
        huge = "y" * (ag.MSG_INDEX_CHARS + 5_000)
        _sid, rows = ag.parse_session(_write_session(ag, "sid2", [huge]))
        self.assertEqual(len(rows[0][7]), ag.MSG_INDEX_CHARS)

    def test_a_long_message_makes_its_session_findable(self):
        ag = load_agsearch()
        buried = ("routine preamble that says nothing useful. " * 20
                  + " the zizmor job runs alongside semgrep")
        self.assertGreater(buried.index("zizmor"), 400)
        hit = _write_session(ag, "sid_hit", [buried])
        miss = _write_session(ag, "sid_miss", ["completely unrelated notes about billing"])
        lines = []
        for p in (hit, miss):
            _s, rows = ag.parse_session(p)
            lines += [ag.SEP.join(r) for r in rows]
        d = tempfile.mkdtemp()
        ag.SESSIONS_PATH = os.path.join(d, "sessions.tsv")
        ag.INDEX_PATH = os.path.join(d, "index.json")
        ag.build_sessions(lines)
        with open(ag.SESSIONS_PATH) as fh:
            rows = [l.split(ag.SEP) for l in fh.read().splitlines() if l]
        rows = [r for r in rows if len(r) >= ag.SESSION_COLS]
        ranked = ag.rank_sessions(rows, ag.parse_query("zizmor"), usage={}, now=0)
        self.assertEqual([r[2][ag.C_SID] for r in ranked], ["sid_hit"])


class ToolUseIndexingTests(unittest.TestCase):
    def test_identifying_fields_are_extracted_and_file_bodies_are_skipped(self):
        ag = load_agsearch()
        blocks = [
            {"type": "tool_use", "name": "Read", "input": {"file_path": "/repo/src/billing.py"}},
            {"type": "tool_use", "name": "Bash", "input": {"command": "pytest tests/test_billing.py -k refund"}},
            {"type": "tool_use", "name": "Grep", "input": {"pattern": "stripe_webhook_secret"}},
            {"type": "tool_use", "name": "WebSearch", "input": {"query": "sqlite wal mode checkpoint"}},
            {"type": "tool_use", "name": "WebFetch", "input": {"url": "https://docs.example.com/webhooks"}},
            {"type": "tool_use", "name": "Edit", "input": {
                "file_path": "/repo/src/edit_target.py",
                "old_string": "HUGE_UNINDEXED_BODY_OLD",
                "new_string": "HUGE_UNINDEXED_BODY_NEW",
            }},
            # Malformed or non-string inputs must not crash flattening
            {"type": "tool_use", "name": "Weird", "input": None},
            {"type": "tool_use", "name": "Weird2", "input": {"command": 123, "file_path": ""}},
        ]
        flat = ag._flatten_content(blocks)
        for expected in (
            "/repo/src/billing.py",
            "pytest tests/test_billing.py -k refund",
            "stripe_webhook_secret",
            "sqlite wal mode checkpoint",
            "https://docs.example.com/webhooks",
            "/repo/src/edit_target.py",
        ):
            self.assertIn(expected, flat)
        self.assertNotIn("HUGE_UNINDEXED_BODY_OLD", flat)
        self.assertNotIn("HUGE_UNINDEXED_BODY_NEW", flat)

    def test_pure_tool_use_turn_is_labelled_tool_while_mixed_turn_stays_assistant(self):
        ag = load_agsearch()
        path = _write_session(ag, "sid_roles", [
            [{"type": "tool_use", "name": "Read", "input": {"file_path": "/repo/only_tool.py"}}],
            [
                {"type": "text", "text": "Checking the migration script."},
                {"type": "tool_use", "name": "Bash", "input": {"command": "alembic upgrade head"}},
            ],
        ])
        _sid, rows = ag.parse_session(path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][4], "tool")
        self.assertIn("/repo/only_tool.py", rows[0][7])
        self.assertEqual(rows[1][4], "assistant")
        self.assertIn("Checking the migration script.", rows[1][7])
        self.assertIn("alembic upgrade head", rows[1][7])

    def test_session_is_findable_by_tool_use_file_path_and_command(self):
        ag = load_agsearch()
        hit = _write_session(ag, "sid_tool_hit", [
            [{"type": "tool_use", "name": "Read", "input": {"file_path": "/repo/ops/canary_rollout.py"}}],
            [{"type": "tool_use", "name": "Bash", "input": {"command": "kubectl rollout status deploy/web"}}],
        ])
        miss = _write_session(ag, "sid_tool_miss", ["completely unrelated notes about typography"])
        lines = []
        for p in (hit, miss):
            _s, rows = ag.parse_session(p)
            lines += [ag.SEP.join(r) for r in rows]
        d = tempfile.mkdtemp()
        ag.SESSIONS_PATH = os.path.join(d, "sessions.tsv")
        ag.INDEX_PATH = os.path.join(d, "index.json")
        ag.build_sessions(lines)
        with open(ag.SESSIONS_PATH) as fh:
            rows = [l.split(ag.SEP) for l in fh.read().splitlines() if l]
        rows = [r for r in rows if len(r) >= ag.SESSION_COLS]
        by_path = ag.rank_sessions(rows, ag.parse_query("canary_rollout"), usage={}, now=0)
        by_cmd = ag.rank_sessions(rows, ag.parse_query("kubectl rollout"), usage={}, now=0)
        self.assertEqual([r[2][ag.C_SID] for r in by_path], ["sid_tool_hit"])
        self.assertEqual([r[2][ag.C_SID] for r in by_cmd], ["sid_tool_hit"])


if __name__ == "__main__":
    unittest.main()

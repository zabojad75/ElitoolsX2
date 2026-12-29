#!/usr/bin/env python3
"""Stdlib unittest coverage for the model-facing parsing and eval helpers.

No network, live model backend, or private mail database is used.
"""
import io
import json
import os
import sqlite3
import sys
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import eval_decision_npu as evalmod  # noqa: E402
import judge  # noqa: E402
import todos  # noqa: E402


class FakeResponse:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self._data


class TodosTests(unittest.TestCase):
    def test_valid_list_and_empty_list(self):
        self.assertEqual(todos.parse_todos('["pay invoice", "reply to Bob"]'),
                         ["pay invoice", "reply to Bob"])
        self.assertEqual(todos.parse_todos("[]"), [])
        self.assertEqual(todos.parse_todos("<think>maybe</think>\n[]"), [])

    def test_malformed_non_list_non_string_raise(self):
        bad = [
            "",
            "no json here",
            '["unterminated"',
            '{"todos": ["x"]}',
            '["ok", 123]',
            '["ok", ["nested"]]',
            '{"task": "reply"}',
        ]
        for content in bad:
            with self.subTest(content=content):
                with self.assertRaises(todos.TodoParseError):
                    todos.parse_todos(content)

    def test_valid_empty_list_still_saved(self):
        db = sqlite3.connect(":memory:")
        db.execute("""CREATE TABLE classify (
            msg_rowid INTEGER PRIMARY KEY,
            todos TEXT,
            judged_at TEXT)""")
        todos.save_todos(db, 7, [])
        row = db.execute("SELECT todos FROM classify WHERE msg_rowid = 7").fetchone()
        self.assertEqual(row[0], "[]")
        db.close()

    def test_extract_strips_quoted_history_before_chat(self):
        body = ("Please pay the invoice today.\n\n"
                "On Mon, Jan 1, 2026, Bob <bob@example.com> wrote:\n"
                "> Could you send the report? Deadline today.\n> Thanks")
        captured = {}

        def fake_chat(prompt, system, **kwargs):
            captured["prompt"] = prompt
            return "[]"

        with mock.patch.object(todos, "chat", side_effect=fake_chat):
            result = todos.extract_todos("Invoice", body, "alice@example.com")
        self.assertEqual(result, [])
        self.assertIn("Please pay the invoice today.", captured["prompt"])
        self.assertNotIn("Deadline today", captured["prompt"])

    def test_extract_propagates_malformed_output(self):
        with mock.patch.object(todos, "chat", return_value="not json"):
            with self.assertRaises(todos.TodoParseError):
                todos.extract_todos("Invoice", "Please pay", "alice@example.com")


class JudgeTests(unittest.TestCase):
    def _response(self, choices, confidence=0.9):
        return {
            "answers": [
                {"name": "needs_reply", "choice": choices[0],
                 "confidence": confidence},
                {"name": "due", "choice": choices[1], "confidence": 0.8},
                {"name": "urgency", "choice": choices[2], "confidence": 0.7},
            ]
        }

    def test_decide_valid_answer(self):
        out = self._response(("A", "B", "C"), confidence=0.9)
        with mock.patch.object(judge.urllib.request, "urlopen",
                               return_value=FakeResponse(out)):
            verdict, failure = judge._decide("state")
        self.assertIsNone(failure)
        self.assertEqual(verdict, {"needs_reply": 1, "due": "week",
                                   "urgency": "lo", "conf": 0.9})

    def test_decide_invalid_or_missing_choices_unavailable(self):
        cases = [
            (("C", "A", "A"), "bad needs_reply"),
            (("A", "D", "A"), "bad due"),
            (("A", "A", "X"), "bad urgency"),
            (("A", None, "A"), "missing due"),
            (("A", "A", None), "missing urgency"),
        ]
        for choices, label in cases:
            with self.subTest(label=label):
                out = self._response(choices)
                with mock.patch.object(judge.urllib.request, "urlopen",
                                       return_value=FakeResponse(out)):
                    verdict, failure = judge._decide("state")
                self.assertIsNone(verdict)
                self.assertEqual(failure, "unavailable")

    def test_decide_malformed_confidence_is_unavailable_not_raise(self):
        for confidence in ("high", [], True, -0.1, 1.5, "nan", "inf"):
            with self.subTest(confidence=confidence):
                out = self._response(("A", "A", "A"), confidence=confidence)
                with mock.patch.object(judge.urllib.request, "urlopen",
                                       return_value=FakeResponse(out)):
                    verdict, failure = judge._decide("state")
                self.assertIsNone(verdict)
                self.assertEqual(failure, "unavailable")

    def test_decide_missing_confidence_defaults_low(self):
        out = {
            "answers": [
                {"name": "needs_reply", "choice": "B"},
                {"name": "due", "choice": "C"},
                {"name": "urgency", "choice": "B"},
            ]
        }
        with mock.patch.object(judge.urllib.request, "urlopen",
                               return_value=FakeResponse(out)):
            verdict, failure = judge._decide("state")
        self.assertIsNone(failure)
        self.assertEqual(verdict, {"needs_reply": 0, "due": "none",
                                   "urgency": "md", "conf": 0.0})

    def test_gpu_helpers_strict_parsing(self):
        with mock.patch.object(judge, "chat", return_value="A"):
            self.assertIs(judge.judge_needs_reply("s", "b", "f"), True)
        with mock.patch.object(judge, "chat", return_value=" B\n"):
            self.assertIs(judge.judge_needs_reply("s", "b", "f"), False)
        with mock.patch.object(judge, "chat", return_value="c"):
            self.assertEqual(judge.judge_due("s", "b", "f"), "none")
        with mock.patch.object(judge, "chat", return_value="A"):
            self.assertEqual(judge.judge_urgency("s", "b", "f"), "hi")

        malformed = [
            ("judge_needs_reply", ""),
            ("judge_needs_reply", "AB"),
            ("judge_needs_reply", "Apple"),
            ("judge_needs_reply", "A."),
            ("judge_due", "D"),
            ("judge_due", "A today"),
            ("judge_urgency", "1"),
            ("judge_urgency", "unknown"),
        ]
        for fn_name, answer in malformed:
            with self.subTest(fn=fn_name, answer=answer):
                with mock.patch.object(judge, "chat", return_value=answer):
                    with self.assertRaises(judge.JudgeParseError):
                        getattr(judge, fn_name)("s", "b", "f")

    def test_low_confidence_escalates_and_fallback_failure_keeps_npu(self):
        low = {"needs_reply": 1, "due": "today", "urgency": "hi", "conf": 0.2}
        fallback = {"needs_reply": 0, "due": "none", "urgency": "lo", "conf": None}
        with mock.patch.object(judge, "_decide", return_value=(low, None)), \
                mock.patch.object(judge, "_model_loaded", return_value=True), \
                mock.patch.object(judge, "_judge_chat", return_value=fallback):
            verdicts, by = judge.judge_all("s", "b", "f", "")
        self.assertEqual((verdicts, by), (fallback, judge.JUDGE_MODEL))

        with mock.patch.object(judge, "_decide", return_value=(low, None)), \
                mock.patch.object(judge, "_model_loaded", return_value=True), \
                mock.patch.object(judge, "_judge_chat",
                                  side_effect=judge.JudgeParseError("bad")):
            verdicts, by = judge.judge_all("s", "b", "f", "")
        self.assertEqual((verdicts, by), (low, "d1-2b"))

    def test_invalid_decide_falls_back_to_chat(self):
        fallback = {"needs_reply": 1, "due": "week", "urgency": "md", "conf": None}
        with mock.patch.object(judge, "_decide",
                               return_value=(None, "unavailable")), \
                mock.patch.object(judge, "_judge_chat", return_value=fallback):
            verdicts, by = judge.judge_all("s", "b", "f", "")
        self.assertEqual((verdicts, by), (fallback, judge.JUDGE_MODEL))


class EvalHelperTests(unittest.TestCase):
    def test_trim_buckets(self):
        self.assertEqual(evalmod.trim_bucket(800), 800)
        self.assertEqual(evalmod.trim_bucket(1200), 1200)
        self.assertEqual(evalmod.trim_bucket(1800), 1800)
        self.assertEqual(evalmod.trim_bucket(500), 800)
        self.assertEqual(evalmod.trim_bucket(2000), 2400)

    def test_strict_letter_parsing(self):
        self.assertEqual(evalmod.parse_letter("A", "needs_reply"), "A")
        self.assertEqual(evalmod.parse_letter(" b\n", "needs_reply"), "B")
        self.assertEqual(evalmod.parse_letter("c", "due"), "C")
        for qname, answer in [("needs_reply", "C"), ("needs_reply", "APPLE"),
                              ("due", "D"), ("urgency", "A."),
                              ("urgency", None)]:
            with self.subTest(qname=qname, answer=answer):
                with self.assertRaises(ValueError):
                    evalmod.parse_letter(answer, qname)

    def test_evaluate_field_answers_marks_invalid_explicitly(self):
        pred, valid, errors = evalmod.evaluate_field_answers(
            {"needs_reply": "B", "due": "D", "urgency": None})
        self.assertEqual(pred, {"needs_reply": 0, "due": None, "urgency": None})
        self.assertEqual(valid, {"needs_reply": True, "due": False,
                                 "urgency": False})
        self.assertEqual(set(errors), {"due", "urgency"})

    def test_summary_counts_only_valid_fields_and_success_latency(self):
        rows = [
            {
                "stored": {"needs_reply": 1, "due": "today", "urgency": "hi"},
                "pred": {"needs_reply": 1, "due": "today", "urgency": "hi"},
                "valid": {"needs_reply": True, "due": True, "urgency": True},
                "field_latency_s": {"needs_reply": 0.5, "due": 0.5,
                                    "urgency": 0.5},
                "latency_s": 1.5,
            },
            {
                "stored": {"needs_reply": 0, "due": "week", "urgency": "md"},
                "pred": {"needs_reply": 0, "due": "week", "urgency": None},
                "valid": {"needs_reply": True, "due": True, "urgency": False},
                "field_latency_s": {"needs_reply": 0.4, "due": 0.6,
                                    "urgency": None},
                "latency_s": 1.0,
                "errors": {"urgency": "HTTP 500"},
            },
            {
                "stored": {"needs_reply": 0, "due": "none", "urgency": "lo"},
                "pred": {"needs_reply": None, "due": None, "urgency": None},
                "valid": {"needs_reply": False, "due": False, "urgency": False},
                "field_latency_s": {"needs_reply": None, "due": None,
                                    "urgency": None},
                "latency_s": None,
                "errors": {"needs_reply": "HTTP 500", "due": "HTTP 500",
                           "urgency": "HTTP 500"},
            },
        ]
        summary = evalmod.summarize_results(rows)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["valid"],
                         {"needs_reply": 2, "due": 2, "urgency": 1})
        self.assertEqual(summary["agree"],
                         {"needs_reply": 2, "due": 2, "urgency": 1})
        self.assertEqual(summary["failed"],
                         {"needs_reply": 1, "due": 1, "urgency": 2})
        self.assertEqual(summary["all3_valid"], 1)
        self.assertEqual(summary["all3_agree"], 1)
        self.assertEqual(summary["latency_by_field"]["needs_reply"], [0.5, 0.4])
        self.assertEqual(summary["latency_by_field"]["due"], [0.5, 0.6])
        self.assertEqual(summary["latency_by_field"]["urgency"], [0.5])
        self.assertEqual(summary["latency"], [1.5])

    def test_chat_letter_failure_and_malformed_answer_are_invalid(self):
        with mock.patch.object(evalmod, "http_json", return_value=(500, "boom")):
            letter, err = evalmod.chat_letter("base", "m", "state", "due")
        self.assertIsNone(letter)
        self.assertEqual(err, "boom")

        malformed = {"choices": [{"message": {"content": "APPLE"}}]}
        with mock.patch.object(evalmod, "http_json", return_value=(200, malformed)):
            letter, err = evalmod.chat_letter("base", "m", "state", "due")
        self.assertIsNone(letter)
        self.assertIn("parse error", err)

        good = {"choices": [{"message": {"content": " B "}}]}
        with mock.patch.object(evalmod, "http_json", return_value=(200, good)):
            letter, err = evalmod.chat_letter("base", "m", "state", "due")
        self.assertEqual((letter, err), ("B", None))

    def test_eval_input_strips_quotes_and_includes_cc_addressing_note(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY,
                folder TEXT,
                subject TEXT,
                body_text TEXT,
                from_addr TEXT,
                thread_key TEXT,
                received TEXT,
                asks_question INTEGER DEFAULT 0,
                my_role TEXT DEFAULT ''
            );
            CREATE TABLE classify (
                msg_rowid INTEGER PRIMARY KEY,
                needs_reply INTEGER,
                due TEXT,
                urgency TEXT,
                judged_by TEXT
            );
        """)
        body = ("Please pay the invoice today.\n\n"
                "On Mon, Jan 1, 2026, Bob <bob@example.com> wrote:\n"
                "> Deadline today. Please confirm the total amount.")
        db.execute("""INSERT INTO messages
            (id, folder, subject, body_text, from_addr, thread_key, received,
             asks_question, my_role)
            VALUES (1, 'INBOX', 'Invoice', ?, 'bob@example.com', 'invoice',
                    '2026-01-01 10:00:00', 0, 'cc')""", (body,))
        db.execute("""INSERT INTO classify
            (msg_rowid, needs_reply, due, urgency, judged_by)
            VALUES (1, 1, 'today', 'hi', 'tev1-4b')""")
        db.commit()

        rows = evalmod.sample_messages(db, 10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["my_role"], "cc")
        state = evalmod.build_state(rows[0], db=db)
        self.assertIn("Please pay the invoice today.", state)
        self.assertNotIn("Deadline today", state)
        self.assertIn("Addressing: you are only in the Cc list", state)
        db.close()

    def test_compose_state_stays_bounded(self):
        msg = {"from_addr": "a@b", "subject": "S", "my_role": "",
               "body_text": "start " + ("x" * 2000)}
        state = evalmod.compose_state(msg, "no_reply", None, budget=300)
        self.assertIn("start", state)
        self.assertLess(len(state), 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)

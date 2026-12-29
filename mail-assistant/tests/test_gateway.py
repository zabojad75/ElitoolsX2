#!/usr/bin/env python3
"""Focused offline tests for gateway.py (no real sockets or model backends)."""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import gateway  # noqa: E402


class _Connection:
    def settimeout(self, timeout):
        pass


class _FakeClient:
    """Stand-in for Handler used by Handler._forward tests."""

    def __init__(self):
        self.wfile = io.BytesIO()
        self.status = None
        self.headers = []
        self.connection = _Connection()

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.headers.append((key, value))

    def end_headers(self):
        pass


class _FakeResp:
    def __init__(self, data, content_type):
        self._data = data
        self._pos = 0
        self.status = 200
        self.headers = {"Content-Type": content_type}

    def read(self, n=-1):
        if self._pos >= len(self._data):
            return b""
        if n is None or n < 0:
            end = len(self._data)
        else:
            end = min(len(self._data), self._pos + n)
        chunk = self._data[self._pos:end]
        self._pos = end
        return chunk

    def close(self):
        pass


class _NoReadFile:
    def read(self, *args, **kwargs):
        raise AssertionError("oversized body must be rejected before reading")


class GatewayTests(unittest.TestCase):
    def _forward(self, data, content_type, sanitize):
        client = _FakeClient()
        resp = _FakeResp(data, content_type)
        ended = []
        with mock.patch.object(gateway.urllib.request, "urlopen",
                               return_value=resp), \
                mock.patch.object(gateway, "_job_end",
                                  side_effect=lambda *a, **kw: ended.append(a)):
            meta = gateway.Handler._forward(
                client, 1, 8081, b"{}", sanitize=sanitize)
        return client, ended, meta

    def test_sse_done_emitted_after_no_answer_note(self):
        event = {"choices": [{"delta": {
            "content": "<|channel>thought<channel|>"}}]}
        stream = (b"data: " + json.dumps(event).encode() +
                  b"\n\ndata: [DONE]\n\n")
        client, ended, _ = self._forward(
            stream, "text/event-stream", sanitize=True)
        out = client.wfile.getvalue().decode()
        data_lines = [line for line in out.splitlines()
                      if line.startswith("data:")]
        self.assertEqual(data_lines[-1], "data: [DONE]")
        payloads = [json.loads(line[5:]) for line in data_lines[:-1]]
        note_idx = next(
            i for i, payload in enumerate(payloads)
            if payload["choices"][0]["delta"].get("content")
            == gateway.NO_ANSWER)
        self.assertLess(note_idx, len(data_lines) - 1)
        self.assertEqual(ended[-1][1], "done")

    def test_sse_done_emitted_after_filter_tail(self):
        event = {"choices": [{"delta": {"content": "<|chann"}}]}
        stream = (b"data: " + json.dumps(event).encode() +
                  b"\n\ndata: [DONE]\n\n")
        client, ended, _ = self._forward(
            stream, "text/event-stream", sanitize=True)
        out = client.wfile.getvalue().decode()
        data_lines = [line for line in out.splitlines()
                      if line.startswith("data:")]
        self.assertEqual(data_lines[-1], "data: [DONE]")
        payloads = [json.loads(line[5:]) for line in data_lines[:-1]]
        self.assertEqual(payloads[-1]["choices"][0]["delta"]["content"],
                         "<|chann")
        self.assertEqual(ended[-1][1], "done")

    def test_sanitized_nonstreaming_keeps_complete_large_json(self):
        answer = "A" * (4 * 1024 * 1024 + 512)
        raw_obj = {"choices": [{"message": {
            "content": "<|channel>thought<channel|>" + answer}}]}
        raw = json.dumps(raw_obj).encode()
        self.assertGreater(len(raw), 4 * 1024 * 1024)
        client, ended, _ = self._forward(
            raw, "application/json", sanitize=True)
        out = json.loads(client.wfile.getvalue().decode())
        self.assertEqual(out["choices"][0]["message"]["content"], answer)
        self.assertEqual(ended[-1][1], "done")

    def test_append_tail_keeps_last_bytes(self):
        buf = bytearray()
        for chunk in (b"ab", b"cde", b"fg"):
            gateway._append_tail(buf, chunk, limit=5)
        self.assertEqual(bytes(buf), b"cdefg")
        self.assertEqual(gateway.RESPONSE_TAIL_BYTES, 4 * 1024 * 1024)

    def test_trim_jobs_keeps_active_and_newest_finished_in_order(self):
        jobs = []
        for i in range(1, 8):
            status = "running" if i in (2, 6) else "done"
            jobs.append({"id": i, "status": status})
        kept = gateway._trim_jobs(jobs, keep=3)
        self.assertEqual([j["id"] for j in kept], [2, 6, 7])

        only_active = gateway._trim_jobs(jobs, keep=2)
        self.assertEqual([j["id"] for j in only_active], [2, 6])
        self.assertEqual(len(jobs), 7)

    def test_job_add_does_not_evict_active_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            jobs_path = tmp_path / "jobs.json"
            old_jobs_path = gateway.JOBS_PATH
            old_archive = gateway.JOBS_ARCHIVE
            try:
                gateway.JOBS_PATH = jobs_path
                gateway.JOBS_ARCHIVE = tmp_path
                seeded = {
                    "next": 122,
                    "jobs": [{"id": 1, "status": "running"}] + [
                        {"id": i, "status": "done"} for i in range(2, 122)
                    ],
                }
                jobs_path.write_text(json.dumps(seeded))
                jid = gateway._job_add("m", "GPU", "finished job", status="done")
            finally:
                gateway.JOBS_PATH = old_jobs_path
                gateway.JOBS_ARCHIVE = old_archive
            self.assertEqual(jid, 122)
            saved = json.loads(jobs_path.read_text())
            self.assertEqual(len(saved["jobs"]), gateway.JOBS_KEEP)
            ids = [j["id"] for j in saved["jobs"]]
            self.assertEqual(ids[0], 1)
            self.assertEqual(ids[-1], 122)
            self.assertEqual(ids, sorted(ids))
            self.assertIn("running", {j["status"] for j in saved["jobs"]})
            self.assertTrue(list(tmp_path.glob("jobs-*.jsonl")))

    def test_gateway_host_configuration(self):
        self.assertEqual(gateway._gateway_host({}), "127.0.0.1")
        self.assertEqual(gateway._gateway_host({"GATEWAY_HOST": ""}),
                         "127.0.0.1")
        self.assertEqual(
            gateway._gateway_host({"GATEWAY_HOST": " 0.0.0.0 "}),
            "0.0.0.0")

    def _body_handler(self, headers, body):
        handler = object.__new__(gateway.Handler)
        handler.headers = headers
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        handler.statuses = []
        handler.sent_headers = []
        handler.close_connection = False
        handler.send_response = lambda code: handler.statuses.append(code)
        handler.send_header = (
            lambda key, value: handler.sent_headers.append((key, value)))
        handler.end_headers = lambda: None
        return handler

    def test_body_limit_helper_and_reading(self):
        self.assertEqual(
            gateway._check_body_limit(gateway.MAX_BODY_BYTES),
            gateway.MAX_BODY_BYTES)
        with self.assertRaises(gateway._BodyTooLarge):
            gateway._check_body_limit(gateway.MAX_BODY_BYTES + 1)

        handler = self._body_handler(
            {"Content-Length": "2"}, b"{}")
        self.assertEqual(gateway.Handler._read_body(handler), b"{}")

        handler = self._body_handler(
            {"Transfer-Encoding": "chunked"},
            b"5\r\nhello\r\n0\r\n\r\n")
        self.assertEqual(gateway.Handler._read_body(handler), b"hello")

        handler = self._body_handler(
            {"Content-Length": str(gateway.MAX_BODY_BYTES + 1)}, b"")
        handler.rfile = _NoReadFile()
        with self.assertRaises(gateway._BodyTooLarge):
            gateway.Handler._read_body(handler)

        with mock.patch.object(gateway, "MAX_BODY_BYTES", 8):
            handler = self._body_handler(
                {"Transfer-Encoding": "chunked"},
                b"5\r\nhello\r\n4\r\nabcd\r\n0\r\n\r\n")
            with self.assertRaises(gateway._BodyTooLarge):
                gateway.Handler._read_body(handler)

    def test_http_413_for_oversized_ordinary_and_chunked(self):
        handler = self._body_handler(
            {"Content-Length": str(gateway.MAX_BODY_BYTES + 1)}, b"")
        handler.path = "/v1/chat/completions"
        handler.rfile = _NoReadFile()
        handler.do_POST()
        self.assertEqual(handler.statuses, [413])
        self.assertTrue(handler.close_connection)
        payload = json.loads(handler.wfile.getvalue())
        self.assertEqual(payload["error"]["code"], 413)

        with mock.patch.object(gateway, "MAX_BODY_BYTES", 4):
            handler = self._body_handler(
                {"Transfer-Encoding": "chunked"},
                b"5\r\nhello\r\n0\r\n\r\n")
            handler.path = "/v1/chat/completions"
            handler.do_POST()
        self.assertEqual(handler.statuses, [413])
        payload = json.loads(handler.wfile.getvalue())
        self.assertEqual(payload["error"]["code"], 413)


if __name__ == "__main__":
    unittest.main()

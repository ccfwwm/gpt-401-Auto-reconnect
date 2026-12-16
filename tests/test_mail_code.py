"""邮箱取码链接客户端：解析候选码、基线排除与轮询。"""

from __future__ import annotations

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.mail_code import UrlMailClient, extract_verification_codes

SECRET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


class ExtractCodesTests(unittest.TestCase):
    def test_priority_json_key(self):
        payload = {"timestamp": "2026-12-16 12:34:56", "data": {"code": "654321"}}
        self.assertEqual(extract_verification_codes(payload)[0], "654321")

    def test_plain_text_and_json_string(self):
        self.assertEqual(extract_verification_codes('{"otp":"112233"}'), ["112233"])
        self.assertIn("445566", extract_verification_codes("您的验证码是 445566，5 分钟内有效"))

    def test_ignores_longer_digit_runs(self):
        self.assertEqual(extract_verification_codes("order 1234567 code 778899"), ["778899"])

    def test_collects_multiple_candidates(self):
        codes = extract_verification_codes({"items": [{"text": "旧码 111111"}, {"text": "新码 222222"}]})
        self.assertEqual(codes, ["111111", "222222"])


class _MailState:
    def __init__(self):
        self.response = {"code": "111111"}
        self.requests = 0


class MailServerTests(unittest.TestCase):
    def setUp(self):
        state = _MailState()
        self.state = state

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                state.requests += 1
                body = json.dumps(state.response).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/getcode?id=a@b.com"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_waits_for_new_code_after_baseline(self):
        client = UrlMailClient(self.url, poll_interval=0.05, timeout=5)
        baseline = client.snapshot_openai_message_ids("a@b.com")
        self.assertEqual(baseline, {"code:111111"})

        def switch():
            time.sleep(0.12)
            self.state.response = {"data": "222222"}

        threading.Thread(target=switch, daemon=True).start()
        code = client.wait_for_new_verification_code(
            "a@b.com",
            timeout=3,
            exclude_message_ids=baseline,
        )
        self.assertEqual(code, "222222")

    def test_excludes_rejected_codes_and_times_out(self):
        client = UrlMailClient(self.url, poll_interval=0.05, timeout=5)
        code = client.wait_for_new_verification_code(
            "a@b.com",
            timeout=0.15,
            exclude_codes={"111111"},
        )
        self.assertEqual(code, "")

    def test_fallback_returns_latest(self):
        client = UrlMailClient(self.url, poll_interval=0.05, timeout=5)
        self.assertEqual(client.get_latest_verification_code_fallback("a@b.com"), "111111")

    def test_business_error_is_recorded(self):
        self.state.response = {
            "code": "invalid_access",
            "message": "邮箱不存在或已撤销",
            "retryable": False,
            "success": False,
        }
        client = UrlMailClient(self.url, poll_interval=0.05, timeout=5)
        self.assertEqual(client.fetch_codes(), [])
        self.assertIn("邮箱不存在或已撤销", client.last_error)
        self.assertEqual(
            client.wait_for_new_verification_code("a@b.com", timeout=0.12),
            "",
        )
        self.assertIn("邮箱不存在或已撤销", client.last_error)


if __name__ == "__main__":
    unittest.main()

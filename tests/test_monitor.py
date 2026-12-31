import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

import main


def reply(data=None, status=200, content=b""):
    return Mock(status_code=status, json=Mock(return_value=data), content=content)


def row(receipt="20261225000001"):
    return {"rcept_no": receipt, "corp_name": "테스트기업",
            "report_nm": "공시", "flr_nm": "제출인", "rcept_dt": "20261225"}


class DartRequests(unittest.TestCase):
    @patch("main.time.sleep")
    @patch("main.requests.get")
    def test_connect_timeout_recovers(self, get, sleep):
        get.side_effect = [requests.ConnectTimeout("private-key"), reply({"status": "000", "list": [row()]})]
        self.assertEqual(len(main.get_recent_filings("12345678")), 1)
        self.assertEqual(get.call_count, 2)
        self.assertEqual([call.kwargs["timeout"] for call in get.call_args_list], [(8, 25), (15, 25)])
        self.assertEqual(sleep.call_count, 1)

    @patch("main.time.sleep")
    @patch("main.requests.get", side_effect=requests.ConnectTimeout("secret URL"))
    def test_retries_exhaust_and_error_is_safe(self, get, sleep):
        with self.assertRaisesRegex(main.MonitorError, "CONNECT_TIMEOUT.*3/3") as err:
            main.get_recent_filings("12345678")
        self.assertNotIn("secret URL", str(err.exception))
        self.assertEqual(get.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual([call.kwargs["timeout"] for call in get.call_args_list], [(8, 25), (15, 25), (25, 25)])

    @patch("main.requests.get")
    def test_013_is_only_normal_empty_status(self, get):
        get.return_value = reply({"status": "013"})
        self.assertTrue(main.get_recent_filings("123").empty)

    @patch("main.requests.get")
    def test_auth_and_quota_errors_not_silenced_or_retried(self, get):
        for status in ("010", "011", "012", "020", "901"):
            get.reset_mock()
            get.return_value = reply({"status": status})
            with self.assertRaisesRegex(main.MonitorError, f"DART_{status}") as exc:
                main.get_recent_filings("123")
            self.assertTrue(exc.exception.global_failure)
            self.assertEqual(get.call_count, 1)

    @patch("main.time.sleep")
    @patch("main.requests.get")
    def test_maintenance_and_http_503_retry(self, get, sleep):
        get.side_effect = [reply({}, 503), reply({"status": "800"}), reply({"status": "013"})]
        self.assertTrue(main.get_recent_filings("123").empty)
        self.assertEqual(get.call_count, 3)

    @patch("main.requests.get")
    def test_paginated_list_sorted_and_deduplicated(self, get):
        get.side_effect = [reply({"status": "000", "total_page": 2, "list": [row("20261225000002")]}),
                           reply({"status": "000", "total_page": 2, "list": [row(), row("20261225000002")]})]
        self.assertEqual(list(main.get_recent_filings("123")["rcept_no"]), ["20261225000001", "20261225000002"])
        self.assertEqual(get.call_args.kwargs["params"]["page_no"], 2)

    @patch("main.time.sleep")
    @patch("main.requests.get")
    def test_invalid_json_not_empty(self, get, sleep):
        get.return_value = Mock(status_code=200, json=Mock(side_effect=ValueError("bad data")))
        with self.assertRaisesRegex(main.MonitorError, "INVALID_JSON"):
            main.get_recent_filings("123")

    @patch("main.requests.get")
    def test_document_014_fallback_reveals_both_causes(self, get):
        get.side_effect = [reply(content=b"<result><status>014</status></result>"),
                           Mock(status_code=200, text="no viewer")]
        with self.assertRaisesRegex(main.MonitorError, "DART_014.*HTML_VIEWER_NOT_FOUND"):
            main.fetch_and_extract_dart_content("secret", "20261225000001")

    @patch("main.requests.get")
    def test_document_xml_success(self, get):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("test.xml", "<doc>Test document content</doc>")
        get.return_value = reply(content=buffer.getvalue())
        self.assertIn("Test document content", main.fetch_and_extract_dart_content("secret", "20261225000001"))


class Telegram(unittest.TestCase):
    @patch("main.time.sleep")
    @patch("main.requests.post")
    def test_connection_establishment_failures_recover(self, post, sleep):
        connection_error = requests.ConnectionError(MaxRetryError(
            None, "/private bot URL", NewConnectionError(None, "Network is unreachable")
        ))
        post.side_effect = [connection_error, requests.ConnectTimeout(), reply({"ok": True})]

        main.send_telegram("hello")

        self.assertEqual(post.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    @patch("main.time.sleep")
    @patch("main.requests.post", side_effect=requests.ConnectTimeout("private bot URL"))
    def test_connection_retries_stop_and_hide_url(self, post, sleep):
        with self.assertRaisesRegex(main.MonitorError, "CONNECT_TIMEOUT.*3/3") as error:
            main.send_telegram("hello")
        self.assertNotIn("private bot URL", str(error.exception))
        self.assertEqual(post.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    @patch("main.requests.post")
    def test_verified_delivery_and_markdown_fallback(self, post):
        post.side_effect = [reply({"ok": False, "error_code": 400, "description": "can't parse entities"}, 400),
                            reply({"ok": True})]
        main.send_telegram("hello")
        self.assertEqual(post.call_count, 2)
        self.assertNotIn("parse_mode", post.call_args.kwargs["data"])

    @patch("main.requests.post")
    def test_telegram_rejection_is_not_success(self, post):
        post.return_value = reply({"ok": False, "error_code": 403, "description": "bot blocked"}, 403)
        with self.assertRaisesRegex(main.MonitorError, "Telegram 전송.*HTTP_403"):
            main.send_telegram("hello")

    @patch("main.requests.post")
    def test_ambiguous_delivery_no_immediate_duplicate(self, post):
        for error, code in (
            (requests.ReadTimeout("private bot URL"), "READ_TIMEOUT"),
            (requests.ConnectionError(ProtocolError("Connection aborted")), "CONNECTION_ERROR"),
        ):
            with self.subTest(code=code):
                post.reset_mock()
                post.side_effect = error
                with self.assertRaisesRegex(main.MonitorError, code):
                    main.send_telegram("hello")
                post.assert_called_once()


class MonitorState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.state = base / "latest_filings.json"
        self.companies = base / "companies.txt"
        self.companies.write_text("테스트기업\n다른기업\n", encoding="utf-8")
        corp = base / "corp.xml"
        corp.write_text("<result/>")
        self.state.write_text("{}", encoding="utf-8")
        self.enterContext(patch.multiple(main, STATE_FILE=str(self.state), COMPANIES_FILE=str(self.companies),
                                         CORP_CODE_FILE=str(corp), EXCLUDED_REPORT_PATTERNS_FILE=str(base / "patterns")))
        self.enterContext(patch.dict(os.environ, {key:"test-secret" for key in
            ("DART_API_KEY", "OPENROUTER_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")}))
        self.enterContext(patch("main.get_corp_code_from_file", side_effect=["123", "456"]))
        self.fetch = self.enterContext(patch("main.get_recent_filings"))
        self.analyze = self.enterContext(patch("main.analyze_content", return_value="analysis"))
        self.send = self.enterContext(patch("main.send_telegram"))

    @patch("main.time.sleep")
    def test_company_lookup_failure_does_not_stop_next(self, sleep):
        failure = main.MonitorError("DART 공시 목록", "CONNECT_TIMEOUT", "timeout")
        self.fetch.side_effect = [failure, failure, pd.DataFrame([row()])]
        self.assertEqual(main.main(), 1)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), {"다른기업": "20261225000001"})
        sleep.assert_called_once_with(main.DART_RECOVERY_DELAY)

    @patch("main.time.sleep")
    def test_list_recovers_after_cooldown_and_checks_all_companies(self, sleep):
        self.fetch.side_effect = [main.MonitorError("DART 공시 목록", "CONNECT_TIMEOUT", "timeout"),
                                  pd.DataFrame([row()]), pd.DataFrame([row("20261225000002")])]
        self.assertEqual(main.main(), 0)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")),
                         {"테스트기업": "20261225000001", "다른기업": "20261225000002"})
        sleep.assert_called_once_with(main.DART_RECOVERY_DELAY)
        self.assertEqual(self.send.call_count, 2)

    @patch("main.time.sleep")
    def test_persistent_dart_outage_never_advances_cursor_or_repeats_cooldown(self, sleep):
        self.state.write_text(json.dumps({"테스트기업": "20261225000001"}), encoding="utf-8")
        self.fetch.side_effect = main.MonitorError("DART 공시 목록", "CONNECT_TIMEOUT", "timeout")
        self.assertEqual(main.main(), 1)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), {"테스트기업": "20261225000001"})
        self.assertEqual(self.fetch.call_count, 3)
        sleep.assert_called_once_with(main.DART_RECOVERY_DELAY)
        self.send.assert_not_called()

    @patch("main.time.sleep")
    def test_http_rate_limit_never_triggers_cooldown(self, sleep):
        self.fetch.side_effect = main.MonitorError("DART 공시 목록", "HTTP_429", "rate limit",
                                                  retryable=True, global_failure=True)
        self.assertEqual(main.main(), 1)
        self.fetch.assert_called_once()
        sleep.assert_not_called()
        self.send.assert_not_called()

    def test_transmission_failure_keeps_cursor_and_next_company_runs(self):
        self.fetch.side_effect = [pd.DataFrame([row(), row("20261225000002")]), pd.DataFrame([row()])]
        self.send.side_effect = [main.MonitorError("Telegram 전송", "HTTP_403", "blocked"), None]
        self.assertEqual(main.main(), 1)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), {"다른기업": "20261225000001"})
        self.assertEqual(self.analyze.call_count, 2)

    def test_ai_failure_raw_notification_and_nonzero_exit(self):
        self.fetch.side_effect = [pd.DataFrame([row()]), pd.DataFrame()]
        self.analyze.side_effect = main.MonitorError("OpenRouter AI 분석", "HTTP_402", "credits")
        self.assertEqual(main.main(), 1)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), {"테스트기업": "20261225000001"})
        self.assertIn("AI 분석 미완료", self.send.call_args.args[0])

    def test_global_auth_error_stops_unnecessary_requests(self):
        self.fetch.side_effect = main.MonitorError("DART 공시 목록", "DART_010", "key", global_failure=True)
        self.assertEqual(main.main(), 1)
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), {})


if __name__ == "__main__":
    unittest.main()

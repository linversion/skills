import datetime as dt
import gzip
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location("health_test_" + name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


monitor = load_script("monitor")
manage = load_script("manage")


class FeedHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(dict(self.headers))
        response = self.server.responses.pop(0)
        status = response.get("status", 200)
        body = response.get("body", json.dumps(response.get("payload", {"events": []})).encode())
        if response.get("gzip"):
            body = gzip.compress(body)
        self.send_response(status)
        if response.get("gzip"):
            self.send_header("Content-Encoding", "gzip")
        for name, value in response.get("headers", {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body) if status != 304 else 0))
        self.end_headers()
        if status != 304:
            self.wfile.write(body)

    def log_message(self, _format, *_args):
        return


class HealthAndQueueTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FeedHandler)
        self.server.responses = []
        self.server.requests = []
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.01), daemon=True)
        self.thread.start()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.directory = Path(self.temporary.name)
        self.state_path = self.directory / "state.json"
        self.config_path = self.directory / "config.json"
        self.config = {
            "url": "http://127.0.0.1:{}/feed".format(self.server.server_port),
            "user_agent": "health-test/1.0",
            "language": "zh",
            "notifications": {"macos": True},
            "webhooks": {},
        }
        self.write_config()
        self.write_state({"initialized": True, "last_checked_at": "2026-01-01T00:00:00+00:00", "events": {}})
        self.calls = []
        self.failed_channels = set()

        def dispatch(_config, title, local, _webhook, **options):
            channel = options["channels"][0]
            self.calls.append((channel, title, local))
            return [channel] if channel in self.failed_channels else []

        self.patcher = patch.object(monitor, "notify", side_effect=dispatch)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def write_config(self):
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")

    def write_state(self, state):
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    @staticmethod
    def event():
        return {"id": "event-1", "title": "新的重置", "status": "announced", "posts": []}

    def test_http_406_alert_is_deduplicated_and_recovery_is_reported(self):
        self.server.responses = [{"status": 406}, {"status": 406}, {"payload": {"events": []}}]
        self.assertEqual(monitor.run_check(self.config_path), 1)
        first_state = self.state()
        self.assertEqual(first_state["health"]["consecutive_failures"], 1)
        self.assertEqual(first_state["health"]["last_error"]["http_status"], 406)
        self.assertIn("HTTP 406", self.calls[0][2])
        self.assertEqual(monitor.run_check(self.config_path), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(monitor.run_check(self.config_path), 0)
        self.assertEqual([call[1] for call in self.calls], ["监控异常", "监控已恢复"])
        recovered = self.state()
        self.assertEqual(recovered["health"]["consecutive_failures"], 0)
        self.assertEqual(recovered["health"]["last_error"]["http_status"], 406)
        self.assertEqual(recovered["pending_notifications"], [])

    def test_network_errors_alert_after_two_attempts_and_304_is_recovery(self):
        state = self.state()
        state.update({"etag": '"known"', "etag_url": self.config["url"]})
        self.write_state(state)
        with patch.object(monitor, "fetch_feed", side_effect=[
            urllib.error.URLError("offline"), urllib.error.URLError("offline"), (None, '"known"')
        ]):
            self.assertEqual(monitor.run_check(self.config_path), 1)
            self.assertEqual(self.calls, [])
            self.assertEqual(monitor.run_check(self.config_path), 1)
            self.assertEqual(self.calls[0][1], "监控异常")
            self.assertEqual(monitor.run_check(self.config_path), 0)
        self.assertEqual(self.calls[-1][1], "监控已恢复")
        self.assertEqual(self.state()["health"]["consecutive_failures"], 0)

    def test_server_errors_alert_only_after_the_second_failed_request(self):
        self.server.responses = [{"status": 500}, {"status": 503}]
        self.assertEqual(monitor.run_check(self.config_path), 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(monitor.run_check(self.config_path), 1)
        self.assertEqual(self.calls[0][1], "监控异常")
        self.assertIn("HTTP 503", self.calls[0][2])

    def test_rate_limit_wait_does_not_poll_or_count_a_new_failure(self):
        self.server.responses = [{"status": 429, "headers": {"Retry-After": "14400"}}]
        self.assertEqual(monitor.run_check(self.config_path), 1)
        self.assertEqual(self.calls, [])
        state = self.state()
        state["health"]["incident"]["started_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=4)).isoformat()
        self.write_state(state)
        self.assertEqual(monitor.run_check(self.config_path), 0)
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.state()["health"]["consecutive_failures"], 1)
        self.assertIn("HTTP 429", self.calls[0][2])

    def test_gzip_etag_and_per_channel_retry_on_304(self):
        self.config["webhooks"]["feishu"] = "https://example.invalid/secret"
        self.write_config()
        self.failed_channels.add("feishu")
        self.server.responses = [
            {"gzip": True, "headers": {"ETag": '"tag-1"'}, "payload": {"events": [self.event()]}},
            {"status": 304, "headers": {"ETag": '"tag-1"'}},
        ]
        self.assertEqual(monitor.run_check(self.config_path), 2)
        pending = self.state()
        self.assertIn("event-1", pending["events"])
        self.assertEqual(pending["pending_notifications"][0]["pending_channels"], ["feishu"])
        self.assertEqual(pending["health"]["last_delivery"]["macos"]["status"], "submitted")
        self.failed_channels.clear()
        self.assertEqual(monitor.run_check(self.config_path), 0)
        self.assertEqual([call[0] for call in self.calls], ["macos", "feishu", "feishu"])
        self.assertEqual(self.state()["pending_notifications"], [])
        self.assertEqual(self.server.requests[1]["If-None-Match"], '"tag-1"')
        self.assertEqual(self.server.requests[0]["Accept-Encoding"], "gzip")

    def test_skip_retries_queue_without_claiming_an_api_success(self):
        self.config["url"] = "https://aihot.news/api/v1/codex-resets/recent"
        self.write_config()
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self.write_state({
            "initialized": True, "events": {}, "last_checked_at": now,
            "etag_url": self.config["url"], "etag": '"tag"',
            "health": {"consecutive_failures": 1, "last_attempt_at": "old"},
            "pending_notifications": [{
                "id": "pending", "kind": "event", "title": "event", "local_body": "body",
                "webhook_body": "body", "pending_channels": ["macos"],
            }],
        })
        with patch.object(monitor, "fetch_feed") as fetch:
            self.assertEqual(monitor.run_check(self.config_path), 0)
        fetch.assert_not_called()
        self.assertEqual(self.state()["health"]["consecutive_failures"], 1)
        self.assertEqual(self.state()["health"]["last_attempt_at"], "old")
        self.assertEqual(self.state()["pending_notifications"], [])

    def test_recent_poll_respects_a_history_request_without_advancing_recent_state(self):
        self.config["url"] = "https://aihot.news/api/v1/codex-resets/recent"
        self.write_config()
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        self.write_state({
            "initialized": True, "events": {}, "last_checked_at": "2026-01-01T00:00:00+00:00",
            "last_history_attempt_at": now, "etag_url": self.config["url"], "etag": '"recent-tag"',
        })
        with patch.object(monitor, "fetch_feed") as fetch:
            self.assertEqual(monitor.run_check(self.config_path), 0)
        fetch.assert_not_called()
        self.assertEqual(self.state()["last_checked_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(self.state()["etag"], '"recent-tag"')

    def test_failed_aihot_request_still_observes_the_minimum_interval(self):
        self.config["url"] = "https://aihot.news/api/v1/codex-resets/recent"
        self.write_config()
        self.write_state({"initialized": False, "events": {}})

        def fail_request(*_args, **_kwargs):
            raise urllib.error.HTTPError(self.config["url"], 406, "fixture", None, None)

        with patch.object(monitor, "fetch_feed", side_effect=fail_request) as fetch:
            self.assertEqual(monitor.run_check(self.config_path), 1)
            self.assertEqual(monitor.run_check(self.config_path), 0)
            self.assertEqual(fetch.call_count, 1)
            state = self.state()
            self.assertEqual(state["health"]["consecutive_failures"], 1)
            self.assertEqual(state["last_attempt_url"], self.config["url"])
            state["health"]["last_attempt_at"] = (
                dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=601)
            ).isoformat()
            state["last_aihot_attempt_at"] = state["health"]["last_attempt_at"]
            self.write_state(state)
            self.assertEqual(monitor.run_check(self.config_path), 1)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(self.state()["health"]["consecutive_failures"], 2)

    def test_retired_aihot_endpoint_reports_migration_without_network_request(self):
        self.config["url"] = "https://aihot.news/api/public/codex-resets"
        self.write_config()
        original = {"event-1": {"status": "confirmed"}}
        self.write_state({"initialized": True, "events": original,
                          "etag_url": self.config["url"], "etag": '"old"'})
        with patch.object(monitor.urllib.request, "urlopen") as request:
            self.assertEqual(monitor.run_check(self.config_path), 1)
        request.assert_not_called()
        state = self.state()
        self.assertEqual(state["events"], original)
        self.assertEqual(state["health"]["last_error"]["kind"], "retired_api")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("manage.py install", self.calls[0][2])

    def test_switching_aihot_urls_still_respects_request_interval_and_etag_scope(self):
        self.config["url"] = "https://aihot.news/api/v1/codex-resets"
        self.write_config()
        self.write_state({"initialized": True, "events": {}})
        with patch.object(monitor, "fetch_feed", side_effect=[
            ({"events": []}, '"full"'), ({"events": []}, '"recent"')
        ]) as fetch:
            self.assertEqual(monitor.run_check(self.config_path), 0)
            self.config["url"] = "https://aihot.news/api/v1/codex-resets/recent"
            self.write_config()
            self.assertEqual(monitor.run_check(self.config_path), 0)
            self.assertEqual(fetch.call_count, 1)
            state = self.state()
            past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=601)).isoformat()
            state["last_checked_at"] = past
            state["health"]["last_attempt_at"] = past
            state["last_aihot_attempt_at"] = past
            self.write_state(state)
            self.assertEqual(monitor.run_check(self.config_path), 0)
            self.assertEqual(fetch.call_count, 2)
            self.assertIsNone(fetch.call_args_list[1].args[1])

    def test_custom_url_does_not_erase_recent_aihot_request_limit(self):
        official = "https://aihot.news/api/v1/codex-resets/recent"
        custom = "https://example.invalid/feed"
        self.config["url"] = official
        self.write_config()
        self.write_state({"initialized": True, "events": {}})
        failure = urllib.error.HTTPError(official, 406, "fixture", None, None)
        with patch.object(monitor, "fetch_feed", side_effect=[failure, ({"events": []}, '"custom"')]) as fetch:
            self.assertEqual(monitor.run_check(self.config_path), 1)
            # Emulate an upgrade from a state created before the dedicated field existed.
            legacy = self.state()
            legacy.pop("last_aihot_attempt_at")
            self.write_state(legacy)
            self.config["url"] = custom
            self.write_config()
            self.assertEqual(monitor.run_check(self.config_path), 0)
            self.assertTrue(self.state().get("last_aihot_attempt_at"))
            self.config["url"] = official
            self.write_config()
            self.assertEqual(monitor.run_check(self.config_path), 0)
            self.assertEqual(fetch.call_count, 2)

    def test_undelivered_failure_alert_is_discarded_when_api_recovers(self):
        self.failed_channels.add("macos")
        self.server.responses = [{"status": 406}, {"payload": {"events": []}}]
        self.assertEqual(monitor.run_check(self.config_path), 1)
        self.assertEqual(self.state()["pending_notifications"][0]["kind"], "failure")
        self.failed_channels.clear()
        self.assertEqual(monitor.run_check(self.config_path), 0)
        self.assertEqual([call[1] for call in self.calls], ["监控异常"])
        self.assertEqual(self.state()["pending_notifications"], [])

    def test_invalid_response_alerts_without_advancing_baseline(self):
        self.server.responses = [{"payload": {"events": [{"id": "bad"}]}}]
        self.assertEqual(monitor.run_check(self.config_path), 1)
        state = self.state()
        self.assertEqual(state["health"]["last_error"]["kind"], "invalid_response")
        self.assertEqual(state["last_checked_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(state["events"], {})
        self.assertIn("格式无法解析", self.calls[0][2])

    def test_denied_macos_permission_is_recorded_and_event_stays_queued(self):
        self.patcher.stop()
        self.server.responses = [{"payload": {"events": [self.event()]}}]
        with patch.object(monitor, "macos_notification", side_effect=RuntimeError("permission-not-granted")):
            self.assertEqual(monitor.run_check(self.config_path), 2)
        state = self.state()
        self.assertEqual(state["health"]["last_delivery"]["macos"]["reason"], "permission_denied")
        self.assertEqual(state["pending_notifications"][0]["pending_channels"], ["macos"])

    def test_notifier_exit_reports_permission_denial(self):
        app = self.directory / "Notifier.app"
        executable = app / "Contents" / "MacOS" / "AIHotNotifier"
        executable.parent.mkdir(parents=True)
        executable.touch()

        def denied(command, **_options):
            Path(command[7]).write_text("permission-not-granted", encoding="utf-8")
            raise subprocess.CalledProcessError(3, command)

        with patch.object(monitor.subprocess, "run", side_effect=denied):
            with self.assertRaisesRegex(RuntimeError, "permission-not-granted"):
                monitor.macos_notification({"notifier_app": str(app)}, "title", "body")

    def test_repeated_incident_reminds_after_a_day(self):
        self.server.responses = [{"status": 406}, {"status": 406}, {"status": 406}]
        self.assertEqual(monitor.run_check(self.config_path), 1)
        self.assertEqual(monitor.run_check(self.config_path), 1)
        self.assertEqual(len(self.calls), 1)
        state = self.state()
        state["health"]["incident"]["last_alert_queued_at"]["macos"] = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1, minutes=1)
        ).isoformat()
        self.write_state(state)
        self.assertEqual(monitor.run_check(self.config_path), 1)
        self.assertEqual(len(self.calls), 2)

    def test_status_reports_health_and_pending_channels_without_webhook_url(self):
        self.config["webhooks"]["feishu"] = "https://example.invalid/secret"
        self.write_state({
            "initialized": True, "events": {}, "last_checked_at": monitor.utc_now(),
            "health": {"last_attempt_at": monitor.utc_now(), "consecutive_failures": 1,
                       "last_error": {"kind": "http", "http_status": 406}, "last_delivery": {}},
            "pending_notifications": [{"pending_channels": ["feishu"]}],
        })
        with patch.dict(os.environ, {"AIHOT_MONITOR_HOME": str(self.directory), "AIHOT_MONITOR_LAUNCH_AGENTS": str(self.directory)}):
            manage.launch_agent_path().touch()
            with patch.object(manage, "is_loaded", return_value=True), patch.object(manage, "read_interval", return_value=3600):
                status = manage.redact_status(self.config)
        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["consecutive_failures"], 1)
        self.assertEqual(status["pending_by_channel"]["feishu"], 1)
        self.assertNotIn("secret", json.dumps(status))

    def test_status_distinguishes_healthy_stale_failed_delivery_and_unloaded(self):
        with patch.dict(os.environ, {"AIHOT_MONITOR_HOME": str(self.directory), "AIHOT_MONITOR_LAUNCH_AGENTS": str(self.directory)}):
            manage.launch_agent_path().touch()
            with patch.object(manage, "is_loaded", return_value=True), patch.object(manage, "read_interval", return_value=3600):
                self.write_state({"initialized": True, "events": {}, "last_checked_at": monitor.utc_now()})
                self.assertEqual(manage.redact_status(self.config)["status"], "healthy")
                old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)).isoformat()
                self.write_state({"initialized": True, "events": {}, "last_checked_at": old})
                self.assertEqual(manage.redact_status(self.config)["status"], "stale")
                self.write_state({"initialized": True, "events": {}, "last_checked_at": monitor.utc_now(),
                                  "health": {"last_delivery": {"macos": {"status": "failed"}}}})
                self.assertEqual(manage.redact_status(self.config)["status"], "degraded")
            with patch.object(manage, "is_loaded", return_value=False), patch.object(manage, "read_interval", return_value=3600):
                self.assertEqual(manage.redact_status(self.config)["status"], "not_loaded")

    def test_simultaneous_checks_share_a_lock_and_do_not_duplicate_an_event(self):
        self.server.responses = [
            {"headers": {"ETag": '"tag-1"'}, "payload": {"events": [self.event()]}},
            {"status": 304, "headers": {"ETag": '"tag-1"'}},
        ]
        barrier = threading.Barrier(3)
        results = []

        def run():
            barrier.wait()
            results.append(monitor.run_check(self.config_path))

        workers = [threading.Thread(target=run) for _ in range(2)]
        for worker in workers:
            worker.start()
        barrier.wait()
        for worker in workers:
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive())
        self.assertEqual(sorted(results), [0, 0])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.state()["pending_notifications"], [])


if __name__ == "__main__":
    unittest.main()

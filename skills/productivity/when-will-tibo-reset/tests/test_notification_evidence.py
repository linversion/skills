import copy
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "monitor.py"
SPEC = importlib.util.spec_from_file_location("notification_monitor", SCRIPT)
monitor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(monitor)
START = "2026-12-22T00:00:00+08:00"


def item(key="one", **fields):
    result = {
        "id": key, "status": "announced", "type": "direct_reset",
        "createdAt": "2026-12-29T07:03:48+08:00",
        "presentation": {"phase": "announced"},
        "posts": [{"url": "https://example.org/" + key,
                   "publishedAt": "2026-12-29T07:03:48+08:00", "text": "原帖" + key}],
    }
    result.update(fields)
    return result


def change(event):
    return {"kind": "new", "event": event, "previous": None}


class NotificationEvidenceTests(unittest.TestCase):
    def test_old_credit_and_old_status_changes_only_update_the_baseline(self):
        old = item(status="confirmed", type="reset_credit", createdAt="2026-09-10",
                   updatedAt="2026-12-27", posts=[{"publishedAt": "2026-09-10"}],
                   presentation={"phase": "received", "startedAt": "2026-09-10",
                                 "receipt": {"verifiedAt": "2026-12-27"}})
        changes, records = monitor.find_changes([old], {}, START)
        self.assertEqual(changes, [])
        self.assertIn("one", records)
        old["presentation"]["phase"] = "completed"
        changes, records = monitor.find_changes([old], records, START)
        self.assertEqual(changes, [])
        self.assertEqual(records["one"]["evidence"]["phase"], "completed")

    def test_old_announcement_with_current_receipt_is_not_suppressed(self):
        event = item(createdAt="2026-09-10", posts=[], presentation={"phase": "in_progress"})
        _, records = monitor.find_changes([event], {}, START)
        event["presentation"]["receipt"] = {"day": "2026-12-28"}
        changes, records = monitor.find_changes([event], records, START)
        self.assertEqual(len(changes), 1)
        self.assertIn("部分账户到账", monitor.build_messages(changes)[0])
        self.assertFalse(monitor.find_changes([event], records, START)[0])

    def test_migration_and_cosmetic_edits_are_silent(self):
        event = item(schedule={"from": "2026-12-29T16:00:00+08:00"})
        previous = monitor.event_record(event)
        del previous["evidence"]
        previous["schedule_window"][0] = "2026-12-29T08:00:00.000Z"
        changes, records = monitor.find_changes([event], {"one": previous}, START)
        self.assertEqual(changes, [])
        event.update(title="新标题", updatedAt="2026-12-30")
        event["posts"].append({"publishedAt": "2026-08-20", "url": "https://example.org/old"})
        self.assertFalse(monitor.find_changes([event], records, START)[0])

    def test_phase_and_receipt_updates_without_new_post(self):
        event = item()
        _, records = monitor.find_changes([event], {}, START)
        for evidence, expected in [
            ({"phase": "in_progress"}, "到账未核实"),
            ({"phase": "in_progress", "startedAt": event["createdAt"]}, "已开始下发"),
            ({"phase": "mostly", "receipt": {"day": "2026-12-26"}}, "大部分已下发"),
            ({"phase": "received", "receipt": {"day": "2026-12-26"}}, "部分账户到账"),
            ({"phase": "completed"}, "已完成"),
        ]:
            event["presentation"] = evidence
            changes, records = monitor.find_changes([event], records, START)
            self.assertEqual(len(changes), 1)
            for body in monitor.build_messages(changes):
                self.assertIn(expected, body)
                self.assertNotIn("[announced]", body)
            self.assertFalse(monitor.find_changes([event], records, START)[0])

    def test_receipt_observation_is_not_post_time_or_verification(self):
        event = item(status="confirmed", schedule={"label": "原预告时间"},
                     presentation={"phase": "received", "receipt": {
                         "automatic": True, "day": "2026-12-29", "verifiedAt": "2026-12-29T08:57:00+08:00",
                         "observed": {"from": "2026-12-28T23:32:12Z", "through": "2026-12-28T23:33:04Z"}}})
        for body in monitor.build_messages([change(event)]):
            self.assertIn("AIHOT 实测到账（北京时间）：2026-12-29 07:32–07:33", body)
            self.assertNotIn("08:57", body)
            self.assertNotIn("原预告时间", body)
            self.assertIn("发布时间", body)

    def test_unclear_form_and_same_round_are_qualified(self):
        event = item("batch", type="reset_credit", status="confirmed",
                     presentation={"phase": "in_progress", "formUnclear": True,
                                   "receipt": {"day": "2026-12-28"}, "roundId": "primary"})
        changes, _ = monitor.find_changes([event], {}, START)
        msg = monitor.event_message(changes, "zh")
        for key in ("macos_title", "local_body", "webhook_body"):
            self.assertIn("同轮补充", msg[key])
            self.assertIn("方式未说明", msg[key])
            self.assertNotIn("重置卡", msg[key])
        self.assertIn("method unspecified", monitor.build_messages(changes, "en")[0])

    def test_target_is_the_matching_progress_post_not_an_unrelated_later_reply(self):
        event = item(presentation={"phase": "mostly", "reportedAt": "2026-12-28T23:03:48Z"})
        event["posts"].append({"url": "https://example.org/other", "text": "later",
                               "publishedAt": "2026-12-29T08:00:00+08:00"})
        msg = monitor.event_message([change(event)], "zh")
        self.assertEqual(msg["source_url"], "https://example.org/one")
        for key in ("local_body", "webhook_body"):
            self.assertIn(msg["source_url"], msg[key])
            self.assertIn("原帖one", msg[key])
            self.assertNotIn("later", msg[key])

    def test_combined_messages_keep_the_clicked_event_in_both_truncated_lists(self):
        changes = [change(item(str(n), status="confirmed", presentation={"phase": "received"},
                               occurredOn="2026-12-{:02d}".format(n + 1))) for n in range(12)]
        for language in ("zh", "en"):
            msg = monitor.event_message(changes, language)
            self.assertEqual(msg["source_url"], "https://example.org/11")
            for key in ("local_body", "webhook_body"):
                self.assertIn("2026-12-12", msg[key])
                self.assertNotIn("2026-12-01", msg[key])
                self.assertIn(msg["source_url"], msg[key])

    def test_withdrawal_notifies_once_and_missing_snapshot_alone_does_not(self):
        event = item()
        _, records = monitor.find_changes([event], {})
        action = dict(action="withdraw", statusChanged=True, eventIds=["one"], publishedAt="2026-12-29")
        self.assertFalse(monitor.find_changes([], records, START)[0])
        self.assertFalse(monitor.find_changes([event], records, START, [action])[0])
        changes, records = monitor.find_changes([], records, START, [action])
        self.assertIn("已撤回", monitor.build_messages(changes)[0])
        self.assertFalse(monitor.find_changes([], records, START, [action])[0])

    def test_failed_combined_message_retains_only_unsuperseded_events_and_channels(self):
        state = monitor.prepare_state({})
        config = {"webhooks": {"feishu": "https://example.invalid/"}}
        first, second = item("first"), item("second")
        monitor.queue_event_changes(state, config, [change(first), change(second)])
        state["pending_notifications"][0]["pending_channels"] = ["feishu"]
        second["presentation"]["phase"] = "completed"
        monitor.queue_event_changes(state, config, [change(second)])
        old, new = state["pending_notifications"]
        self.assertEqual(old["pending_channels"], ["feishu"])
        self.assertIn("first", old["source_url"])
        self.assertNotIn("second", old["local_body"])
        self.assertEqual(new["pending_channels"], ["macos", "feishu"])
        self.assertIn("已完成", new["local_body"])

    def test_webhook_needs_an_explicit_success_acknowledgement(self):
        with patch.object(monitor.urllib.request, "urlopen") as send:
            response = send.return_value.__enter__.return_value
            response.status = 200
            for body in (b"{}", b"<html>error</html>", b'{"errcode":123}', b""):
                response.read.return_value = body
                with self.assertRaises(RuntimeError):
                    monitor.post_json("https://example.invalid/", {}, 1)
            for key in ("errcode", "StatusCode", "code"):
                response.read.return_value = json.dumps({key: 0}).encode()
                monitor.post_json("https://example.invalid/", {}, 1)

    def test_first_snapshot_and_304_do_not_replay_old_notifications(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = Path(folder) / "config.json"
            cfg.write_text(json.dumps({"url": "https://example.invalid/"}))
            old = item("old", createdAt="2026-09-10", posts=[], updatedAt="2026-12-27")
            recent = item("current")
            base = {"events": [recent], "historyFrom": START}
            updated = copy.deepcopy(base)
            updated["events"].append(old)
            updated["events"][0]["presentation"]["phase"] = "mostly"
            with patch.object(monitor, "fetch_feed", side_effect=[(base, "a"), (updated, "b"), (None, "b")]), \
                    patch.object(monitor, "notify", return_value=[]) as notify:
                for _ in range(3):
                    self.assertEqual(monitor.run_check(cfg), 0)
                notify.assert_called_once()
                self.assertIn("大部分已下发", notify.call_args.args[2])
                self.assertNotIn("预告", notify.call_args.args[2])
                self.assertEqual(set(json.loads((cfg.parent / "state.json").read_text())["events"]), {"old", "current"})


if __name__ == "__main__":
    unittest.main()

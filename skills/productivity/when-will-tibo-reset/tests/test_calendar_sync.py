import copy
import datetime as dt
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location("calendar_test_" + name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


calendar = load_script("calendar_sync")
monitor = load_script("monitor")
manage = load_script("manage")
TODAY = dt.date(2026, 12, 1)


def event(**changes):
    result = {
        "id": "event-1", "type": "direct_reset", "status": "announced", "title": "额度重置预告",
        "schedule": {"from": "2026-12-02", "through": "2026-12-02", "label": "明天"},
        "estimate": None, "presentation": {"status": "announced", "scopeLabel": "部分用户"},
        "posts": [{"url": "https://x.com/example/status/1", "publishedAt": "2026-12-01T00:00:00Z"}],
        "url": "https://aihot.news/resets",
    }
    result.update(changes)
    return result


class CalendarPlanTests(unittest.TestCase):
    def test_source_link_compares_timestamps_across_timezones(self):
        item = event(posts=[
            {"publishedAt": "2026-12-02T15:00:00+08:00", "url": "https://example.invalid/older"},
            {"publishedAt": "2026-12-02T08:00:00Z", "url": "https://example.invalid/newer"},
        ])
        self.assertEqual(calendar.source_link(item), "https://example.invalid/newer")

    def test_source_date_uses_short_status_title_and_all_day_window(self):
        spec = calendar.build_event_spec(event(), today=TODAY)
        self.assertEqual(spec["title"], "Codex · 待生效 · 额度重置")
        self.assertEqual((spec["start_date"], spec["end_date_exclusive"]), ("2026-12-02", "2026-12-03"))
        self.assertEqual(spec["url"], "https://x.com/example/status/1")

    def test_estimated_window_and_card_are_explicitly_marked(self):
        item = event(type="reset_credit", schedule=None, estimate={
            "from": "2026-12-02", "through": "2026-12-03", "label": "预计两天内", "reason": "历史时段"
        })
        spec = calendar.build_event_spec(item, today=TODAY)
        self.assertEqual(spec["title"], "Codex · 待生效 · 发重置卡（预计）")
        self.assertEqual((spec["start_date"], spec["end_date_exclusive"]), ("2026-12-02", "2026-12-04"))
        self.assertEqual(spec["date_source"], "estimate")

    def test_inferred_source_date_is_marked_estimated(self):
        item = event(presentation={"status": "announced", "timeInferred": True})
        self.assertEqual(calendar.build_event_spec(item, today=TODAY)["title"],
                         "Codex · 待生效 · 额度重置（预计）")

    def test_without_future_date_no_new_calendar_event(self):
        self.assertIsNone(calendar.build_event_spec(event(schedule=None, estimate=None), today=TODAY))
        self.assertIsNone(calendar.build_event_spec(event(schedule={"from": "2026-11-01"}), today=TODAY))
        self.assertIsNone(calendar.build_event_spec(event(status="confirmed"), today=TODAY))

    def test_new_confirmed_event_prefers_actual_occurrence(self):
        item = event(status="confirmed", occurredOn="2026-12-15",
                     confirmedAt="2026-12-16T00:00:00+08:00")
        state = {"events": {}, "pending": {}}
        calendar.plan_feed(state, {"events": [item]}, today=TODAY)
        spec = state["pending"][item["id"]]
        self.assertEqual((spec["start_date"], spec["date_source"]), ("2026-12-15", "occurrence"))
        self.assertEqual(spec["title"], "Codex · 已确认 · 额度重置")

    def test_new_confirmed_event_marks_fallback_dates_and_is_idempotent(self):
        for field, value, expected_day, source, label in (
            ("confirmedAt", "2026-12-14T17:00:00Z", "2026-12-15", "confirmation_post", "确认日期"),
            ("updatedAt", "2026-12-15T08:25:05+08:00", "2026-12-15", "record_update", "记录更新日期"),
        ):
            with self.subTest(field=field):
                item = event(status="confirmed", schedule=None, **{field: value})
                state = {"events": {}, "pending": {}}
                calendar.plan_feed(state, {"events": [item]}, today=TODAY)
                spec = state["pending"].pop(item["id"])
                self.assertEqual((spec["start_date"], spec["date_source"]), (expected_day, source))
                self.assertIn(label, spec["title"])
                state["events"][item["id"]] = {"spec": spec}
                calendar.plan_feed(state, {"events": [item]}, today=TODAY)
                self.assertEqual(state["pending"], {})

    def test_history_estimate_matches_inferred_card_and_stays_stable(self):
        item = event(type="reset_credit", schedule=None, estimate={
            "from": "2026-11-25T08:30:00+08:00", "through": "2026-11-25T13:30:00+08:00"
        }, presentation={"status": "likely_completed"})
        notes = "到账未核实的通知正文"
        spec = calendar.build_history_event_spec(item, dt.date(2026, 11, 25), TODAY, notes)
        self.assertEqual((spec["start_date"], spec["end_date_exclusive"]), ("2026-11-25", "2026-11-26"))
        self.assertEqual(spec["title"], "Codex · 推算 · 发重置卡")
        self.assertEqual(spec["notes"], notes)
        state = {"events": {item["id"]: {"spec": spec}}, "pending": {}}
        calendar.plan_feed(state, {"events": [item]}, today=TODAY)
        self.assertEqual(state["pending"], {})

    def test_history_confirmation_uses_beijing_post_date_as_a_fallback(self):
        item = event(type="reset_credit", status="confirmed", schedule=None, estimate=None,
                     occurredOn=None, confirmedAt="2026-11-25T16:26:16Z",
                     presentation={"status": "confirmed", "timeInferred": True})
        spec = calendar.build_history_event_spec(item, dt.date(2026, 11, 25), TODAY, "通知正文")
        self.assertEqual(spec["start_date"], "2026-11-26")
        self.assertEqual(spec["date_source"], "confirmation_post")
        self.assertEqual(spec["title"], "Codex · 已确认 · 发重置卡（确认日期）")
        self.assertEqual(spec["notes"], "通知正文")
        state = {"events": {item["id"]: {"spec": spec}}, "pending": {}}
        calendar.plan_feed(state, {"events": [item]}, today=TODAY)
        self.assertEqual(state["pending"], {})

    def test_history_uses_estimate_start_when_a_deadline_is_the_next_day(self):
        item = event(schedule={"from": "2026-10-24T01:00:00+08:00"}, estimate={
            "from": "2026-10-23T15:00:00+08:00", "through": "2026-10-24T01:00:00+08:00"
        }, presentation={"status": "likely_completed"})
        spec = calendar.build_history_event_spec(item, dt.date(2026, 10, 1), TODAY)
        self.assertEqual((spec["start_date"], spec["end_date_exclusive"]), ("2026-10-23", "2026-10-24"))
        self.assertEqual(spec["title"], "Codex · 推算 · 额度重置")

    def test_history_prefers_verified_occurrence_and_respects_date_range(self):
        item = event(status="confirmed", schedule=None, occurredOn="2026-11-24",
                     confirmedAt="2026-11-25T16:26:16Z")
        self.assertIsNone(calendar.build_history_event_spec(item, dt.date(2026, 11, 25), TODAY))
        spec = calendar.build_history_event_spec(item, dt.date(2026, 11, 24), TODAY)
        self.assertEqual(spec["start_date"], "2026-11-24")
        self.assertEqual(spec["date_source"], "occurrence")

    def test_unknown_reset_type_is_not_labeled_as_a_direct_reset(self):
        with self.assertRaises(ValueError):
            calendar.build_event_spec(event(type="new_unrecognized_type"), today=TODAY)

    def test_unrecognized_status_and_invalid_estimate_fail_closed(self):
        with self.assertRaises(ValueError):
            calendar.build_event_spec(event(status="unexpected"), today=TODAY)
        with self.assertRaises(ValueError):
            calendar.build_event_spec(event(estimate="invalid"), today=TODAY)

    def test_confirmation_updates_existing_entry_without_claiming_its_actual_day(self):
        item = event(schedule=None, estimate={"from": "2026-12-02", "through": "2026-12-02",
                                             "label": "预计明天", "reason": "推算"})
        previous = calendar.build_event_spec(item, today=TODAY, notification_notes="原通知正文")
        confirmed = calendar.build_event_spec(event(status="confirmed", schedule=None, estimate=None),
                                              previous=previous, today=TODAY, notification_notes="更新通知正文")
        self.assertEqual(confirmed["title"], "Codex · 已确认 · 额度重置（预计）")
        self.assertEqual(confirmed["start_date"], previous["start_date"])
        self.assertEqual(confirmed["notes"], "更新通知正文")

    def test_invalidated_date_is_marked_unknown_without_moving_the_event(self):
        previous = calendar.build_event_spec(event(), today=TODAY)
        updated = calendar.build_event_spec(event(schedule=None, estimate=None), previous=previous, today=TODAY)
        self.assertEqual(updated["title"], "Codex · 日期待定 · 额度重置")
        self.assertEqual(updated["start_date"], previous["start_date"])

    def test_calendar_notes_use_notification_body_and_do_not_change_on_an_unchanged_feed(self):
        item = event()
        change = {"kind": "new", "event": item, "previous": None}
        body = monitor.build_messages([change], "zh")[0]
        state = {"events": {}, "pending": {}}
        calendar.plan_feed(state, {"events": [item]}, today=TODAY,
                           notes_by_event={item["id"]: body})
        spec = state["pending"].pop(item["id"])
        self.assertEqual(spec["notes"], body)
        state["events"][item["id"]] = {"spec": spec}
        calendar.plan_feed(state, {"events": [item]}, today=TODAY,
                           default_notes=lambda _event: "should not replace the last notification")
        self.assertEqual(state["pending"], {})

    def test_same_id_is_updated_and_withdrawal_marks_only_managed_event(self):
        state = {"events": {}, "pending": {}}
        calendar.plan_feed(state, {"events": [event()]}, today=TODAY)
        first = state["pending"].pop("event-1")
        state["events"]["event-1"] = {"uid": "calendar-uid", "spec": first}
        changed = event(schedule={"from": "2026-12-04", "label": "改期"})
        calendar.plan_feed(state, {"events": [changed]}, today=TODAY)
        self.assertEqual(list(state["pending"]), ["event-1"])
        self.assertEqual(state["pending"]["event-1"]["start_date"], "2026-12-04")
        calendar.plan_feed(state, {"events": []}, today=TODAY)
        self.assertEqual(state["pending"], {})
        calendar.plan_feed(state, {"events": [], "activities": [
            {"action": "withdraw", "statusChanged": True, "eventIds": ["event-1", "unmanaged"]}
        ]}, today=TODAY)
        self.assertEqual(list(state["pending"]), ["event-1"])
        self.assertEqual(state["pending"]["event-1"]["title"], "Codex · 已撤回 · 额度重置")

    def test_current_snapshot_overrides_older_withdrawal_activity(self):
        spec = calendar.build_event_spec(event(), today=TODAY)
        state = {"events": {"event-1": {"spec": spec}}, "pending": {}}
        calendar.plan_feed(state, {"events": [event()], "activities": [
            {"action": "withdraw", "statusChanged": True, "eventIds": ["event-1"]}
        ]}, today=TODAY)
        self.assertEqual(state["pending"], {})

    def test_apple_script_arguments_are_passed_without_interpolation(self):
        spec = calendar.build_event_spec(event(), today=TODAY)
        spec["title"] = 'Codex · 待生效 · " & malicious'
        with patch.object(calendar, "run_apple_script", return_value="calendar-uid\tevent-uid") as execute:
            result = calendar.upsert_event("instance", "event-1", spec)
        self.assertEqual(result, ("calendar-uid", "event-uid"))
        self.assertIn(spec["title"], execute.call_args.args[0])
        self.assertNotIn(spec["title"], calendar.APPLE_SCRIPT)

    def test_url_marker_keeps_the_original_source_and_is_stable(self):
        first, token = calendar.event_url_with_marker("https://x.com/user/status/1#context", "instance", "event-1")
        second, _ = calendar.event_url_with_marker("https://x.com/user/status/2", "instance", "event-1")
        self.assertTrue(first.startswith("https://x.com/user/status/1#context&"))
        self.assertTrue(second.endswith("#" + token))
        self.assertNotIn(token, calendar.APPLE_SCRIPT)


class CalendarMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name)
        self.config = {
            "url": "http://example.invalid/feed", "user_agent": "test",
            "notifications": {"macos": True}, "webhooks": {}, "language": "zh",
            "calendar": {"enabled": True, "name": calendar.CALENDAR_NAME, "instance_id": "instance"},
        }
        self.config_path = self.path / "config.json"
        self.state_path = self.path / "state.json"
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        self.state_path.write_text(json.dumps({"initialized": True, "events": {}, "etag": '"old"',
                                               "etag_url": self.config["url"]}), encoding="utf-8")
        self.calls = []

        def dispatch(_config, title, local, _webhook, **options):
            self.calls.append((title, options["channels"][0]))
            return []

        self.patches = [patch.object(monitor, "load_calendar_module", return_value=calendar),
                        patch.object(monitor, "notify", side_effect=dispatch)]
        for current in self.patches:
            current.start()
            self.addCleanup(current.stop)

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def test_initial_full_fetch_is_forced_then_304_does_not_duplicate(self):
        future = (dt.datetime.now().astimezone().date() + dt.timedelta(days=1)).isoformat()
        item = event(schedule={"from": future, "label": "明天"})
        with patch.object(monitor, "fetch_feed", side_effect=[({"events": [item]}, '"new"'), (None, '"new"')]) as fetch, \
                patch.object(calendar, "ensure_calendar", return_value="calendar-uid") as ensure, \
                patch.object(calendar, "upsert_event", return_value=("calendar-uid", "event-uid")) as upsert:
            self.assertEqual(monitor.run_check(self.config_path), 0)
            self.assertIsNone(fetch.call_args_list[0].args[1])
            self.assertEqual(monitor.run_check(self.config_path), 0)
        ensure.assert_called_once()
        upsert.assert_called_once()
        self.assertEqual(self.state()["calendar"]["events"]["event-1"]["uid"], "event-uid")
        self.assertEqual(self.state()["calendar"]["pending"], {})
        expected = monitor.build_messages([{"kind": "new", "event": item, "previous": None}], "zh")[0]
        self.assertEqual(self.state()["calendar"]["events"]["event-1"]["spec"]["notes"], expected)

    def test_calendar_failure_is_reported_then_retried_after_304(self):
        future = (dt.datetime.now().astimezone().date() + dt.timedelta(days=1)).isoformat()
        item = event(schedule={"from": future, "label": "明天"})
        with patch.object(monitor, "fetch_feed", side_effect=[({"events": [item]}, '"new"'), (None, '"new"')]), \
                patch.object(calendar, "ensure_calendar", return_value="calendar-uid"), \
                patch.object(calendar, "upsert_event", side_effect=[calendar.CalendarSyncError("automation_denied"),
                                                                   ("calendar-uid", "event-uid")]):
            self.assertEqual(monitor.run_check(self.config_path), 2)
            self.assertIn("event-1", self.state()["calendar"]["pending"])
            self.assertEqual(self.calls[-1][0], "日历同步失败")
            self.assertEqual(monitor.run_check(self.config_path), 0)
        self.assertEqual(self.state()["calendar"]["pending"], {})
        self.assertIsNone(self.state()["calendar"]["last_error"])
        self.assertEqual(self.calls[-1][0], "日历同步已恢复")

    def test_skipped_poll_still_retries_calendar_queue(self):
        future = (dt.datetime.now().astimezone().date() + dt.timedelta(days=1)).isoformat()
        item = event(schedule={"from": future, "label": "明天"})
        spec = calendar.build_event_spec(item)
        self.config["url"] = "https://aihot.news/api/v1/codex-resets/recent"
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        self.state_path.write_text(json.dumps({
            "initialized": True, "events": {}, "etag_url": self.config["url"],
            "last_checked_at": monitor.utc_now(),
            "calendar": {"instance_id": "instance", "initialized": True, "events": {},
                         "calendar_uid": "calendar-uid", "pending": {"event-1": spec}},
        }), encoding="utf-8")
        with patch.object(monitor, "fetch_feed") as fetch, \
                patch.object(calendar, "upsert_event", return_value=("calendar-uid", "event-uid")):
            self.assertEqual(monitor.run_check(self.config_path), 0)
        fetch.assert_not_called()
        self.assertEqual(self.state()["calendar"]["pending"], {})

    def test_calendar_update_reuses_the_saved_event_uid(self):
        tomorrow = dt.datetime.now().astimezone().date() + dt.timedelta(days=1)
        original = event(schedule={"from": tomorrow.isoformat(), "label": "明天"})
        updated = event(schedule={"from": (tomorrow + dt.timedelta(days=1)).isoformat(), "label": "改期"})
        previous = calendar.build_event_spec(original, notification_notes="原通知")
        self.state_path.write_text(json.dumps({
            "initialized": True, "events": {}, "calendar": {
                "instance_id": "instance", "initialized": True, "calendar_uid": "calendar-uid",
                "pending": {}, "events": {"event-1": {"uid": "native-event-uid", "spec": previous}},
            },
        }), encoding="utf-8")
        with patch.object(monitor, "fetch_feed", return_value=({"events": [updated]}, '"new"')), \
                patch.object(calendar, "upsert_event", return_value=("calendar-uid", "native-event-uid")) as upsert:
            self.assertEqual(monitor.run_check(self.config_path), 0)
        self.assertEqual(upsert.call_args.args[-1], "native-event-uid")

    def test_status_degrades_when_calendar_has_pending_work(self):
        state = self.state()
        state.update({"last_checked_at": monitor.utc_now(), "calendar": {
            "initialized": True, "calendar_uid": "calendar-uid", "pending": {"event-1": {}}, "events": {}
        }})
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        with patch.object(manage, "data_dir", return_value=self.path), \
                patch.object(manage, "is_loaded", return_value=True), \
                patch.object(manage, "read_interval", return_value=3600), \
                patch.object(manage, "launch_agent_path", return_value=self.config_path):
            status = manage.redact_status(self.config)
        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["calendar"]["pending_count"], 1)


if __name__ == "__main__":
    unittest.main()

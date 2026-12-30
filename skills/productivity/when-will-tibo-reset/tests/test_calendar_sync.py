import copy
import datetime as dt
import importlib.util
import json
import subprocess
import tempfile
import unittest
from functools import partial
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


def check_date_writes(test, intervals):
    # Run the actual date assignments on local variables. EventKit validates
    # every write, so checking only the final interval misses a failed move.
    block = calendar.APPLE_SCRIPT.split("set oldNotes to description of targetEvent", 1)[1]
    block = block.split("set allday event of targetEvent", 1)[0]
    block = block.replace("start date of targetEvent", "oldStart").replace("end date of targetEvent", "oldEnd")

    commands = []
    for line in block.splitlines():
        if "description of targetEvent" in line or "summary of targetEvent" in line:
            continue
        commands.append(line)
        if "set oldStart to" in line or "set oldEnd to" in line:
            commands.append('if oldStart > oldEnd then error "inverted dates"')
    test.assertNotIn("targetEvent", "\n".join(commands))
    cases = ", ".join("{" + ", ".join(map(str, row)) + "}" for row in intervals)
    script = "repeat with bounds in {" + cases + "}\n" + """
        set {oldStart, oldEnd, startValue, endValue} to contents of bounds
    """ + "\n".join(commands) + """
        if oldStart is not startValue or oldEnd is not endValue then error "incorrect dates"
    end repeat
    """
    result = subprocess.run(["/usr/bin/osascript", "-"], input=script, text=True, capture_output=True, timeout=10)
    test.assertEqual(result.returncode, 0, result.stderr)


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
        self.assertEqual((spec["start_date"], spec["end_date_exclusive"]), ("2026-12-02", "2026-12-03"))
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

    def test_metadata_edit_alone_does_not_create_a_reset(self):
        item = event(status="confirmed", schedule=None, posts=[], updatedAt="2026-12-27T08:25:05+08:00")
        state = {"pending": {item["id"]: {"date_source": "record_update"}}}
        calendar.plan_feed(state, {"events": [item]}, today=TODAY)
        self.assertEqual(state["pending"], {})
        self.assertIsNone(calendar.build_history_event_spec(item, TODAY, dt.date(2026, 12, 31)))

    def test_september_credit_edited_in_december_moves_back_and_stays_there(self):
        item = event(type="reset_credit", status="confirmed", schedule=None,
                     updatedAt="2026-12-27T14:36:02+08:00", confirmationBasis="receipt_review",
                     presentation={"phase": "received", "startedAt": "2026-09-09T18:23:34Z",
                                   "receipt": {"day": None, "verifiedAt": "2026-09-13T10:36:02+08:00"}})
        previous = {"date_source": "record_update", "start_date": "2026-12-27",
                    "end_date_exclusive": "2026-12-28", "notes": "通知"}
        state = {"events": {item["id"]: {"spec": previous, "uid": "same"}}, "pending": {}}
        calendar.plan_feed(state, {"events": [item]}, today=TODAY)
        spec = state["pending"].pop(item["id"])
        self.assertEqual((spec["start_date"], spec["end_date_exclusive"]), ("2026-09-10", "2026-09-11"))
        self.assertEqual(spec["title"], "Codex · 重置卡")
        self.assertIn("开始下发（北京时间）：2026-09-10 02:23", spec["notes"])
        self.assertEqual(calendar.build_history_event_spec(item, dt.date(2026, 9, 1), TODAY, "通知"), spec)
        state["events"][item["id"]]["spec"] = spec
        item["updatedAt"] = "2027-01-01T00:00:00Z"
        calendar.plan_feed(state, {"events": [item]}, today=TODAY)
        self.assertEqual(state["pending"], {})

    def test_recent_window_does_not_backfill_old_edits_but_repairs_existing_entries(self):
        old = event(id="old", presentation={"phase": "in_progress", "startedAt": "2026-09-10"},
                    schedule=None, updatedAt="2026-12-27")
        managed = dict(old, id="managed")
        boundary = event(id="new", status="confirmed", occurredOn="2026-12-23")
        previous = {"date_source": "record_update", "start_date": "2026-12-27",
                    "end_date_exclusive": "2026-12-28"}
        state = {"events": {"managed": {"spec": previous}}}
        feed = {"historyFrom": "2026-12-22T16:00:00Z", "events": [old, managed, boundary]}
        calendar.plan_feed(state, feed, today=dt.date(2026, 12, 29))
        self.assertEqual(set(state["pending"]), {"managed", "new"})
        self.assertEqual(state["pending"]["managed"]["start_date"], "2026-09-10")

    def test_review_without_day_or_start_uses_earliest_message_not_verification(self):
        item = event(status="confirmed", confirmationBasis="receipt_review", schedule=None,
                     posts=[{"publishedAt": "2026-09-13"}, {"publishedAt": "2026-09-09T20:00:00Z"}])
        spec = calendar.build_event_spec(item, today=TODAY)
        self.assertEqual(spec["start_date"], "2026-09-10")
        self.assertIn("最早消息日期", spec["title"])

    def test_confirmation_replaces_a_multiday_announcement_and_accepts_later_correction(self):
        item = event(schedule={"from": "2026-12-29T16:00:00+08:00", "through": "2026-12-30T16:00:00+08:00"})
        first = calendar.build_event_spec(item, today=TODAY)
        self.assertEqual((first["start_date"], first["end_date_exclusive"]), ("2026-12-29", "2026-12-30"))
        item.update(status="confirmed", confirmedAt="2026-12-29T18:00:00Z")
        second = calendar.build_event_spec(item, previous=first, today=TODAY)
        self.assertEqual((second["start_date"], second["end_date_exclusive"]), ("2026-12-30", "2026-12-31"))
        self.assertIn("确认日期", second["title"])
        item["occurredOn"] = "2026-12-29"
        final = calendar.build_event_spec(item, previous=second, today=TODAY)
        self.assertEqual((final["start_date"], final["end_date_exclusive"]), ("2026-12-29", "2026-12-30"))
        self.assertEqual(final["date_source"], "occurrence")

    def test_partial_receipt_overrides_legacy_announcement_and_expired_window(self):
        item = event(presentation={"status": "in_progress", "phase": "mostly", "expired": True,
                                   "startedAt": "2026-12-25", "receipt": {"day": "2026-12-26"}})
        spec = calendar.build_event_spec(item, today=dt.date(2026, 12, 29))
        self.assertEqual(spec["start_date"], "2026-12-26")
        self.assertEqual(spec["title"], "Codex · 已确认重置")
        self.assertEqual(spec["category"], "reset")
        self.assertEqual(spec, calendar.build_history_event_spec(item, TODAY, dt.date(2026, 12, 29)))

    def test_unclear_form_and_related_batches_are_not_labeled_as_another_automatic_reset(self):
        item = event(status="confirmed", occurredOn="2026-12-28", presentation={"formUnclear": True})
        self.assertIn("方式未说明", calendar.build_event_spec(item)["title"])
        item["presentation"] = {"roundId": "other-id"}
        self.assertIn("同轮补充", calendar.build_event_spec(item)["title"])

    def test_announcement_uses_beijing_day_for_both_window_edges(self):
        item = event(schedule={"from": "2026-12-01T16:00:00Z", "through": "2026-12-02T15:59:59Z"})
        spec = calendar.build_event_spec(item, today=TODAY)
        self.assertEqual((spec["start_date"], spec["end_date_exclusive"]), ("2026-12-02", "2026-12-03"))

    def test_reclassification_refreshes_stale_calendar_notes_without_new_notification(self):
        item = event(status="confirmed", confirmedAt="2026-12-01T17:00:00Z")
        old = calendar.build_event_spec(item, today=TODAY, notification_notes="旧额度重置")
        state = {"events": {item["id"]: {"spec": old}}}
        item["type"] = "reset_credit"
        calendar.plan_feed(state, {"events": [item]}, today=TODAY, default_notes=lambda _: "发卡")
        spec = state["pending"][item["id"]]
        self.assertEqual(spec["notes"], "发卡")
        self.assertEqual(spec["start_date"], "2026-12-02")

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

    def test_website_marks_and_dates_match_for_partial_complete_credit_and_unknown(self):
        for phase, fields, expected in (
            ("mostly", {"startedAt": "2026-12-26"}, "reset"),
            ("received", {"receipt": {"day": "2026-12-26"}}, "reset"),
            ("completed", {"startedAt": "2026-12-26"}, "reset"),
            ("in_progress", {"startedAt": "2026-12-26"}, "reset"),
            ("in_progress", {"receipt": {"day": "2026-12-26"}, "formUnclear": True}, "unspecified"),
            ("in_progress", {"reportedAt": "2026-12-26"}, "pending"),
            ("unverified", {}, "pending"),
            ("mostly", {"counted": False}, "pending"),
        ):
            with self.subTest(phase=phase, fields=fields):
                item = event(presentation=dict(fields, phase=phase))
                spec = calendar.build_event_spec(item, today=TODAY)
                self.assertEqual(spec["category"], expected)
        credit = event(type="reset_credit", presentation={"phase": "in_progress", "startedAt": "2026-11-25"})
        self.assertEqual(calendar.build_event_spec(credit)["category"], "card")

    def test_cross_day_forecast_has_one_marker_and_full_beijing_window_in_notes(self):
        item = event(presentation={"phase": "announced"}, schedule={
            "from": "2026-12-29T08:00:00Z", "through": "2026-12-30T08:00:00Z", "precision": "date"})
        spec = calendar.build_event_spec(item, today=TODAY)
        self.assertEqual(spec["title"], "Codex · 重置预告")
        self.assertEqual((spec["start_date"], spec["end_date_exclusive"]), ("2026-12-29", "2026-12-30"))
        self.assertIn("2026-12-29 16:00 至 2026-12-30 16:00", spec["notes"])
        updated = calendar.build_event_spec(dict(item, status="confirmed", occurredOn="2026-12-30",
                                                  presentation={"phase": "received"}), previous=spec,
                                            today=TODAY, notification_notes="部分到账")
        self.assertEqual(updated["start_date"], "2026-12-30")
        self.assertNotIn("预计时间", updated["notes"])

    def test_same_round_keeps_one_uid_and_partial_snapshots_preserve_other_reports(self):
        main = event(id="main", status="confirmed", occurredOn="2026-10-03",
                     presentation={"roundId": "main", "phase": "completed"})
        batch = event(id="batch", status="confirmed", occurredOn="2026-10-03",
                      presentation={"roundId": "main", "phase": "completed", "exceptionsZh": "补发"})
        state = {"events": {}, "pending": {}}
        describe = lambda e: e["id"] + " 原帖"
        calendar.plan_feed(state, {"events": [batch, main]}, default_notes=describe)
        self.assertEqual(list(state["pending"]), ["main"])
        spec = state["pending"].pop("main")
        self.assertIn("main 原帖", spec["notes"])
        self.assertIn("batch 原帖", spec["notes"])
        self.assertEqual(spec["notes"].count("同轮补充"), 1)
        state["events"]["main"] = {"uid": "primary", "spec": spec}
        for feed in ([main], [batch], [main, batch]):
            calendar.plan_feed(state, {"events": feed}, default_notes=describe)
            self.assertFalse(state["pending"])
        calendar.plan_feed(state, {"events": [main], "activities": [
            {"action": "withdraw", "eventIds": ["batch"], "statusChanged": True}]}, default_notes=describe)
        self.assertNotIn("batch 原帖", state["pending"]["main"]["notes"])
        self.assertIn("main 原帖", state["pending"]["main"]["notes"])

    def test_history_repair_only_updates_previously_managed_ids(self):
        existing = event(status="confirmed", occurredOn="2026-12-02", presentation={"phase": "received"})
        missing = event(id="archived", status="confirmed", occurredOn="2026-12-03")
        state = {"events": {"event-1": {"uid": "old", "spec": {"title": "旧标题"}}}}
        calendar.plan_feed(state, {"events": [missing, existing]}, existing_only=True)
        self.assertEqual(list(state["pending"]), ["event-1"])
        self.assertEqual(state["events"]["event-1"]["uid"], "old")
        self.assertNotIn("archived", state["events"])

    def test_calendar_links_and_notes_use_confirmation_and_keep_followup_link(self):
        item = event(status="confirmed", confirmedAt="2026-10-02T21:18:00Z", presentation={"phase": "completed"},
                     posts=[{"publishedAt": "2026-10-03T05:18:00+08:00", "url": "https://example.org/proof"},
                            {"publishedAt": "2026-10-03T12:26:00+08:00", "url": "https://example.org/later"}])
        spec = calendar.build_event_spec(item, notification_notes=monitor.build_messages([
            {"event": item, "kind": "current"}])[0])
        self.assertEqual(spec["url"], "https://example.org/proof")
        self.assertIn(spec["url"], spec["notes"])
        self.assertIn("后续原帖：https://example.org/later", spec["notes"])

    def test_invalid_calendar_interval_never_reaches_calendar(self):
        spec = calendar.build_event_spec(event(), today=TODAY)
        spec["end_date_exclusive"] = spec["start_date"]
        with patch.object(calendar, "run_apple_script") as execute:
            with self.assertRaises(calendar.CalendarSyncError):
                calendar.upsert_event("instance", "event-1", spec)
            execute.assert_not_called()

    @unittest.skipUnless(Path("/usr/bin/osascript").exists(), "requires AppleScript")
    def test_calendar_never_sees_inverted_dates_during_reschedule(self):
        check_date_writes(self, [(0, 9, 10, 19), (10, 19, 0, 9), (0, 19, 10, 19), (0, 9, 0, 9)])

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

    def test_color_calendars_have_distinct_markers_and_reuse_the_original(self):
        with patch.object(calendar, "run_apple_script", side_effect=lambda args: args[2]) as script:
            markers = calendar.ensure_color_calendars("instance")
        self.assertEqual(markers["reset"], "AIHOT-CODEX-CALENDAR-instance")
        self.assertEqual(len(set(markers.values())), 4)
        self.assertEqual(len({tuple(call.args[0][3:]) for call in script.call_args_list}), 4)
        self.assertEqual(calendar.calendar_category({"event_status": "withdrawn", "category": "reset"}),
                         "unspecified")

    def test_migration_moves_only_the_other_categories_and_is_repeatable(self):
        self.config["calendar"]["color_by_type"] = True
        markers = {key: calendar.calendar_marker("instance", key) for key in calendar.CALENDAR_COLORS}
        entries = {key: {"uid": "old-" + key, "spec": {"category": key}} for key in markers}
        state = monitor.prepare_state({"calendar": {"events": entries, "initialized": True,
                                                     "calendar_uid": markers["reset"]}})
        with patch.object(calendar, "ensure_color_calendars", return_value=markers) as ensure, \
                patch.object(calendar, "transfer_event", side_effect=lambda *args: "new-" + args[1]) as move, \
                patch.object(calendar, "upsert_event") as create:
            for _ in range(2):
                self.assertFalse(monitor.flush_calendar(self.config, state, self.state_path))
        ensure.assert_called_once()
        self.assertEqual(move.call_count, 3)
        create.assert_not_called()
        self.assertEqual(entries["reset"]["uid"], "old-reset")
        self.assertEqual(entries["card"]["calendar_uid"], markers["card"])
        self.assertEqual(state["calendar"]["calendar_uid"], markers["reset"])

    def test_dec29_forecast_moves_to_dec30_without_duplicating_dec29(self):
        self.config["calendar"]["color_by_type"] = True
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        first = event(id="first", status="confirmed", occurredOn="2026-12-29", schedule=None,
                      presentation={"phase": "received", "counted": True})
        forecast = event(id="second", presentation={"phase": "announced", "counted": False},
                         schedule={"from": "2026-12-29T16:00:00+08:00", "through": "2026-12-30T16:00:00+08:00"})
        receipt = dict(forecast, status="confirmed", occurredOn="2026-12-30", presentation={
            "phase": "in_progress", "counted": True, "receipt": {
                "day": "2026-12-30", "observed": {"from": "2026-12-30T09:43:00+08:00",
                                                "through": "2026-12-30T10:00:00+08:00"}}})
        updated = {"events": [first, receipt]}
        feeds = [({"events": [first, forecast]}, '"initial"'), (updated, '"receipt"'),
                 (None, '"receipt"'), (updated, '"replay"')]
        green = calendar.calendar_marker("instance", "reset")
        yellow = calendar.calendar_marker("instance", "pending")
        # Only fake Calendar's transport. Keep the real feed planner, UID
        # migration, AppleScript arguments, on-disk retries and notification queue.
        writes = [green + "\tfirst-uid", yellow + "\tforecast-uid", "moved-uid",
                  calendar.CalendarSyncError("calendar_write_failed"), green + "\tmoved-uid"]
        with patch.object(monitor, "fetch_feed", side_effect=feeds), \
                patch.object(calendar, "ensure_color_calendars", return_value={
                    k: calendar.calendar_marker("instance", k) for k in calendar.CALENDAR_COLORS}), \
                patch.object(calendar, "run_apple_script", side_effect=writes) as execute:
            with patch.object(calendar, "plan_feed", partial(calendar.plan_feed, today=dt.date(2026, 12, 29))):
                self.assertEqual(monitor.run_check(self.config_path), 0)
            initial = self.state()["calendar"]["events"]
            self.assertEqual(initial["first"]["spec"]["start_date"], "2026-12-29")
            self.assertEqual(initial["second"]["spec"]["category"], "pending")
            self.assertEqual(initial["second"]["spec"]["start_date"], "2026-12-29")
            self.calls.clear()

            # The color transfer succeeded, then the date write failed.
            self.assertEqual(monitor.run_check(self.config_path), 2)
            failed = self.state()["calendar"]
            self.assertEqual(failed["events"]["second"]["uid"], "moved-uid")
            self.assertEqual(failed["events"]["second"]["calendar_uid"], green)
            self.assertEqual(list(failed["pending"]), ["second"])
            self.assertEqual(failed["pending"]["second"]["start_date"], "2026-12-30")
            self.assertEqual(self.calls[-1][0], "日历同步失败")

            # A 304 must finish the move without another copy. Replaying the
            # full feed must not emit another receipt or write either entry.
            self.assertEqual(monitor.run_check(self.config_path), 0)
            recovered = self.state()["calendar"]
            self.assertEqual(recovered["pending"], {})
            self.assertIsNone(recovered["last_error"])
            self.assertEqual(self.calls[-1][0], "日历同步已恢复")
            self.assertEqual(monitor.run_check(self.config_path), 0)
            self.assertEqual(self.state()["calendar"]["events"], recovered["events"])
            self.assertEqual(len(self.calls), 3)  # receipt, failure, recovery

        final = recovered["events"]
        self.assertEqual(set(final), {"first", "second"})
        self.assertEqual(final["first"], initial["first"])
        self.assertEqual(final["second"]["uid"], "moved-uid")
        self.assertEqual(final["second"]["spec"]["category"], "reset")
        self.assertEqual(final["second"]["spec"]["start_date"], "2026-12-30")
        self.assertIn("09:43", final["second"]["spec"]["notes"])
        create, announce, move, failed_write, retry = [call.args[0] for call in execute.call_args_list]
        self.assertEqual([create[2], announce[2]], [green, yellow])
        self.assertEqual(move[:5], ["transfer", "", green, yellow, "forecast-uid"])
        self.assertEqual(failed_write, retry)
        self.assertEqual((retry[0], retry[2], retry[-1]), ("upsert", green, "moved-uid"))
        self.assertEqual(retry[14], announce[14])  # same event URL marker
        self.assertNotEqual(retry[14], create[14])

        def interval(args):
            start = dt.date(*map(int, args[8:11]))
            end = dt.date(*map(int, args[11:14]))
            origin = dt.date(2026, 12, 29)
            return int((start - origin).total_seconds()), int((end - origin).total_seconds()) - 1

        self.assertEqual(interval(create), (0, 86399))
        self.assertEqual(interval(announce), (0, 86399))
        self.assertEqual(interval(retry), (86400, 172799))
        if Path("/usr/bin/osascript").exists():
            check_date_writes(self, [interval(announce) + interval(retry)])

    def test_forecast_to_receipt_retries_after_transfer_without_another_copy(self):
        self.config["calendar"]["color_by_type"] = True
        markers = {key: calendar.calendar_marker("instance", key) for key in calendar.CALENDAR_COLORS}
        state = monitor.prepare_state({"calendar": {
            "initialized": True, "calendar_uid": markers["reset"], "category_calendars": markers,
            "events": {"one": {"calendar_uid": markers["pending"], "uid": "old",
                               "spec": {"category": "pending", "notes": "forecast"}}},
            "pending": {"one": {"category": "reset", "notes": "confirmed"}}}})
        with patch.object(calendar, "transfer_event", return_value="moved") as transfer, \
                patch.object(calendar, "upsert_event", side_effect=[
                    calendar.CalendarSyncError("timeout"), (markers["reset"], "moved")]) as update:
            self.assertTrue(monitor.flush_calendar(self.config, state, self.state_path))
            state = self.state()
            self.assertEqual(state["calendar"]["events"]["one"]["uid"], "moved")
            self.assertFalse(monitor.flush_calendar(self.config, state, self.state_path))
        transfer.assert_called_once_with("instance", "one", markers["pending"], markers["reset"], "old")
        self.assertEqual(update.call_args.args[-2:], ("forecast", "moved"))
        self.assertEqual(update.call_args.kwargs["category"], "reset")
        self.assertEqual(state["calendar"]["pending"], {})

    def test_transfer_never_touches_an_unrelated_calendar(self):
        with patch.object(calendar, "run_apple_script") as script:
            with self.assertRaises(calendar.CalendarSyncError):
                calendar.transfer_event("instance", "event", "personal",
                                        calendar.calendar_marker("instance", "card"), "uid")
            script.assert_not_called()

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

#!/usr/bin/env python3
"""Plan and reconcile AIHot events in a dedicated macOS Calendar calendar."""

import datetime as dt
import hashlib
import subprocess
from urllib.parse import urlsplit, urlunsplit


CALENDAR_NAME = "Codex 重置"
PLAN_VERSION = 2

# Values are passed as argv, so API content is never evaluated as AppleScript.
APPLE_SCRIPT = r'''
on localDate(y, m, d)
    set value to current date
    set day of value to 1
    set year of value to (y as integer)
    set month of value to (m as integer)
    set day of value to (d as integer)
    set time of value to 0
    return value
end localDate

on replaceBlock(oldText, startMarker, endMarker, newBlock)
    if oldText is missing value then set oldText to ""
    if oldText does not contain startMarker then
        if oldText is "" then return newBlock
        return oldText & linefeed & newBlock
    end if
    set oldDelimiters to AppleScript's text item delimiters
    set AppleScript's text item delimiters to startMarker
    set beforeText to text item 1 of oldText
    set afterStart to text item 2 of oldText
    set AppleScript's text item delimiters to endMarker
    if afterStart does not contain endMarker then error "managed event marker is incomplete"
    set afterText to text items 2 thru -1 of afterStart as text
    set AppleScript's text item delimiters to oldDelimiters
    return beforeText & newBlock & afterText
end replaceBlock

on replaceNotes(oldText, previousText, newText, legacyStart, legacyEnd)
    if oldText is missing value then set oldText to ""
    if oldText contains legacyStart then return my replaceBlock(oldText, legacyStart, legacyEnd, newText)
    if oldText contains "【重置动态】" and oldText contains "【个人备注】" then return my replaceBlock(oldText, "【重置动态】", "【个人备注】", newText)
    if oldText is "" or oldText is newText then return newText
    if previousText is not "" and oldText starts with previousText then
        if (length of oldText) is (length of previousText) then return newText
        return newText & (text ((length of previousText) + 1) thru -1 of oldText)
    end if
    return newText & linefeed & linefeed & oldText
end replaceNotes

on run argv
    set actionName to item 1 of argv
    set calendarName to item 2 of argv
    set calendarMarker to item 3 of argv
    tell application "Calendar"
        set candidates to every calendar whose description is calendarMarker
        if (count candidates) > 1 then error "duplicate managed calendars"
        if (count candidates) is 0 then
            if actionName is not "ensure" then error "managed calendar is missing"
            set targetCalendar to make new calendar with properties {name:calendarName, description:calendarMarker}
            try
                set color of targetCalendar to {23387, 37522, 37008}
            end try
        else
            set targetCalendar to item 1 of candidates
        end if
        if writable of targetCalendar is false then error "managed calendar is not writable"
        -- Calendar 26 can fail to return calendarIdentifier via AppleScript.
        -- Our persistent marker identifies the calendar across retries.
        if actionName is "ensure" then return calendarMarker
        set startMarker to item 4 of argv
        set endMarker to item 5 of argv
        set eventTitle to item 6 of argv
        set eventNotes to item 7 of argv
        set eventURL to item 8 of argv
        set startValue to my localDate(item 9 of argv, item 10 of argv, item 11 of argv)
        -- Calendar's AppleScript all-day end date is displayed inclusively.
        -- Convert our exclusive end to the last second of the intended day.
        set endValue to (my localDate(item 12 of argv, item 13 of argv, item 14 of argv)) - 1
        set urlMarker to item 15 of argv
        set previousNotes to item 16 of argv
        set previousUID to item 17 of argv
        tell targetCalendar
            set matchingEvents to {}
            if previousUID is not "" then set matchingEvents to every event whose uid is previousUID
            if (count matchingEvents) is 0 then set matchingEvents to every event whose url contains urlMarker
            if (count matchingEvents) is 0 then
                -- Migrate events created by the previous notes-marker format.
                set matchingEvents to every event whose description contains startMarker
            end if
            if (count matchingEvents) > 1 then error "duplicate managed events"
            if (count matchingEvents) is 0 then
                set targetEvent to make new event with properties {summary:eventTitle, start date:startValue, end date:endValue, allday event:true, description:eventNotes, url:eventURL}
            else
                set targetEvent to item 1 of matchingEvents
                set oldNotes to description of targetEvent
                set description of targetEvent to my replaceNotes(oldNotes, previousNotes, eventNotes, startMarker, endMarker)
                set summary of targetEvent to eventTitle
                set start date of targetEvent to startValue
                set end date of targetEvent to endValue
                set allday event of targetEvent to true
            end if
            set url of targetEvent to eventURL
            return calendarMarker & tab & (uid of targetEvent)
        end tell
    end tell
end run
'''


class CalendarSyncError(RuntimeError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def local_day(value):
    value = str(value or "").strip()
    if not value:
        return None
    try:
        if len(value) == 10:
            return dt.date.fromisoformat(value)
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone().date() if parsed.tzinfo else parsed.date()
    except ValueError:
        return None


def beijing_day(value):
    """AIHot's history calendar groups timestamps by Beijing calendar day."""
    value = str(value or "").strip()
    if not value:
        return None
    try:
        if len(value) == 10:
            return dt.date.fromisoformat(value)
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.date()
        return parsed.astimezone(dt.timezone(dt.timedelta(hours=8))).date()
    except ValueError:
        return None


def window_days(value, day_parser=local_day):
    if not isinstance(value, dict):
        return None
    start = day_parser(value.get("from"))
    end = day_parser(value.get("through"))
    if not start and not end:
        return None
    start, end = start or end, end or start
    if end < start:
        return None
    return start, end


def source_link(event):
    posts = event.get("posts") if isinstance(event.get("posts"), list) else []
    posts = [post for post in posts if isinstance(post, dict)]

    def post_time(post):
        try:
            value = str(post.get("publishedAt") or "").strip()
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(dt.timezone.utc)
        except (ValueError, OverflowError):
            return dt.datetime.min.replace(tzinfo=dt.timezone.utc)

    latest = max(posts, key=post_time, default={})
    for url in (latest.get("url"), event.get("url")):
        value = str(url or "").strip()
        parsed = urlsplit(value)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return value
    return ""


def build_event_spec(event, previous=None, today=None, notification_notes=None):
    """Return a whole-day event, or None when no upcoming date is available."""
    if not isinstance(event, dict) or not isinstance(event.get("id"), str):
        return None
    status = event.get("status")
    if status not in ("announced", "confirmed"):
        raise ValueError("Unsupported reset event status")
    if event.get("type") not in ("direct_reset", "reset_credit"):
        raise ValueError("Unsupported reset event type")
    if event.get("estimate") is not None and not isinstance(event["estimate"], dict):
        raise ValueError("Invalid reset estimate")
    today = today or dt.datetime.now().astimezone().date()
    schedule = event.get("schedule") if isinstance(event.get("schedule"), dict) else {}
    estimate = event.get("estimate") if isinstance(event.get("estimate"), dict) else {}
    source_window = window_days(schedule)
    estimate_window = window_days(estimate)

    selected = None
    date_source = None
    if status == "confirmed" and previous is None:
        # An already-confirmed event may arrive without a prior announcement.
        # updatedAt is only a record date, never proof of the actual reset time.
        for field, source in (("occurredOn", "occurrence"),
                              ("confirmedAt", "confirmation_post"),
                              ("updatedAt", "record_update")):
            day = beijing_day(event.get(field))
            if day:
                selected, date_source = (day, day), source
                break
        if selected is None:
            return None
    if status == "announced":
        if source_window and source_window[1] >= today:
            selected, date_source = source_window, "source"
        elif estimate_window and estimate_window[1] >= today:
            selected, date_source = estimate_window, "estimate"
        elif previous is None:
            return None
    if selected is None and previous is not None:
        try:
            start = dt.date.fromisoformat(previous["start_date"])
            end = dt.date.fromisoformat(previous["end_date_exclusive"]) - dt.timedelta(days=1)
            selected = (start, end)
            date_source = previous.get("date_source", "estimate")
        except (KeyError, TypeError, ValueError):
            return None

    presentation = event.get("presentation") if isinstance(event.get("presentation"), dict) else {}
    presentation_status = presentation.get("status")
    if status == "confirmed":
        prefix = "已确认"
    elif presentation_status == "in_progress":
        prefix = "进行中"
    elif presentation_status in ("expired_unconfirmed", "likely_completed"):
        prefix = "推算"
    elif not source_window and not estimate_window:
        prefix = "日期待定"
    else:
        prefix = "待生效"
    label = "发重置卡" if event.get("type") == "reset_credit" else "额度重置"
    if prefix != "推算" and (date_source == "estimate" or (
        date_source == "source" and presentation.get("timeInferred") is True
    )):
        label += "（预计）"
    if date_source == "confirmation_post":
        label += "（确认日期）"
    elif date_source == "record_update":
        label += "（记录更新日期）"
    title = "Codex · {} · {}".format(prefix, label)
    previous = previous or {}
    url = source_link(event)
    return {
        "title": title,
        "notes": notification_notes if notification_notes is not None else str(previous.get("notes") or ""),
        "notes_format": "notification-v1",
        "url": url,
        "start_date": selected[0].isoformat(),
        "end_date_exclusive": (selected[1] + dt.timedelta(days=1)).isoformat(),
        "date_source": date_source,
        "event_status": status,
    }


def build_history_event_spec(event, history_start, history_end, notification_notes=None):
    """Build an explicitly requested history entry using AIHot's day grouping.

    A confirmation post's day is a fallback for display, not the time at which
    an individual account received the reset or card.
    """
    if not isinstance(event, dict) or history_end < history_start:
        return None
    if event.get("status") == "confirmed":
        occurrence = beijing_day(event.get("occurredOn"))
        confirmed = beijing_day(event.get("confirmedAt"))
        day = occurrence or confirmed
        selected = (day, day) if day else None
        date_source = "occurrence" if occurrence else "confirmation_post"
    elif event.get("status") == "announced":
        # The website places an inferred historical record on the beginning
        # of its estimated window, even when a deadline falls on the next day.
        selected = window_days(event.get("estimate"), beijing_day)
        date_source = "estimate"
        if selected is None:
            selected = window_days(event.get("schedule"), beijing_day)
            date_source = "source"
        if selected is not None:
            selected = (selected[0], selected[0])
    else:
        raise ValueError("Unsupported reset event status")
    if selected is None or selected[1] < history_start or selected[0] > history_end:
        return None
    previous = {
        "start_date": selected[0].isoformat(),
        "end_date_exclusive": (selected[1] + dt.timedelta(days=1)).isoformat(),
        "date_source": date_source,
    }
    return build_event_spec(event, previous=previous, today=history_end + dt.timedelta(days=1),
                            notification_notes=notification_notes)


def withdrawn_spec(previous):
    spec = dict(previous)
    parts = str(spec.get("title") or "").split(" · ", 2)
    label = parts[2] if len(parts) == 3 else "额度重置"
    spec["title"] = "Codex · 已撤回 · " + label
    if spec.get("event_status") != "withdrawn":
        spec["notes"] = "来源已撤回此动态。\n" + str(spec.get("notes") or "")
    spec["event_status"] = "withdrawn"
    return spec


def plan_feed(calendar_state, feed, today=None, notes_by_event=None, default_notes=None):
    entries = calendar_state.setdefault("events", {})
    pending = calendar_state.setdefault("pending", {})
    notes_by_event = notes_by_event or {}
    current_ids = set()
    for event in feed.get("events", []):
        event_id = event["id"]
        current_ids.add(event_id)
        entry = entries.get(event_id, {})
        previous = entry.get("spec") if isinstance(entry, dict) else None
        notes = notes_by_event.get(event_id)
        if notes is None and isinstance(previous, dict) and previous.get("notes_format") == "notification-v1":
            notes = previous.get("notes", "")
        if notes is None and default_notes is not None:
            notes = default_notes(event)
        spec = build_event_spec(event, previous=previous, today=today, notification_notes=notes)
        if spec is None:
            if previous is None:
                pending.pop(event_id, None)
        elif spec == previous:
            pending.pop(event_id, None)
        else:
            pending[event_id] = spec
    # A recent snapshot can drop an event as it ages out or is withdrawn.
    # Do not apply an obsolete pending change for an absent event.
    for event_id in set(pending) - current_ids:
        pending.pop(event_id, None)
    activities = feed.get("activities")
    if activities is not None and not isinstance(activities, list):
        raise ValueError("Invalid reset activities")
    for activity in activities or []:
        if not isinstance(activity, dict) or activity.get("action") != "withdraw" or not activity.get("statusChanged"):
            continue
        event_ids = activity.get("eventIds")
        if not isinstance(event_ids, list):
            continue
        for event_id in event_ids:
            if event_id in current_ids:
                continue
            entry = entries.get(event_id, {})
            previous = entry.get("spec") if isinstance(entry, dict) else None
            if previous:
                updated = withdrawn_spec(previous)
                if updated != previous:
                    pending[event_id] = updated
            else:
                pending.pop(event_id, None)
    calendar_state["initialized"] = True
    calendar_state["plan_version"] = PLAN_VERSION


def marker(instance_id, event_id):
    digest = hashlib.sha256((instance_id + "\0" + event_id).encode("utf-8")).hexdigest()
    return "AIHOT-EVENT-BEGIN-" + digest, "AIHOT-EVENT-END-" + digest


def event_url_with_marker(url, instance_id, event_id):
    digest = hashlib.sha256((instance_id + "\0" + event_id).encode("utf-8")).hexdigest()[:24]
    token = "aihot-codex-" + digest
    parsed = urlsplit(url or "https://aihot.news/resets")
    fragment = "&".join(part for part in (parsed.fragment, token) if part)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, fragment)), token


def run_apple_script(arguments):
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-"] + arguments,
            input=APPLE_SCRIPT, text=True, capture_output=True, timeout=30, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CalendarSyncError("timeout") from exc
    except OSError as exc:
        raise CalendarSyncError("automation_unavailable") from exc
    if result.returncode:
        error = result.stderr.lower()
        if "-1743" in error or "not authorized" in error or "not permitted" in error:
            reason = "automation_denied"
        elif "duplicate managed" in error:
            reason = "duplicate_managed_items"
        elif "not writable" in error:
            reason = "calendar_not_writable"
        elif "managed calendar is missing" in error:
            reason = "calendar_missing"
        else:
            reason = "calendar_write_failed"
        raise CalendarSyncError(reason)
    return result.stdout.strip()


def ensure_calendar(instance_id, name=CALENDAR_NAME):
    result = run_apple_script(["ensure", name, "AIHOT-CODEX-CALENDAR-" + instance_id])
    if not result:
        raise CalendarSyncError("calendar_identifier_missing")
    return result


def upsert_event(instance_id, event_id, spec, name=CALENDAR_NAME, previous_notes="", previous_uid=""):
    begin, end = marker(instance_id, event_id)
    event_url, url_marker = event_url_with_marker(spec.get("url", ""), instance_id, event_id)
    start_date = dt.date.fromisoformat(spec["start_date"])
    end_date = dt.date.fromisoformat(spec["end_date_exclusive"])
    arguments = ["upsert", name, "AIHOT-CODEX-CALENDAR-" + instance_id, begin, end,
                 spec["title"], spec["notes"], event_url]
    arguments.extend(str(value) for value in (start_date.year, start_date.month, start_date.day,
                                              end_date.year, end_date.month, end_date.day))
    arguments.append(url_marker)
    arguments.append(str(previous_notes or ""))
    arguments.append(str(previous_uid or ""))
    result = run_apple_script(arguments).split("\t")
    if len(result) != 2 or not all(result):
        raise CalendarSyncError("event_identifier_missing")
    return result[0], result[1]

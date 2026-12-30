#!/usr/bin/env python3
"""Plan and reconcile AIHot events in a dedicated macOS Calendar calendar."""

import datetime as dt
import hashlib
import subprocess
from urllib.parse import urlsplit, urlunsplit


CALENDAR_NAME = "Codex 重置"
PLAN_VERSION = 4
BEIJING = dt.timezone(dt.timedelta(hours=8))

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
        if actionName is "ensure" then
            if (count argv) is 6 then
                set name of targetCalendar to calendarName
                set color of targetCalendar to {(item 4 of argv as integer), (item 5 of argv as integer), (item 6 of argv as integer)}
            end if
            return calendarMarker
        end if
        if actionName is "transfer" then
            set oldMarker to item 4 of argv
            set oldUID to item 5 of argv
            set linkToken to item 6 of argv
            set oldCalendars to every calendar whose description is oldMarker
            if (count oldCalendars) is not 1 then error "managed calendar is missing"
            set originCalendar to item 1 of oldCalendars
            if writable of originCalendar is false then error "managed calendar is not writable"
            set originals to every event of originCalendar whose uid is oldUID
            set copiesFound to every event of targetCalendar whose url contains linkToken
            if (count originals) > 1 or (count copiesFound) > 1 then error "duplicate managed events"
            if (count originals) is 0 then
                -- The prior run may have finished the transfer before saving the UID.
                if (count copiesFound) is 1 then return uid of item 1 of copiesFound
                error "managed event is missing"
            end if
            set srcEvent to item 1 of originals
            set srcURL to url of srcEvent
            if srcURL is missing value or srcURL does not contain linkToken then error "managed event identity changed"
            if (recurrence of srcEvent) is not missing value or (count of attendees of srcEvent) > 0 or (allday event of srcEvent) is false then error "event has custom properties"
            if (count of display alarms of srcEvent) + (count of sound alarms of srcEvent) + (count of mail alarms of srcEvent) + (count of open file alarms of srcEvent) > 0 then error "event has alarms"
            set srcTitle to summary of srcEvent
            set srcNotes to description of srcEvent
            set srcStart to start date of srcEvent
            set srcEnd to end date of srcEvent
            set srcLocation to location of srcEvent
            if (count copiesFound) is 0 then
                tell targetCalendar
                    set newEvent to make new event with properties {summary:srcTitle, start date:srcStart, end date:srcEnd, allday event:true, description:srcNotes, url:srcURL}
                    if srcLocation is not missing value then set location of newEvent to srcLocation
                end tell
            end if
            set checkedCopies to every event of targetCalendar whose url contains linkToken
            if (count checkedCopies) is not 1 then error "destination could not be verified"
            set checkedCopy to item 1 of checkedCopies
            set newUID to uid of checkedCopy
            if newUID is missing value or newUID is "" then error "destination UID missing"
            repeat with e in {checkedCopy, srcEvent}
                if (url of e) is not srcURL or (summary of e) is not srcTitle or (description of e) is not srcNotes then error "text mismatch"
                if (start date of e) is not srcStart or (end date of e) is not srcEnd or (allday event of e) is false or (location of e) is not srcLocation then error "property mismatch"
            end repeat
            -- Calendar's native move can remove the source before a failed save.
            -- Only retire the source after reading back the verified copy.
            delete srcEvent
            if (count of (every event of originCalendar whose uid is oldUID)) is not 0 then error "source still present"
            return newUID
        end if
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
                -- Calendar saves each property separately. Extend the old interval
                -- first when moving past it, or EventKit rejects the new start.
                if startValue > (end date of targetEvent) then
                    set end date of targetEvent to endValue
                end if
                set start date of targetEvent to startValue
                if (end date of targetEvent) is not endValue then set end date of targetEvent to endValue
                set allday event of targetEvent to true
                if (start date of targetEvent) is not startValue or (end date of targetEvent) is not endValue then error "calendar date mismatch"
                set description of targetEvent to my replaceNotes(oldNotes, previousNotes, eventNotes, startMarker, endMarker)
                set summary of targetEvent to eventTitle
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
        return parsed.astimezone(BEIJING).date()
    except ValueError:
        return None


def window_days(value):
    if not isinstance(value, dict):
        return None
    start = beijing_day(value.get("from"))
    end = beijing_day(value.get("through"))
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

    p = event.get("presentation")
    p = p if isinstance(p, dict) else {}
    if p.get("status") == "in_progress" or p.get("phase") in ("in_progress", "mostly"):
        reference = p.get("reportedAt") or p.get("startedAt")
    else:
        reference = event.get("confirmedAt") or p.get("startedAt")
    target = post_time({"publishedAt": reference})
    latest = max(posts, key=post_time, default={})
    if target != dt.datetime.min.replace(tzinfo=dt.timezone.utc):
        latest = next((post for post in posts if post_time(post) == target), latest)
    for url in (latest.get("url"), event.get("url")):
        value = str(url or "").strip()
        parsed = urlsplit(value)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return value
    return ""


def evidence_day(event, presentation):
    """Use dated evidence, never a metadata edit or a verification timestamp."""
    receipt = presentation.get("receipt")
    receipt = receipt if isinstance(receipt, dict) else {}
    for value, source in (
        (event.get("occurredOn"), "occurrence"),
        (receipt.get("day"), "receipt"),
        (event.get("confirmedAt"), "confirmation_post"),
        (presentation.get("startedAt"), "rollout_start"),
    ):
        day = beijing_day(value)
        if day:
            return day, source
    # Some reviewed receipts have no known arrival day. AIHOT lists those
    # against the earliest message, which may predate verification by days.
    if event.get("status") == "confirmed" and event.get("confirmationBasis") == "receipt_review":
        days = (beijing_day(post.get("publishedAt")) for post in event.get("posts") or []
                if isinstance(post, dict))
        first = min(filter(None, days), default=None)
        if first:
            return first, "first_post"
    return None, None


def mark_category(event, presentation):
    """Match the website's counted, unspecified and pending calendar marks."""
    phase = presentation.get("phase")
    counted = presentation.get("counted")
    if not isinstance(counted, bool):
        counted = (phase in ("completed", "received", "mostly")
                   or (phase == "in_progress" and bool(presentation.get("startedAt")
                                                       or presentation.get("receipt"))))
    if not counted:
        return "pending"
    if presentation.get("formUnclear"):
        return "unspecified"
    return "card" if event["type"] == "reset_credit" else "reset"


MARK_TITLES = {
    "reset": "Codex · 已确认重置",
    "card": "Codex · 重置卡",
    "unspecified": "Codex · 已确认重置（方式未说明）",
    "pending": "Codex · 重置预告",
}


def beijing_time(value):
    if not value:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo:
            parsed = parsed.astimezone(BEIJING)
        return parsed.strftime("%Y-%m-%d %H:%M")
    except (ValueError, OverflowError):
        return ""


def web_notes(event, presentation, category, date_source, body):
    receipt = presentation.get("receipt")
    receipt = receipt if isinstance(receipt, dict) else {}
    lines = []
    if category == "pending":
        window = event.get("estimate" if date_source == "estimate" else "schedule") or {}
        times = [beijing_time(window.get(k)) for k in ("from", "through")]
        bounds = list(dict.fromkeys(filter(None, times)))
        def included(stamp):
            date = "{}月{}日".format(int(stamp[5:7]), int(stamp[8:10]))
            return (date in body or stamp[:10] in body) and stamp[11:] in body

        if bounds and not all(included(stamp) for stamp in bounds):
            suffix = {"deadline": " 前", "approximate": " 左右"}.get(window.get("precision"), "")
            lines.append("预计时间（北京时间）：" + " 至 ".join(bounds) + suffix)
    else:
        if category == "card":
            lines.append("重置卡需手动使用。")
        elif category == "unspecified":
            lines.append("来源未说明是自动重置还是发卡。")
        if date_source == "first_post":
            lines.append("按最早消息日期展示，到账日期未核实。")
        for label, value in (("开始下发", presentation.get("startedAt")),
                             ("来源确认", event.get("confirmedAt")),
                             ("核实时间", receipt.get("verifiedAt"))):
            stamp = beijing_time(value)
            if stamp:
                lines.append(label + "（北京时间）：" + stamp)
    # Preserve later reports without substituting them for the post that
    # established completion. The website lists these under the same round.
    selected_url = source_link(event)
    confirmed = beijing_time(event.get("confirmedAt"))
    for post in event.get("posts") or []:
        if not isinstance(post, dict) or not confirmed:
            continue
        url = str(post.get("url") or "")
        if (url.startswith(("https://", "http://")) and url != selected_url
                and beijing_time(post.get("publishedAt")) > confirmed):
            lines.append("后续原帖：" + url)
    if presentation.get("scopeKnown"):
        audience = presentation.get("audienceZh") or presentation.get("scopeLabel")
        if audience:
            lines.append("适用范围：" + audience)
    if presentation.get("exceptionsZh"):
        lines.append(presentation["exceptionsZh"])
    return "\n\n".join(filter(None, (body, "\n".join(lines))))


def build_event_spec(event, previous=None, today=None, notification_notes=None):
    """Plan a Beijing calendar entry, re-evaluating evidence on every update."""
    if not isinstance(event, dict) or not isinstance(event.get("id"), str):
        return None
    status = event.get("status")
    if status not in ("announced", "confirmed"):
        raise ValueError("Unsupported reset event status")
    if event.get("type") not in ("direct_reset", "reset_credit"):
        raise ValueError("Unsupported reset event type")
    if event.get("estimate") is not None and not isinstance(event["estimate"], dict):
        raise ValueError("Invalid reset estimate")
    today = today or dt.datetime.now(BEIJING).date()
    source_window = window_days(event.get("schedule"))
    estimate_window = window_days(event.get("estimate"))
    presentation = event.get("presentation") if isinstance(event.get("presentation"), dict) else {}
    phase = presentation.get("phase")
    day, date_source = evidence_day(event, presentation)
    selected = (day, day) if day else None
    if not day and status == "announced":
        if source_window and source_window[1] >= today:
            selected, date_source = source_window, "source"
        elif estimate_window and estimate_window[1] >= today:
            selected, date_source = estimate_window, "estimate"
    if selected is None:
        if not previous or previous.get("date_source") == "record_update":
            return None
        try:
            start = dt.date.fromisoformat(previous["start_date"])
            selected = (start, start)
            date_source = previous.get("date_source", "estimate")
        except (KeyError, TypeError, ValueError):
            return None

    if phase:
        category = mark_category(event, presentation)
        title = MARK_TITLES[category]
    else:
        title = legacy_title(event, presentation, date_source, day, source_window, estimate_window)
    previous = previous or {}
    body = notification_notes if notification_notes is not None else str(previous.get("notes") or "")
    spec = {
        "title": title,
        "notes": body,
        "notes_format": "notification-v1",
        "url": source_link(event),
        "start_date": selected[0].isoformat(),
        "end_date_exclusive": (selected[0] + dt.timedelta(days=1)).isoformat(),
        "date_source": date_source,
        "event_status": status,
    }
    if phase:
        spec.update(category=category, notes_format="website-v1")
        if notification_notes is not None or previous.get("notes_format") != "website-v1":
            spec["notes"] = web_notes(event, presentation, category, date_source, body)
    return spec


def legacy_title(event, presentation, date_source, day, source_window, estimate_window):
    """Older snapshots lack the website's phase field."""
    status = event.get("status")
    presentation_status = presentation.get("status")
    if (status == "confirmed"
            or (day and date_source in ("occurrence", "receipt", "confirmation_post"))):
        prefix = "已确认"
    elif date_source == "rollout_start" or presentation_status == "in_progress":
        prefix = "已启动" if date_source == "rollout_start" else "进行中"
    elif presentation_status in ("expired_unconfirmed", "likely_completed"):
        prefix = "推算"
    elif not source_window and not estimate_window:
        prefix = "日期待定"
    else:
        prefix = "待生效"
    if presentation.get("formUnclear") is True:
        label = "重置（方式未说明）"
    else:
        label = "发重置卡" if event.get("type") == "reset_credit" else "额度重置"
    round_id = presentation.get("roundId")
    if round_id and round_id != event["id"]:
        label += "（同轮补充）"
    if prefix != "推算" and (date_source == "estimate" or (
        date_source == "source" and presentation.get("timeInferred") is True
    )):
        label += "（预计）"
    if date_source == "confirmation_post":
        label += "（确认日期）"
    elif date_source == "receipt":
        label += "（部分到账）"
    elif date_source == "rollout_start" and prefix == "已确认":
        label += "（启动日期）"
    elif date_source == "first_post":
        label += "（最早消息日期）"
    return "Codex · {} · {}".format(prefix, label)


def build_history_event_spec(event, history_start, history_end, notification_notes=None):
    """Build an explicitly requested history entry using AIHot's day grouping.

    A confirmation post's day is a fallback for display, not the time at which
    an individual account received the reset or card.
    """
    if not isinstance(event, dict) or history_end < history_start:
        return None
    presentation = event.get("presentation")
    day, date_source = evidence_day(event, presentation if isinstance(presentation, dict) else {})
    if day:
        selected = (day, day)
    elif event.get("status") == "confirmed":
        return None
    elif event.get("status") == "announced":
        # The website places an inferred historical record on the beginning
        # of its estimated window, even when a deadline falls on the next day.
        selected = window_days(event.get("estimate"))
        date_source = "estimate"
        if selected is None:
            selected = window_days(event.get("schedule"))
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
    label = parts[-1] if len(parts) >= 2 else "额度重置"
    spec["title"] = "Codex · 已撤回 · " + label
    if spec.get("event_status") != "withdrawn":
        spec["notes"] = "来源已撤回此动态。\n" + str(spec.get("notes") or "")
    spec["event_status"] = "withdrawn"
    return spec


def combine_round(round_id, members):
    """A round owns a single UID. Keep later reports in its notes."""
    active = [(key, value) for key, value in members.items() if value["event_status"] != "withdrawn"]
    ranked = sorted(active or members.items(), key=lambda pair: (
        pair[1].get("category") == "pending", pair[1]["start_date"], pair[0] != round_id, pair[0]))
    result = dict(ranked[0][1])
    if result.get("category") == "unspecified":
        for _, member in ranked:
            if member.get("category") in ("reset", "card"):
                result["category"] = member["category"]
                result["title"] = MARK_TITLES[member["category"]]
                break
    sections = [result["notes"]]
    for _, member in ranked[1:]:
        sections.append("同轮补充 · {}\n{}".format(member["start_date"], member["notes"]))
    result["notes"] = "\n\n".join(filter(None, sections))
    result["members"] = members
    return result


def plan_feed(calendar_state, feed, today=None, notes_by_event=None, default_notes=None, existing_only=False):
    entries = calendar_state.setdefault("events", {})
    pending = calendar_state.setdefault("pending", {})
    notes_by_event = notes_by_event or {}
    history_start = beijing_day(feed.get("historyFrom"))
    groups = {}
    current_ids = set()
    owners = {}
    for key, entry in entries.items():
        for member in entry.get("spec", {}).get("members", {}):
            owners[member] = key
    for event in feed.get("events", []):
        event_id = event["id"]
        current_ids.add(event_id)
        if existing_only and event_id not in entries and event_id not in owners:
            continue
        p = event.get("presentation")
        p = p if isinstance(p, dict) else {}
        round_id = p.get("roundId") or owners.get(event_id) or event_id
        groups.setdefault(round_id, []).append(event)

    planned = {}
    for round_id, events in groups.items():
        # Reuse a previously created event even if the feed later supplies
        # a different round id. A partial snapshot must retain the other posts.
        owner = next((owners[e["id"]] for e in events if e["id"] in owners), round_id)
        if owner not in entries:
            owner = next((e["id"] for e in events if e["id"] in entries), owner)
        saved = entries.get(owner, {}).get("spec", {})
        members = dict(saved.get("members", {}))
        grouped = bool(members) or any(isinstance(e.get("presentation"), dict)
                                       and e["presentation"].get("roundId") for e in events)
        if grouped and not members and saved:
            members[owner] = saved
        for event in events:
            event_id = event["id"]
            previous = members.get(event_id) or entries.get(event_id, {}).get("spec")
            notes = notes_by_event.get(event_id)
            p = event.get("presentation")
            modern = isinstance(p, dict) and bool(p.get("phase"))
            if modern and default_notes:
                notes = default_notes(event)
            spec = build_event_spec(event, previous=previous, today=today, notification_notes=notes)
            if spec is None:
                continue
            if (history_start and not previous and owner not in pending
                    and dt.date.fromisoformat(spec["end_date_exclusive"]) <= history_start):
                continue
            if not modern and notes is None and default_notes and (
                not previous or previous.get("notes_format") != spec["notes_format"]
                or any(previous.get(key) != spec[key] for key in ("title", "url", "event_status"))
            ):
                spec["notes"] = default_notes(event)
            if grouped:
                members[event_id] = spec
                owners[event_id] = owner
            else:
                planned[owner] = spec
        if members:
            planned[owner] = combine_round(round_id, members)

    activities = feed.get("activities")
    if activities is not None and not isinstance(activities, list):
        raise ValueError("Invalid reset activities")
    for activity in activities or []:
        if not isinstance(activity, dict) or activity.get("action") != "withdraw" or not activity.get("statusChanged"):
            continue
        if not isinstance(activity.get("eventIds"), list):
            continue
        for event_id in activity["eventIds"]:
            if event_id in current_ids:
                continue
            owner = owners.get(event_id, event_id)
            previous = planned.get(owner) or entries.get(owner, {}).get("spec")
            if not previous:
                continue
            if "members" in previous:
                members = dict(previous["members"])
                if event_id in members:
                    members[event_id] = withdrawn_spec(members[event_id])
                    planned[owner] = combine_round(owner, members)
            else:
                planned[owner] = withdrawn_spec(previous)
    if existing_only and pending:
        raise ValueError("Finish pending calendar changes before repairing history")
    pending.clear()
    for key, spec in planned.items():
        if spec != entries.get(key, {}).get("spec") and (not existing_only or key in entries):
            pending[key] = spec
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


CALENDAR_COLORS = {
    "reset": ("Codex · 已确认重置", (52, 178, 104)),
    "card": ("Codex · 重置卡", (66, 143, 235)),
    "pending": ("Codex · 重置预告", (239, 182, 36)),
    "unspecified": ("Codex · 方式未说明", (143, 149, 158)),
}


def calendar_marker(instance_id, category="reset"):
    base = "AIHOT-CODEX-CALENDAR-" + instance_id
    return base if category == "reset" else base + "-" + category


def calendar_category(spec):
    if spec.get("event_status") == "withdrawn":
        return "unspecified"
    if spec.get("category") in CALENDAR_COLORS:
        return spec["category"]
    # Earlier local snapshots predate the category field.
    if spec.get("event_status") == "announced":
        return "pending"
    title = str(spec.get("title") or "")
    if "方式未说明" in title:
        return "unspecified"
    return "card" if "重置卡" in title else "reset"


def ensure_color_calendars(instance_id):
    calendars = {}
    for category, (name, rgb) in CALENDAR_COLORS.items():
        target = calendar_marker(instance_id, category)
        result = run_apple_script(["ensure", name, target] + [str(value * 257) for value in rgb])
        if result != target:
            raise CalendarSyncError("calendar_identifier_missing")
        calendars[category] = result
    return calendars


def transfer_event(instance_id, event_id, old_calendar, target_calendar, previous_uid):
    managed = {calendar_marker(instance_id, key) for key in CALENDAR_COLORS}
    if not previous_uid or old_calendar not in managed or target_calendar not in managed or old_calendar == target_calendar:
        raise CalendarSyncError("calendar_identifier_missing")
    _, token = event_url_with_marker("", instance_id, event_id)
    result = run_apple_script(["transfer", "", target_calendar, old_calendar, previous_uid, token])
    if not result:
        raise CalendarSyncError("event_identifier_missing")
    return result


def ensure_calendar(instance_id, name=CALENDAR_NAME):
    result = run_apple_script(["ensure", name, "AIHOT-CODEX-CALENDAR-" + instance_id])
    if not result:
        raise CalendarSyncError("calendar_identifier_missing")
    return result


def upsert_event(instance_id, event_id, spec, name=CALENDAR_NAME, previous_notes="", previous_uid="", category="reset"):
    begin, end = marker(instance_id, event_id)
    event_url, url_marker = event_url_with_marker(spec.get("url", ""), instance_id, event_id)
    start_date = dt.date.fromisoformat(spec["start_date"])
    end_date = dt.date.fromisoformat(spec["end_date_exclusive"])
    if end_date <= start_date:
        raise CalendarSyncError("calendar_write_failed")
    arguments = ["upsert", name, calendar_marker(instance_id, category), begin, end,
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

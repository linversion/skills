#!/usr/bin/env python3
"""Poll AIHot reset events and notify configured destinations."""

import argparse
import contextlib
import copy
import datetime as dt
import email.utils
import fcntl
import gzip
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from pathlib import Path


DEFAULT_TIMEOUT = 20
MIN_POLL_INTERVAL_SECONDS = 600
REMINDER_INTERVAL_SECONDS = 24 * 60 * 60
RATE_LIMIT_ALERT_SECONDS = 3 * 60 * 60
CHANNELS = ("macos", "feishu", "dingtalk", "wecom")
_calendar_module = None


class InvalidFeedError(ValueError):
    """The server responded but the feed cannot safely be processed."""


class RetiredAPIError(ValueError):
    """An AIHot endpoint known to have been retired is still configured."""


def is_aihot_url(value):
    try:
        return urllib.parse.urlsplit(str(value or "")).hostname in ("aihot.news", "aihot.virxact.com")
    except ValueError:
        return False


def is_retired_aihot_url(value):
    try:
        parsed = urllib.parse.urlsplit(str(value or ""))
    except ValueError:
        return False
    return (parsed.hostname in ("aihot.news", "aihot.virxact.com") and
            (parsed.path == "/api/public" or parsed.path.startswith("/api/public/")))


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def load_json(path, default=None):
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default


def atomic_write_json(path, payload, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(temporary_name, mode)
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


@contextlib.contextmanager
def state_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(str(directory / "monitor.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def log(level, message, **fields):
    record = {"time": utc_now(), "level": level, "message": message}
    record.update(fields)
    print(json.dumps(record, ensure_ascii=False, sort_keys=True), flush=True)


def fetch_feed(config, etag=None):
    if is_retired_aihot_url(config["url"]):
        raise RetiredAPIError("AIHot legacy API is retired")
    headers = {
        "User-Agent": config["user_agent"],
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    if etag:
        headers["If-None-Match"] = etag
    request = urllib.request.Request(
        config["url"],
        headers=headers,
        method="GET",
    )
    timeout = int(config.get("timeout_seconds", DEFAULT_TIMEOUT))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            content_encoding = response.headers.get("Content-Encoding", "").strip().lower()
            response_etag = response.headers.get("ETag")
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            try:
                return None, exc.headers.get("ETag") or etag
            finally:
                exc.close()
        raise
    try:
        if content_encoding == "gzip":
            raw = gzip.decompress(raw)
        elif content_encoding and content_encoding != "identity":
            raise InvalidFeedError("Unsupported API Content-Encoding")
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, EOFError, UnicodeError, json.JSONDecodeError, zlib.error) as exc:
        raise InvalidFeedError("API response could not be decoded") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
        raise InvalidFeedError("API response must contain an events array")
    if "schemaVersion" in payload and payload["schemaVersion"] != 1:
        raise InvalidFeedError("Unsupported API schema version")
    seen_ids = set()
    for event in payload["events"]:
        if not isinstance(event, dict) or not isinstance(event.get("id"), str) or not event["id"]:
            raise InvalidFeedError("Every event must contain a non-empty string id")
        if event["id"] in seen_ids:
            raise InvalidFeedError("Duplicate reset event id")
        seen_ids.add(event["id"])
        if not isinstance(event.get("status"), str) or not event["status"]:
            raise InvalidFeedError("Every event must contain a non-empty status")
        posts = event.get("posts")
        if posts is not None and (not isinstance(posts, list) or any(not isinstance(post, dict) for post in posts)):
            raise InvalidFeedError("Event posts must be an array of objects")
        if event.get("schedule") is not None and not isinstance(event["schedule"], dict):
            raise InvalidFeedError("Event schedule must be an object or null")
    return payload, response_etag


def retry_after_deadline(value):
    value = str(value or "").strip()
    if not value:
        return None
    now = dt.datetime.now(dt.timezone.utc)
    try:
        deadline = now + dt.timedelta(seconds=max(0, int(value)))
    except (ValueError, OverflowError):
        try:
            deadline = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=dt.timezone.utc)
        deadline = deadline.astimezone(dt.timezone.utc)
    return deadline.isoformat()


def parsed_utc_datetime(value):
    value = str(value or "").strip()
    if not value:
        return None
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


def post_key(post):
    url = str(post.get("url") or "").strip()
    match = re.match(r"https?://(?:www\.)?(?:x|twitter)\.com/[^?#]+/status/(\d+)(?:[/?#]|$)", url)
    if match:
        return "x:" + match[1]
    if url:
        return url.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    return str(post.get("id") or post.get("publishedAt") or "").strip()


def presentation_of(event):
    value = event.get("presentation")
    return value if isinstance(value, dict) else {}


def receipt_of(event):
    value = presentation_of(event).get("receipt")
    return value if isinstance(value, dict) else {}


def event_phase(event):
    presentation = presentation_of(event)
    if presentation.get("phase"):
        return presentation["phase"]
    if event.get("status") == "confirmed":
        return "received" if event.get("confirmationBasis") == "receipt_review" else "completed"
    legacy = presentation.get("status")
    if legacy in ("expired_unconfirmed", "likely_completed"):
        return "unverified"
    return "in_progress" if legacy == "in_progress" else "announced"


def normalized_time(value):
    parsed = parsed_utc_datetime(value)
    return parsed.isoformat() if parsed else str(value or "").strip()


def schedule_window(schedule):
    schedule = schedule if isinstance(schedule, dict) else {}
    return [normalized_time(schedule.get(field)) for field in ("from", "through")]


def observed_minutes(receipt):
    observed = receipt.get("observed")
    if not isinstance(observed, dict):
        return []
    times = [parsed_utc_datetime(observed.get(key)) for key in ("from", "through")]
    return list(dict.fromkeys(t.astimezone(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
                              for t in times if t))


def event_record(event):
    presentation = presentation_of(event)
    receipt = receipt_of(event)
    return {
        "title": str(event.get("title") or event.get("label") or "未命名动态"),
        "status": str(event.get("status") or ""),
        "updated_at": str(event.get("updatedAt") or event.get("createdAt") or ""),
        "post_keys": sorted(set(filter(None, map(post_key, event.get("posts") or [])))),
        "schedule_window": schedule_window(event.get("schedule")),
        "evidence": {
            "phase": event_phase(event),
            "started": bool(presentation.get("startedAt")),
            "receipt": bool(receipt),
            "observed": observed_minutes(receipt),
            "day": event.get("occurredOn") or receipt.get("day"),
            "form": "unspecified" if presentation.get("formUnclear") else event.get("type"),
        },
    }


def event_time(event):
    # An edit, translation or later verification of old evidence is not a
    # new rollout. Use dated evidence and posts, not updatedAt/verifiedAt.
    presentation = presentation_of(event)
    values = [event.get("occurredOn"), event.get("confirmedAt"), receipt_of(event).get("day"),
              presentation.get("startedAt"), presentation.get("reportedAt")]
    observed = receipt_of(event).get("observed")
    if isinstance(observed, dict):
        values.extend([observed.get("from"), observed.get("through")])
    values.extend(post.get("publishedAt") for post in event.get("posts") or [])
    times = [value for value in map(parsed_utc_datetime, values) if value]
    return max(times) if times else parsed_utc_datetime(event.get("createdAt"))


def in_notification_window(event, start):
    if not start:
        return True
    latest = event_time(event)
    if latest and latest >= start:
        return True
    if event_phase(event) == "announced" and not presentation_of(event).get("expired"):
        window = schedule_window(event.get("schedule"))
        if not any(window):
            window = schedule_window(event.get("estimate"))
        end = parsed_utc_datetime(window[1] or window[0])
        if end:
            return end >= start
    return False


def find_changes(events, previous_records, history_from=None, activities=None):
    start = parsed_utc_datetime(history_from)
    changes = []
    merged_records = dict(previous_records)
    for event in events:
        event_id = event["id"]
        current = event_record(event)
        previous = previous_records.get(event_id)
        kind = "new" if previous is None else None
        if isinstance(previous, dict):
            # Learn fields missing in older baselines silently. Normalize both
            # sides so the first migration cannot replay equivalent timestamps.
            known_posts = set(previous.get("post_keys", []))
            added = set(current["post_keys"]) - known_posts
            new_post = any(
                post_key(post) in added and (not start or (parsed_utc_datetime(post.get("publishedAt")) or start) >= start)
                for post in event.get("posts") or []
            )
            if (
                current["status"] != previous.get("status", "")
                or ("post_keys" in previous and new_post)
                or ("schedule_window" in previous and current["schedule_window"] !=
                    [normalized_time(value) for value in previous["schedule_window"]])
                or ("evidence" in previous and current["evidence"] != previous["evidence"])
            ):
                kind = "updated"
            current["post_keys"] = sorted(known_posts.union(current["post_keys"]))
        merged_records[event_id] = current
        if kind and in_notification_window(event, start):
            round_id = presentation_of(event).get("roundId")
            if kind == "new" and round_id and round_id != event_id:
                kind = "followup"
            changes.append({"kind": kind, "event": event, "previous": previous})
    # A disappearing event may simply have aged out. Only an explicit
    # withdrawal of a known, now absent event can cancel its pending alert.
    active_ids = {event["id"] for event in events}
    for activity in (activities if isinstance(activities, list) else []):
        if (not isinstance(activity, dict) or activity.get("action") != "withdraw"
                or not activity.get("statusChanged") or not isinstance(activity.get("eventIds"), list)):
            continue
        for event_id in activity["eventIds"]:
            if not isinstance(event_id, str) or event_id in active_ids:
                continue
            previous = merged_records.get(event_id)
            if not isinstance(previous, dict) or previous.get("status") == "withdrawn":
                continue
            merged_records[event_id] = dict(previous, status="withdrawn")
            event = {"id": event_id, "status": "withdrawn", "posts": [activity]}
            if in_notification_window(event, start):
                changes.append({"kind": "updated", "event": event, "previous": previous})
    earliest = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    changes.sort(key=lambda item: event_time(item["event"]) or earliest)
    return changes, merged_records


def normalize_language(language):
    return "en" if str(language or "zh").strip().lower() in ("en", "english") else "zh"


def evidence_title(event, language):
    """Keep the rollout stage separate from the coarse API status."""
    if event.get("status") == "withdrawn":
        return "Reset notice withdrawn" if language == "en" else "重置动态已撤回"
    p = presentation_of(event)
    phase = event_phase(event)
    receipt = receipt_of(event)
    if not (p.get("phase") or receipt or p.get("formUnclear") or event.get("confirmationBasis") or event.get("occurredOn")
            or p.get("startedAt") or p.get("status") in ("in_progress", "expired_unconfirmed", "likely_completed")):
        return ""
    english = language == "en"
    if p.get("formUnclear"):
        subject = "Reset (method unspecified)" if english else "重置（方式未说明）"
    elif event.get("type") == "reset_credit":
        subject = "Reset credit" if english else "重置卡"
    else:
        subject = "Codex reset" if english else "额度重置"
    if phase == "completed":
        state = "rollout complete" if english else "已完成"
        if not english and event.get("type") == "reset_credit" and not p.get("formUnclear"):
            state = "已发放"
    elif phase == "mostly":
        state = "mostly rolled out" if english else "大部分已下发"
    elif phase == "received" or receipt or event.get("occurredOn"):
        state = "confirmed for some accounts" if english else "已核实部分账户到账"
    elif phase == "in_progress":
        if p.get("startedAt"):
            state = "rollout started" if english else "已开始下发"
        else:
            state = "progress update, receipt unverified" if english else "进展更新，到账未核实"
    elif phase == "unverified" or p.get("expired"):
        state = "receipt unverified" if english else "到账未核实"
    elif phase == "announced":
        state = "announced" if english else "预告"
    else:
        return ""
    return subject + (" · " if english else "") + state


def evidence_line(event, language):
    p = presentation_of(event)
    receipt = receipt_of(event)
    phase = event_phase(event)
    english = language == "en"
    day = event.get("occurredOn") or receipt.get("day")
    times = observed_minutes(receipt)
    if times:
        value = times[0]
        if len(times) > 1:
            value += "–" + (times[-1][11:] if times[0][:10] == times[-1][:10] else times[-1])
        if receipt.get("automatic"):
            label = "AIHOT observation (Beijing): " if english else "AIHOT 实测到账（北京时间）："
        else:
            label = "Observed on some accounts (Beijing): " if english else "部分账户到账（北京时间）："
        return label + value
    if day:
        label = "Receipt date (Beijing): " if english else "到账日期（北京时间）："
        if phase == "mostly":
            label = "Partial receipt (Beijing): " if english else "部分账户到账（北京时间）："
        return label + str(day)
    if phase == "announced" and not p.get("expired") and not p.get("startedAt") and not receipt:
        schedule = event.get("schedule") or event.get("estimate")
        return schedule_text(schedule, language)
    return ""


def notification_post(event):
    p = presentation_of(event)
    if p.get("status") == "in_progress" or event_phase(event) in ("in_progress", "mostly"):
        reference = p.get("reportedAt") or p.get("startedAt")
    else:
        reference = event.get("confirmedAt") or p.get("startedAt")
    timestamp = parsed_utc_datetime(reference)
    if timestamp:
        for post in event.get("posts") or []:
            if parsed_utc_datetime(post.get("publishedAt")) == timestamp:
                return post
    return latest_post(event)


def display_event_title(event, language="zh"):
    title = evidence_title(event, language)
    if title:
        return title
    if normalize_language(language) == "zh":
        return str(event.get("title") or event.get("label") or "未命名动态")

    event_type = str(event.get("type") or "")
    status = str(event.get("status") or "")
    if event_type == "reset_credit":
        return "Banked reset granted" if status == "confirmed" else "Tibo announced a banked reset"
    if event_type == "direct_reset":
        return "Codex usage limits reset" if status == "confirmed" else "Tibo announced a Codex reset"

    english_title = str(event.get("englishTitle") or event.get("title_en") or "").strip()
    if english_title:
        return english_title
    return "{} update".format(event_type.replace("_", " ").title() or "Codex reset")


def status_text(status, language):
    if normalize_language(language) == "zh":
        return str(status or "")
    translations = {
        "announced": "announced",
        "confirmed": "confirmed",
    }
    return translations.get(str(status or ""), str(status or "unknown"))


def latest_post(event):
    posts = event.get("posts") or []
    if not posts:
        return {}
    return max(posts, key=lambda post: parsed_utc_datetime(post.get("publishedAt")) or
               dt.datetime.min.replace(tzinfo=dt.timezone.utc))


def event_source_url(event):
    for url in (notification_post(event).get("url"), event.get("url")):
        value = str(url or "").strip()
        try:
            parsed = urllib.parse.urlsplit(value)
        except ValueError:
            continue
        if parsed.scheme in ("https", "http") and parsed.hostname:
            return value
    return ""


def format_local_datetime(value):
    timestamp = str(value or "").strip()
    if not timestamp:
        return ""
    if timestamp.endswith(("Z", "z")):
        timestamp = timestamp[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(timestamp)
    except ValueError:
        return ""
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M")


def posted_line(post, language):
    posted_at = format_local_datetime(post.get("publishedAt"))
    if not posted_at:
        return ""
    return "Posted: {}".format(posted_at) if language == "en" else "发布时间：{}".format(posted_at)


def post_text(post, language):
    if normalize_language(language) == "en":
        value = post.get("originalText") or post.get("fullOriginalText") or ""
        if any("\u4e00" <= character <= "\u9fff" for character in str(value)):
            return ""
        return str(value).strip()
    return str(post.get("text") or "").strip()


def schedule_text(schedule, language):
    if not isinstance(schedule, dict):
        return ""
    if normalize_language(language) == "zh":
        label = str(schedule.get("label") or "").strip()
        if label:
            return label
        times = [str(schedule.get(k) or "").strip() for k in ("from", "through")]
        value = " 至 ".join(dict.fromkeys(filter(None, times)))
        return "预计时间：" + value if value else ""
    start = str(schedule.get("from") or "").strip()
    end = str(schedule.get("through") or "").strip()
    if not start and not end:
        return ""
    precision = str(schedule.get("precision") or "")
    if start and end and start != end:
        return "Expected window: {} to {}".format(start, end)
    label = "Approximate time" if precision == "approximate" else "Scheduled time"
    return "{}: {}".format(label, start or end)


def change_line(change, language="zh"):
    event = change["event"]
    english = normalize_language(language) == "en"
    kind = change["kind"]
    prefix = None if kind == "current" else (("New" if kind == "new" else "Updated") if english else ("新增" if kind == "new" else "更新"))
    if kind == "followup":
        prefix = "Follow-up" if english else "同轮补充"
    title = evidence_title(event, language)
    if title:
        return "[{}] {}".format(prefix, title) if prefix else title
    title = display_event_title(event, language)
    status = str(event.get("status") or "")
    previous = change.get("previous")
    previous_status = previous.get("status") if isinstance(previous, dict) else ""
    if change["kind"] == "updated" and previous_status and status and previous_status != status:
        status_label = "{} → {}".format(
            status_text(previous_status, language), status_text(status, language)
        )
    else:
        status_label = status_text(status, language)
    suffix = " [{}]".format(status_label) if status_label else ""
    return "[{}] {}{}".format(prefix, title, suffix) if prefix else "{}{}".format(title, suffix)


def build_messages(changes, language="zh"):
    language = normalize_language(language)
    lines = []
    for change in changes:
        line = change_line(change, language)
        detail = evidence_line(change["event"], language)
        lines.append(line + (" · " + detail if detail else ""))
    shown_event_count = min(len(lines), 4 if language == "en" else 5)
    shown = lines[-shown_event_count:]
    if changes:
        latest_event = changes[-1]["event"]
        post = notification_post(latest_event)
        excerpt = post_text(post, language)
        if excerpt:
            shown.append(excerpt[:180])
        posted = posted_line(post, language)
        if posted:
            shown.append(posted)
        post_url = event_source_url(latest_event)
        if post_url:
            label = "Source" if language == "en" else "来源"
            shown.append("{}: {}".format(label, post_url) if language == "en" else "{}：{}".format(label, post_url))
    if len(lines) > shown_event_count:
        remaining = len(lines) - shown_event_count
        if remaining:
            shown.append("{} more updates".format(remaining) if language == "en" else "另有 {} 条动态".format(remaining))
    local_body = "\n".join(shown)

    detailed = (
        ["AIHot detected {} Codex reset update(s):".format(len(changes))]
        if language == "en"
        else ["AIHot 检测到 {} 条 Codex 重置动态：".format(len(changes))]
    )
    for line, change in zip(lines[-10:], changes[-10:]):
        event = change["event"]
        detailed.append(line)
        post = notification_post(event)
        excerpt = post_text(post, language)
        if excerpt:
            detailed.append(excerpt)
        posted = posted_line(post, language)
        if posted:
            detailed.append(posted)
        url = event_source_url(event)
        if url:
            label = "Source" if language == "en" else "来源"
            detailed.append("{}: {}".format(label, url) if language == "en" else "{}：{}".format(label, url))
    if len(changes) > 10:
        remaining = len(changes) - 10
        detailed.append(
            "See AIHot for {} more updates.".format(remaining)
            if language == "en"
            else "其余 {} 条请查看 AIHot。".format(remaining)
        )
    return local_body, "\n".join(detailed)


def macos_notification(config, title, body, source_url=None):
    configured_path = str(config.get("notifier_app") or "").strip()
    app_path = Path(configured_path) if configured_path else Path(__file__).resolve().parent / "When will Tibo reset.app"
    executable = app_path / "Contents" / "MacOS" / "AIHotNotifier"
    if not executable.is_file():
        raise FileNotFoundError("Native notification helper is missing; reinstall the monitor")
    with tempfile.TemporaryDirectory(prefix="aihot-notify-") as temporary:
        status_path = Path(temporary) / "status.txt"
        try:
            subprocess.run(
                [
                    "/usr/bin/open",
                    "-n",
                    "-W",
                    str(app_path),
                    "--args",
                    title,
                    body,
                    str(status_path),
                    str(source_url or ""),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=60,
            )
        except subprocess.CalledProcessError as exc:
            status = status_path.read_text(encoding="utf-8").strip() if status_path.exists() else ""
            if status.startswith(("permission-not-granted", "authorization-error", "submission-error")):
                raise RuntimeError(status) from exc
            raise
        status = status_path.read_text(encoding="utf-8").strip() if status_path.exists() else ""
        if status != "submitted":
            raise RuntimeError(status or "native notifier exited without a delivery status")


def format_macos_title(title):
    heading = str(title or "").strip()
    if heading.lower().startswith("tibo:"):
        return heading
    return "Tibo: {}".format(heading) if heading else "Tibo"


def post_json(url, payload, timeout):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response_body = response.read().decode("utf-8", errors="replace")
        if response.status < 200 or response.status >= 300:
            raise RuntimeError("webhook returned HTTP {}".format(response.status))
    try:
        result = json.loads(response_body)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Invalid webhook acknowledgement") from exc
    if not isinstance(result, dict):
        raise RuntimeError("Invalid webhook acknowledgement")
    error_code = result.get("code", result.get("errcode", result.get("StatusCode")))
    if isinstance(error_code, bool) or error_code not in (0, "0"):
        raise RuntimeError("Webhook did not acknowledge the message")


def webhook_payload(config, channel, title, body):
    keyword = str(config.get("webhook_keywords", {}).get(channel) or "").strip()
    heading = str(title or "").strip()
    if keyword:
        heading = "{} · {}".format(keyword, heading) if heading else keyword
    parts = [heading] if heading else []
    if body:
        parts.append(str(body).strip())
    message = "\n".join(part for part in parts if part)
    if channel == "feishu":
        return {"msg_type": "text", "content": {"text": message}}
    return {"msgtype": "text", "text": {"content": message}}


def delivery_failure(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return {"reason": "http_error", "http_status": exc.code}
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return {"reason": "timeout"}
    if isinstance(exc, (urllib.error.URLError, ConnectionError)):
        return {"reason": "network_error"}
    if isinstance(exc, FileNotFoundError):
        return {"reason": "notifier_missing"}
    if isinstance(exc, RuntimeError):
        if str(exc).startswith("permission-not-granted"):
            return {"reason": "permission_denied"}
        if str(exc).startswith("authorization-error"):
            return {"reason": "authorization_error"}
    if isinstance(exc, subprocess.CalledProcessError):
        return {"reason": "notifier_failed"}
    return {"reason": "submission_failed"}


def notify(config, title, local_body, webhook_body, channels=None, webhook_title=None, macos_title=None, source_url=None):
    errors = []
    selected = set(channels or ("macos", "feishu", "dingtalk", "wecom"))
    notifications = config.get("notifications", {})
    if "macos" in selected and notifications.get("macos", True):
        try:
            macos_notification(config, format_macos_title(macos_title or title), local_body, source_url)
            log("info", "macOS notification submitted")
        except Exception as exc:
            detail = delivery_failure(exc)
            errors.append({"channel": "macos", **detail})
            log("error", "macOS notification failed", **detail)

    timeout = int(config.get("timeout_seconds", DEFAULT_TIMEOUT))
    webhooks = config.get("webhooks", {})
    for channel in ("feishu", "dingtalk", "wecom"):
        if channel not in selected:
            continue
        url = str(webhooks.get(channel) or "").strip()
        if not url:
            continue
        try:
            post_json(url, webhook_payload(config, channel, webhook_title or title, webhook_body), timeout)
            log("info", "webhook notification submitted", channel=channel)
        except Exception as exc:
            detail = delivery_failure(exc)
            errors.append({"channel": channel, **detail})
            log("error", "webhook notification failed", channel=channel, **detail)
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
    return errors


def enabled_channels(config):
    channels = []
    if config.get("notifications", {}).get("macos", True):
        channels.append("macos")
    webhooks = config.get("webhooks", {})
    channels.extend(channel for channel in CHANNELS[1:] if str(webhooks.get(channel) or "").strip())
    return channels


def prepare_state(state):
    if not isinstance(state, dict):
        raise ValueError("Invalid monitor state")
    health = state.setdefault("health", {})
    queue = state.setdefault("pending_notifications", [])
    if not isinstance(health, dict) or not isinstance(queue, list):
        raise ValueError("Invalid monitor health or notification queue")
    health.setdefault("last_delivery", {})
    return state


def enqueue_notification(state, kind, title, local_body, webhook_body, channels, **fields):
    if not channels:
        return
    entry = {
        "id": str(uuid.uuid4()),
        "kind": kind,
        "created_at": utc_now(),
        "title": title,
        "local_body": local_body,
        "webhook_body": webhook_body,
        "pending_channels": list(channels),
    }
    entry.update(fields)
    state["pending_notifications"].append(entry)


def flush_notifications(config, state, state_path):
    """Persist each channel's acknowledgement separately for at-least-once delivery."""
    available = set(enabled_channels(config))
    delivery = state["health"].setdefault("last_delivery", {})
    blocked_channels = set()
    for entry in list(state["pending_notifications"]):
        for channel in list(entry.get("pending_channels", [])):
            if channel in blocked_channels:
                continue
            if channel not in available:
                delivery[channel] = {"status": "disabled", "at": utc_now(), "kind": entry.get("kind")}
                blocked_channels.add(channel)
                atomic_write_json(state_path, state)
                continue
            try:
                errors = notify(
                    config,
                    entry["title"],
                    entry["local_body"],
                    entry["webhook_body"],
                    channels=[channel],
                    webhook_title=entry.get("webhook_title"),
                    macos_title=entry.get("macos_title"),
                    source_url=entry.get("source_url"),
                )
            except Exception as exc:
                log("error", "notification dispatch failed", channel=channel, error_type=type(exc).__name__)
                errors = [channel]
            status = "failed" if errors else "submitted"
            delivery[channel] = {"status": status, "at": utc_now(), "kind": entry.get("kind")}
            if errors and isinstance(errors[0], dict):
                delivery[channel].update({key: errors[0][key] for key in ("reason", "http_status") if key in errors[0]})
            if errors:
                blocked_channels.add(channel)
            if not errors:
                entry["pending_channels"].remove(channel)
                incident_owner = state.get("calendar", {}) if entry.get("kind") == "calendar_failure" else state["health"]
                incident = incident_owner.get("incident") if isinstance(incident_owner, dict) else None
                if entry.get("kind") in ("failure", "calendar_failure") and isinstance(incident, dict) and incident.get("id") == entry.get("incident_id"):
                    notified = incident.setdefault("notified_channels", [])
                    if channel not in notified:
                        notified.append(channel)
                    incident.setdefault("last_alert_queued_at", {})[channel] = utc_now()
            if not entry["pending_channels"]:
                state["pending_notifications"].remove(entry)
            atomic_write_json(state_path, state)
    return bool(state["pending_notifications"])


def classify_failure(exc):
    if isinstance(exc, RetiredAPIError):
        return {"kind": "retired_api", "at": utc_now()}
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 429:
            kind = "rate_limit"
        elif exc.code >= 500:
            kind = "server"
        else:
            kind = "http"
        return {"kind": kind, "http_status": exc.code, "at": utc_now()}
    if isinstance(exc, InvalidFeedError):
        return {"kind": "invalid_response", "at": utc_now()}
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError)):
        return {"kind": "network", "at": utc_now()}
    return {"kind": "monitor", "at": utc_now()}


def failure_description(error, language):
    english = normalize_language(language) == "en"
    code = error.get("http_status")
    if code:
        return "API returned HTTP {}".format(code) if english else "接口返回 HTTP {}".format(code)
    descriptions = {
        "retired_api": ("AIHot legacy API is retired; run manage.py install to migrate",
                        "AIHot 旧接口已停用，请运行 manage.py install 迁移"),
        "invalid_response": ("API response could not be read", "接口响应格式无法解析"),
        "network": ("Network request failed", "网络请求失败"),
        "monitor": ("Monitor could not complete the check", "监控未能完成检查"),
    }
    return descriptions.get(error.get("kind"), descriptions["monitor"])[0 if english else 1]


def queue_failure_alert(state, config):
    health = state["health"]
    incident = health.get("incident")
    error = health.get("last_error")
    if not isinstance(incident, dict) or not isinstance(error, dict):
        return
    kind = error.get("kind")
    if kind in ("network", "server") and health.get("consecutive_failures", 0) < 2:
        return
    now = dt.datetime.now(dt.timezone.utc)
    started = parsed_utc_datetime(incident.get("started_at"))
    if kind == "rate_limit" and (not started or (now - started).total_seconds() < RATE_LIMIT_ALERT_SECONDS):
        return

    last_queued = incident.setdefault("last_alert_queued_at", {})
    due_channels = []
    for channel in enabled_channels(config):
        pending = any(
            entry.get("kind") == "failure"
            and entry.get("incident_id") == incident["id"]
            and channel in entry.get("pending_channels", [])
            for entry in state["pending_notifications"]
        )
        last = parsed_utc_datetime(last_queued.get(channel))
        if not pending and (not last or (now - last).total_seconds() >= REMINDER_INTERVAL_SECONDS):
            due_channels.append(channel)
    if not due_channels:
        return

    language = normalize_language(config.get("language"))
    description = failure_description(error, language)
    last_success = format_local_datetime(state.get("last_checked_at"))
    if language == "en":
        title = "Monitor problem"
        body = "{}. Last successful check: {}. Check monitor status for details.".format(
            description, last_success or "none yet"
        )
    else:
        title = "监控异常"
        body = "{}。最近成功检查：{}。请查看监控状态。".format(description, last_success or "尚无")
    enqueue_notification(state, "failure", title, body, body, due_channels, incident_id=incident["id"])
    for channel in due_channels:
        last_queued[channel] = now.isoformat()


def record_failure(state, config, exc):
    health = state["health"]
    if not health.get("consecutive_failures") or not isinstance(health.get("incident"), dict):
        health["incident"] = {"id": str(uuid.uuid4()), "started_at": utc_now(), "notified_channels": []}
    health["consecutive_failures"] = int(health.get("consecutive_failures", 0)) + 1
    health["last_error"] = classify_failure(exc)
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (429, 503):
        deadline = retry_after_deadline(exc.headers.get("Retry-After") if exc.headers else None)
        if deadline:
            state["retry_after_until"] = deadline
    queue_failure_alert(state, config)
    log("error", "poll failed", **health["last_error"], consecutive_failures=health["consecutive_failures"])


def record_success(state, config):
    health = state["health"]
    incident = health.pop("incident", None)
    health["consecutive_failures"] = 0
    health["last_success_at"] = utc_now()
    state.pop("retry_after_until", None)
    if not isinstance(incident, dict):
        return
    incident_id = incident.get("id")
    state["pending_notifications"] = [
        entry for entry in state["pending_notifications"]
        if not (entry.get("kind") == "failure" and entry.get("incident_id") == incident_id)
    ]
    notified = incident.get("notified_channels", [])
    if normalize_language(config.get("language")) == "en":
        title = "Monitor recovered"
        body = "The API check succeeded and monitoring has resumed."
    else:
        title = "监控已恢复"
        body = "接口检查成功，监控已恢复。"
    enqueue_notification(state, "recovery", title, body, body, notified, incident_id=incident_id)


def event_message(changes, language):
    local_body, webhook_body = build_messages(changes, language)
    latest_event = changes[-1]["event"]
    heading = display_event_title(latest_event, language)
    if len(changes) > 1:
        heading = (
            "{} and {} other update(s)".format(heading, len(changes) - 1)
            if language == "en" else "{} 等 {} 条动态".format(heading, len(changes))
        )
    title = (
        "AIHot Codex reset update(s) ({})".format(len(changes))
        if language == "en" else "AIHot Codex 重置动态（{}）".format(len(changes))
    )
    if changes[-1]["kind"] == "followup":
        heading = ("Follow-up · " if language == "en" else "同轮补充 · ") + heading
    return dict(title=title, local_body=local_body, webhook_body=webhook_body,
                webhook_title=heading, macos_title=heading, source_url=event_source_url(latest_event))


def queue_event_changes(state, config, changes):
    language = normalize_language(config.get("language"))
    channels = enabled_channels(config)
    ids = {change["event"]["id"] for change in changes}
    # A newer confirmation or withdrawal supersedes a failed announcement.
    # Preserve the other events and acknowledgements of a combined message.
    for entry in list(state["pending_notifications"]):
        prior = entry.get("changes")
        if entry.get("kind") != "event" or not prior:
            continue
        remaining = [item for item in prior if item["event"]["id"] not in ids]
        if not remaining:
            state["pending_notifications"].remove(entry)
        elif len(remaining) != len(prior):
            entry.update(event_message(remaining, entry.get("language", language)), changes=remaining)
    if not channels:
        return
    # Only the displayed post is needed to rebuild an undelivered batch.
    compact = []
    for change in changes:
        event = change["event"]
        post = notification_post(event)
        summary = {key: event[key] for key in (
            "id", "title", "label", "status", "type", "confirmationBasis", "occurredOn",
            "presentation", "schedule", "estimate", "url", "englishTitle", "title_en"
        ) if key in event}
        if post:
            summary["posts"] = [{key: post[key] for key in (
                "text", "originalText", "fullOriginalText", "publishedAt", "url"
            ) if key in post}]
        prior = change.get("previous") or {}
        compact.append(dict(kind=change["kind"], event=summary, previous={"status": prior.get("status")}))
    enqueue_notification(state, "event", channels=channels, language=language,
                         changes=compact, **event_message(changes, language))


def load_calendar_module():
    global _calendar_module
    if _calendar_module is None:
        path = Path(__file__).resolve().with_name("calendar_sync.py")
        spec = importlib.util.spec_from_file_location("aihot_calendar_sync", path)
        if spec is None or spec.loader is None:
            raise RuntimeError("calendar module unavailable")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _calendar_module = module
    return _calendar_module


def calendar_state_for(config, state):
    settings = config.get("calendar", {})
    if not isinstance(settings, dict) or not settings.get("enabled"):
        return None
    instance_id = str(settings.get("instance_id") or "").strip()
    calendar = state.setdefault("calendar", {})
    if not isinstance(calendar, dict):
        raise ValueError("Invalid calendar state")
    if calendar.get("instance_id") and calendar["instance_id"] != instance_id:
        raise ValueError("Calendar instance does not match configuration")
    calendar.setdefault("instance_id", instance_id)
    calendar.setdefault("initialized", False)
    calendar.setdefault("events", {})
    calendar.setdefault("pending", {})
    if not instance_id or not isinstance(calendar["events"], dict) or not isinstance(calendar["pending"], dict):
        raise ValueError("Invalid calendar configuration")
    return calendar


def calendar_failure(state, config, reason):
    calendar = state["calendar"]
    calendar["consecutive_failures"] = int(calendar.get("consecutive_failures", 0)) + 1
    calendar["last_error"] = {"reason": reason, "at": utc_now()}
    incident = calendar.setdefault("incident", {"id": str(uuid.uuid4()), "notified_channels": []})
    last_queued = incident.setdefault("last_alert_queued_at", {})
    now = dt.datetime.now(dt.timezone.utc)
    due = []
    for channel in enabled_channels(config):
        pending = any(
            entry.get("kind") == "calendar_failure"
            and entry.get("incident_id") == incident["id"]
            and channel in entry.get("pending_channels", [])
            for entry in state["pending_notifications"]
        )
        last = parsed_utc_datetime(last_queued.get(channel))
        if not pending and (not last or (now - last).total_seconds() >= REMINDER_INTERVAL_SECONDS):
            due.append(channel)
    if normalize_language(config.get("language")) == "en":
        title = "Calendar sync failed"
        body = "The reset calendar could not be updated. Pending changes will be retried; check monitor status."
    else:
        title = "日历同步失败"
        body = "无法更新重置日历，待同步内容会继续重试；请查看监控状态。"
        if reason == "automation_denied":
            body += " 请在系统设置的“隐私与安全性 → 自动化”中允许访问日历。"
    enqueue_notification(state, "calendar_failure", title, body, body, due, incident_id=incident["id"])
    for channel in due:
        last_queued[channel] = now.isoformat()
    log("error", "calendar sync failed", reason=reason)


def calendar_recovered(state, config):
    calendar = state["calendar"]
    incident = calendar.pop("incident", None)
    calendar["consecutive_failures"] = 0
    calendar["last_error"] = None
    calendar["last_success_at"] = utc_now()
    if not isinstance(incident, dict):
        return
    incident_id = incident.get("id")
    state["pending_notifications"] = [
        entry for entry in state["pending_notifications"]
        if not (entry.get("kind") == "calendar_failure" and entry.get("incident_id") == incident_id)
    ]
    if normalize_language(config.get("language")) == "en":
        title, body = "Calendar sync recovered", "The reset calendar is up to date."
    else:
        title, body = "日历同步已恢复", "重置日历已更新。"
    enqueue_notification(state, "calendar_recovery", title, body, body,
                         incident.get("notified_channels", []), incident_id=incident_id)


def flush_calendar(config, state, state_path):
    settings = config.get("calendar", {})
    if not isinstance(settings, dict) or not settings.get("enabled"):
        return False
    try:
        calendar = calendar_state_for(config, state)
        module = load_calendar_module()
        instance_id = calendar["instance_id"]
        name = str(settings.get("name") or module.CALENDAR_NAME)
        if calendar.get("plan_error"):
            return True
        synced = False
        colored = settings.get("color_by_type", False)
        calendars = calendar.get("category_calendars", {})
        if colored:
            expected = {key: module.calendar_marker(instance_id, key) for key in module.CALENDAR_COLORS}
            if calendars != expected:
                calendars = module.ensure_color_calendars(instance_id)
                calendar["category_calendars"] = calendars
                calendar["calendar_uid"] = calendars["reset"]
                synced = True
            # Reconcile already-managed events even on 304. A pending change
            # takes precedence over the old spec when its category has changed.
            for event_id, entry in calendar["events"].items():
                target = calendars[module.calendar_category(entry["spec"])]
                if entry.get("calendar_uid", calendar["calendar_uid"]) != target:
                    calendar["pending"].setdefault(event_id, entry["spec"])
            if synced or calendar["pending"]:
                atomic_write_json(state_path, state)
        elif not calendar.get("calendar_uid"):
            calendar["calendar_uid"] = module.ensure_calendar(instance_id, name)
            synced = True
            atomic_write_json(state_path, state)
        for event_id in list(calendar["pending"]):
            event_spec = calendar["pending"][event_id]
            previous = calendar["events"].get(event_id, {})
            previous_spec = previous.get("spec", {})
            previous_notes = previous_spec.get("notes", "")
            previous_uid = previous.get("uid", "")
            origin = previous.get("calendar_uid", calendar["calendar_uid"])
            category = module.calendar_category(event_spec) if colored else "reset"
            target = calendars[category] if colored else calendar["calendar_uid"]
            if previous_uid and origin != target:
                previous_uid = module.transfer_event(instance_id, event_id, origin, target, previous_uid)
                # Persist the new identity before applying a changed title/date.
                previous.update(uid=previous_uid, calendar_uid=target)
                atomic_write_json(state_path, state)
            if previous_uid and previous_spec == event_spec:
                event_uid = previous_uid
            else:
                options = {"category": category} if colored else {}
                calendar_uid, event_uid = module.upsert_event(
                    instance_id, event_id, event_spec, name, previous_notes, previous_uid, **options)
                if colored and calendar_uid != target:
                    raise module.CalendarSyncError("calendar_identifier_missing")
            calendar["events"][event_id] = {"uid": event_uid, "spec": event_spec}
            if colored:
                calendar["events"][event_id]["calendar_uid"] = target
            del calendar["pending"][event_id]
            synced = True
            atomic_write_json(state_path, state)
        if calendar.get("initialized") and (synced or calendar.get("last_error") or not calendar.get("last_success_at")):
            calendar_recovered(state, config)
            atomic_write_json(state_path, state)
        return False
    except Exception as exc:
        if not isinstance(state.get("calendar"), dict):
            state["calendar"] = {}
        reason = getattr(exc, "reason", "calendar_sync_failed")
        allowed_reasons = {"timeout", "automation_unavailable", "automation_denied", "duplicate_managed_items",
                           "calendar_not_writable", "calendar_missing", "calendar_write_failed", "calendar_identifier_missing",
                           "event_identifier_missing"}
        calendar_failure(state, config, reason if reason in allowed_reasons else "calendar_sync_failed")
        atomic_write_json(state_path, state)
        return True


def flush_pending(config, state, state_path):
    calendar_failed = flush_calendar(config, state, state_path)
    notification_pending = flush_notifications(config, state, state_path)
    return calendar_failed or notification_pending


def run_check(config_path):
    config = load_json(config_path)
    if not isinstance(config, dict):
        raise ValueError("Missing or invalid config: {}".format(config_path))
    state_path = config_path.parent / "state.json"
    with state_lock(config_path.parent):
        state = prepare_state(load_json(state_path, default={}))
        return run_locked_check(config, state, state_path)


def run_locked_check(config, state, state_path):
    previous_records = state.get("events", {})
    if not isinstance(previous_records, dict):
        raise ValueError("Invalid event baseline")

    retry_after = parsed_utc_datetime(state.get("retry_after_until"))
    now = dt.datetime.now(dt.timezone.utc)
    if retry_after and retry_after > now:
        queue_failure_alert(state, config)
        atomic_write_json(state_path, state)
        log("info", "poll deferred until Retry-After expires", retry_after_until=retry_after.isoformat())
        return 2 if flush_pending(config, state, state_path) else 0

    # Reject retired endpoints locally before recording a network attempt, so
    # migration to a working URL is not delayed by a request that never ran.
    if is_retired_aihot_url(config.get("url")):
        record_failure(state, config, RetiredAPIError("AIHot legacy API is retired"))
        atomic_write_json(state_path, state)
        flush_pending(config, state, state_path)
        return 1

    # Preserve the AIHot rate limit across switches to unrelated custom URLs.
    # Include legacy fields so an existing installation retains its prior limit.
    last_checked = (parsed_utc_datetime(state.get("last_checked_at"))
                    if is_aihot_url(state.get("etag_url")) else None)
    last_attempt_url = state.get("last_attempt_url", state.get("etag_url"))
    last_attempt = (parsed_utc_datetime(state["health"].get("last_attempt_at"))
                    if is_aihot_url(last_attempt_url) else None)
    last_aihot_attempt = parsed_utc_datetime(state.get("last_aihot_attempt_at"))
    last_history_attempt = parsed_utc_datetime(state.get("last_history_attempt_at"))
    last_request = max((value for value in (last_checked, last_attempt, last_aihot_attempt,
                                            last_history_attempt) if value), default=None)

    if is_aihot_url(config.get("url")):
        if last_request:
            next_allowed = last_request + dt.timedelta(seconds=MIN_POLL_INTERVAL_SECONDS)
            if next_allowed > now:
                queue_failure_alert(state, config)
                atomic_write_json(state_path, state)
                log("info", "poll skipped before minimum interval", next_poll_at=next_allowed.isoformat())
                return 2 if flush_pending(config, state, state_path) else 0

    request_etag = state.get("etag") if state.get("etag_url") == config.get("url") and state.get("initialized") else None
    settings = config.get("calendar", {})
    calendar_enabled = isinstance(settings, dict) and settings.get("enabled")
    calendar = state.get("calendar", {})
    if calendar_enabled and (not isinstance(calendar, dict) or not calendar.get("initialized") or calendar.get("plan_error")
                             or calendar.get("plan_version", 0) < load_calendar_module().PLAN_VERSION):
        request_etag = None
    attempt_at = utc_now()
    if is_aihot_url(config.get("url")):
        state["last_aihot_attempt_at"] = attempt_at
    elif last_request:
        state["last_aihot_attempt_at"] = last_request.isoformat()
    state["health"]["last_attempt_at"] = attempt_at
    state["last_attempt_url"] = config.get("url")
    state.pop("retry_after_until", None)
    atomic_write_json(state_path, state)
    try:
        feed, response_etag = fetch_feed(config, request_etag)
        initialized = bool(state.get("initialized"))
        if feed is None:
            if not initialized or not request_etag:
                raise InvalidFeedError("Received 304 without an initialized baseline")
            changes = []
            merged_records = previous_records
        else:
            changes, merged_records = find_changes(
                feed["events"], previous_records, feed.get("historyFrom"), feed.get("activities")
            )
            if initialized and changes:
                queue_event_changes(state, config, changes)
    except Exception as exc:
        try:
            record_failure(state, config, exc)
        finally:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
        atomic_write_json(state_path, state)
        flush_pending(config, state, state_path)
        return 1

    if feed is not None and calendar_enabled:
        try:
            draft = copy.deepcopy(calendar_state_for(config, state))
            language = normalize_language(config.get("language"))
            messages = {change["event"]["id"]: build_messages([change], language)[0] for change in changes}

            def current_message(event):
                return build_messages([{"kind": "current", "event": event, "previous": None}], language)[0]

            load_calendar_module().plan_feed(draft, feed, notes_by_event=messages, default_notes=current_message)
            draft.pop("plan_error", None)
            state["calendar"] = draft
        except Exception:
            if not isinstance(state.get("calendar"), dict):
                state["calendar"] = {}
            state["calendar"]["plan_error"] = True
            calendar_failure(state, config, "calendar_plan_failed")

    record_success(state, config)
    state.update({
        "schema_version": 1,
        "initialized": True,
        "initialized_at": state.get("initialized_at", utc_now()),
        "last_checked_at": state["health"]["last_success_at"],
        "etag": response_etag,
        "etag_url": config["url"],
        "events": merged_records,
    })
    if feed is not None:
        state["feed_checked_at"] = feed.get("checkedAt")
    # Commit the baseline and its pending messages together before any delivery.
    atomic_write_json(state_path, state)
    if feed is None:
        log("info", "not modified", event_count=len(previous_records))
    elif not initialized:
        log("info", "baseline initialized", event_count=len(feed["events"]))
    elif changes:
        log("info", "changes detected", change_count=len(changes))
    else:
        log("info", "no changes", event_count=len(feed["events"]))
    return 2 if flush_pending(config, state, state_path) else 0


def test_notification(config_path, channels=None):
    config = load_json(config_path)
    if not isinstance(config, dict):
        raise ValueError("Missing or invalid config: {}".format(config_path))
    if normalize_language(config.get("language")) == "en":
        title = "AIHot Monitor Test"
        text = "This is a test notification from the AIHot Codex reset monitor."
    else:
        title = "AIHot 监控测试"
        text = "这是一条来自 AIHot Codex 重置动态监控的测试通知。"
    selected = set(channels or enabled_channels(config))
    available = set(enabled_channels(config))
    state_path = config_path.parent / "state.json"
    with state_lock(config_path.parent):
        state = prepare_state(load_json(state_path, default={}))
        delivery = state["health"].setdefault("last_delivery", {})
        failed = False
        for channel in CHANNELS:
            if channel not in selected:
                continue
            if channel not in available:
                delivery[channel] = {"status": "disabled", "at": utc_now(), "kind": "test"}
                failed = True
                log("error", "test notification channel is disabled", channel=channel)
            else:
                errors = notify(config, title, text, text, channels=[channel], macos_title=title)
                delivery[channel] = {"status": "failed" if errors else "submitted", "at": utc_now(), "kind": "test"}
                if errors and isinstance(errors[0], dict):
                    delivery[channel].update({key: errors[0][key] for key in ("reason", "http_status") if key in errors[0]})
                failed = failed or bool(errors)
            atomic_write_json(state_path, state)
    return 2 if failed else 0


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--test-notification", action="store_true")
    parser.add_argument(
        "--channel",
        action="append",
        choices=("macos", "feishu", "dingtalk", "wecom"),
        help="limit a test notification to one or more channels",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv or sys.argv[1:])
    try:
        if args.test_notification:
            return test_notification(args.config.expanduser().resolve(), channels=args.channel)
        return run_check(args.config.expanduser().resolve())
    except urllib.error.HTTPError as exc:
        log("error", "HTTP request failed", status=exc.code, error=str(exc))
    except urllib.error.URLError as exc:
        log("error", "network request failed", error=str(exc.reason))
    except Exception as exc:
        log("error", "monitor failed", error=str(exc))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

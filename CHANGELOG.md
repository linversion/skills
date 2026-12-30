# Changelog

## 0.5.1 - 2026-12-30

I opened Mac Calendar this morning and thought Codex had reset twice on December 29. 😂

One entry was a reset and the other was a heads-up. When the first accounts got their quota back on the 30th, the yellow heads-up turned green but stayed on the 29th.

When will Tibo reset v0.5.1 fixes that. Each day now shows one reset. Once you update the monitor on your Mac, the next sync will move the entry for you. No need to delete anything.

## 0.5.0 - 2026-12-29

Why did a September reset credit show up on my December calendar?

AIHOT edited the record in December, and the monitor used the edit date as the credit date. I fixed that and updated both the calendar and the alerts in When will Tibo reset v0.5.0.

You can now turn on four colors in Mac Calendar.

- 🟢 Green for confirmed resets
- 🔵 Blue for reset credits you can use manually
- 🟡 Yellow for upcoming resets
- ⚪ Gray for confirmed resets when the method is still unclear

An announcement changes color when confirmed. A window from 4 p.m. on the 29th to 4 p.m. on the 30th appears just once, on the 29th. Open the event to see the full window.

Alerts distinguish receipt on some accounts, a mostly complete rollout, and completion. An observation by AIHOT only tells you what happened on the account it checked.

Already installed? Run `npx skills update when-will-tibo-reset`, then ask your agent to upgrade the installed Codex reset monitor, keep your settings, and enable four calendar colors. Color coding is optional and off by default.

## 0.4.1 - 2026-12-23

### Fixes

- Synchronize confirmed reset events that have no prior calendar announcement when a usable date is available. Distinguish occurrence, confirmation, and record update dates.
- Replan the current feed once after upgrading calendar synchronization so previously skipped events can be picked up when still present in the feed.

## 0.4.0 - 2026-12-02

### Features

- Optionally synchronize upcoming reset announcements with specified or estimated dates to a dedicated macOS calendar, preserving user-added notes when events change.
- Report monitor health, send failure and recovery alerts, and retry pending notifications and calendar updates.
- Open the matching source post when a new macOS notification is clicked.

### Fixes

- Migrate AIHot polling to the current v1 recent endpoint, preserving history, respecting request intervals and retry deadlines, and keeping custom endpoints unless explicitly changed.
- Avoid notifications for metadata-only changes, retain configured notifier paths and runtime symlinks, and select the latest source correctly across time zones.
- Report calendar permission failures and incomplete initial checks without falsely claiming that the API baseline failed or installation succeeded.

### Documentation and tests

- Expand first-time setup guidance and the evaluation suite to 17 scenarios covering installation, monitoring, notifications, and calendar synchronization.

## 0.3.0 - 2026-09-23

### Features

- Add the `When will Tibo reset` skill for hourly AIHot Codex reset monitoring, native macOS notifications, and optional Feishu, DingTalk, or WeCom webhooks.
- Bundle a universal macOS notification helper so users do not need Xcode or Command Line Tools.

### Documentation

- Organize skills into Productivity and Engineering categories; make the English README the default and add a Chinese version with language switching and screenshots.

## 0.2.0 - 2026-09-19

### Features

- Publish release-skills as an official skill (universal release workflow: version bump, bilingual changelogs, tagging, push)

## 0.1.0 - 2026-09-19

### Features

- Add image-score skill: structured AI image scoring across 5 dimensions and 17 criteria
- Add app-reviews skill: app-store review scraper (Google Play **and** iOS App Store) with a local dashboard — multi-app storage and switching, T1/T2/T3 market tiers, per-country iOS storefront scraping (500/country), language-pool detection, time/star/region/search filters, CSV and plain-text export, offline (`file://`) mode
- Repo layout compatible with the `npx skills add linversion/skills` installer

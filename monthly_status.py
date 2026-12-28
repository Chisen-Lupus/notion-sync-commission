"""Pass only aggregate counts from a successful sync to the monthly commit job."""

from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path


BEIJING = timezone(timedelta(hours=8))
STATUS_FILE = Path("sync-status.json")
COUNTS = ("pages", "images", "uploaded", "removed")


def beijing_time(timestamp):
    dt = datetime.fromisoformat(timestamp)
    if dt.tzinfo is None:
        raise ValueError("Expected a timezone-aware sync timestamp")
    return dt.astimezone(BEIJING)


def next_due(previous):
    # Compare local dates so small changes in the daily run time don't shift the schedule.
    year = previous.year + (previous.month == 12)
    month = previous.month % 12 + 1
    day = min(previous.day, monthrange(year, month)[1])
    return date(year, month, day)


def is_due(sync_date):
    if STATUS_FILE.is_symlink():
        raise ValueError("Refusing to follow a symlink for sync-status.json")
    if not STATUS_FILE.exists():
        return True
    previous = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    return sync_date >= next_due(beijing_time(previous["last_sync"]).date())


def report_success(*, pages, images, uploaded, removed):
    output = os.getenv("GITHUB_OUTPUT")
    if not output or os.getenv("GITHUB_ACTIONS") != "true":
        return
    now = datetime.now(BEIJING)
    try:
        due = is_due(now.date())
    except (OSError, ValueError, KeyError, TypeError):
        # An invalid repository file must not prevent the OneDrive index from being saved.
        print("::warning::Cannot read sync-status.json. Skipping the monthly commit.")
        return
    if not due:
        print("Monthly sync status is not due yet.")
        return
    summary = dict(last_sync=now.isoformat(timespec="seconds"), pages=pages, images=images,
                   uploaded=uploaded, removed=removed)
    with open(output, "a", encoding="utf-8") as stream:
        print("monthly_status=" + json.dumps(summary), file=stream)


def write_status(summary):
    # Recheck against the latest main, including on reruns of an older workflow.
    timestamp = beijing_time(summary["last_sync"])
    if not is_due(timestamp.date()):
        print("Skipping duplicate or stale monthly status.")
        return
    if set(summary) != {"last_sync", *COUNTS} or any(
        type(summary[key]) is not int or summary[key] < 0 for key in COUNTS
    ):
        raise ValueError("Unexpected monthly sync statistics")
    status = {"last_sync": timestamp.isoformat(timespec="seconds")}
    status.update({key: summary[key] for key in COUNTS})
    status["status"] = "success"
    STATUS_FILE.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    write_status(json.loads(os.environ["MONTHLY_STATUS"]))

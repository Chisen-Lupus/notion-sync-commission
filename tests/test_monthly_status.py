from datetime import date
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import monthly_status


class MonthlyStatusTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.status = root / "sync-status.json"
        self.output = root / "step-output"
        self.enterContext(patch.object(monthly_status, "STATUS_FILE", self.status))
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(self.output),
        }, clear=True))
        self.summary = dict(last_sync="2026-12-02T08:30:00+08:00", pages=352,
                            images=829, uploaded=0, removed=0)

    def test_first_success_commits_counts_even_when_nothing_changed(self):
        monthly_status.report_success(pages=352, images=829, uploaded=0, removed=0)
        name, value = self.output.read_text().strip().split("=", 1)
        self.assertEqual(name, "monthly_status")
        self.assertFalse(self.status.exists())
        monthly_status.write_status(json.loads(value))
        status = json.loads(self.status.read_text())
        self.assertEqual(status, {**json.loads(value), "status": "success"})
        monthly_status.report_success(pages=353, images=831, uploaded=2, removed=0)
        self.assertEqual(len(self.output.read_text().splitlines()), 1)

    def test_rerun_or_older_job_does_not_replace_latest_month(self):
        monthly_status.write_status(self.summary)
        first = self.status.read_bytes()
        for date in ("2026-12-31T23:59:59+08:00", "2026-11-30T08:00:00+08:00"):
            monthly_status.write_status(dict(self.summary, last_sync=date, uploaded=7))
            self.assertEqual(self.status.read_bytes(), first)

    def test_one_month_means_same_local_date_next_month_not_just_a_new_month(self):
        monthly_status.write_status(dict(self.summary, last_sync="2026-12-29T08:13:12+08:00"))
        self.assertFalse(monthly_status.is_due(date(2027, 1, 1)))
        self.assertFalse(monthly_status.is_due(date(2027, 1, 28)))
        self.assertTrue(monthly_status.is_due(date(2027, 1, 29)))
        # Midnight on January 29 in Beijing.
        monthly_status.write_status(dict(self.summary, last_sync="2027-01-28T16:00:00+00:00"))
        status = json.loads(self.status.read_text())
        self.assertEqual(status["last_sync"], "2027-01-29T00:00:00+08:00")
        self.assertFalse(monthly_status.is_due(date(2027, 2, 27)))
        self.assertTrue(monthly_status.is_due(date(2027, 2, 28)))

    def test_short_months_and_retry_after_missed_date(self):
        for previous, due in (("2027-01-31", "2027-02-28"), ("2028-01-31", "2028-02-29"),
                              ("2027-05-31", "2027-06-30"), ("2027-04-30", "2027-05-30")):
            self.assertEqual(monthly_status.next_due(date.fromisoformat(previous)), date.fromisoformat(due))
        monthly_status.write_status(self.summary)
        self.assertTrue(monthly_status.is_due(date(2027, 1, 4)))
        monthly_status.write_status(dict(self.summary, last_sync="2027-01-04T08:30:00+08:00"))
        self.assertFalse(monthly_status.is_due(date(2027, 2, 2)))

    def test_invalid_data_and_unexpected_fields_are_never_published(self):
        for extra in ({"filename": "private"}, {"uploaded": "private"}, {"pages": -1},
                      {"removed": True}, {"last_sync": "2027-01-01"}):
            with self.assertRaises(ValueError):
                monthly_status.write_status({**self.summary, **extra})
        self.assertFalse(self.status.exists())

    def test_local_runs_do_not_emit_a_commit_request(self):
        os.environ.pop("GITHUB_ACTIONS")
        monthly_status.report_success(pages=1, images=2, uploaded=0, removed=0)
        self.assertFalse(self.output.exists())

    def test_existing_malformed_file_is_preserved(self):
        self.status.write_text("unrelated content")
        with patch("builtins.print") as warning:
            monthly_status.report_success(pages=1, images=2, uploaded=0, removed=0)
        self.assertIn("::warning::", warning.call_args.args[0])
        self.assertFalse(self.output.exists())
        with self.assertRaises(ValueError):
            monthly_status.write_status(self.summary)
        self.assertEqual(self.status.read_text(), "unrelated content")

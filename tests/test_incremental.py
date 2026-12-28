import importlib.util
import io
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from notion_index import INDEX_NAME, PageIndex
from sync import collect_images, sync


spec = importlib.util.spec_from_file_location(
    "notion_utils", Path(__file__).resolve().parents[1] / "notion-query/notion/utils.py"
)
utils = importlib.util.module_from_spec(spec)
spec.loader.exec_module(utils)


def page(n, edited="2025-01-01T00:00:00Z"):
    return {"id": str(n), "last_edited_time": edited, "properties": {
        "Name": {"title": [{"plain_text": f"Page{n}"}]},
        "Date": {"date": {"start": "2025-01-01"}},
    }}


def block(n):
    return {"type": "image", "id": str(n), "last_edited_time": "2025-01-01T00:00:00Z",
            "image": {"file": {"url": f"https://example.invalid/{n}.png?sig=secret"}}}


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(sys.modules, {"notion": utils}))
        self.enterContext(patch.multiple("settings", name_property="Name", date_property="Date",
                                        page_filters={}, block_filters={"type": "image"}))
        self.out = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))
        self.query = Mock()
        self.query.get_blocks.side_effect = lambda page_id, filters: [block(page_id)]
        self.drive = Mock()
        self.data = None
        self.drive.upload.side_effect = self.upload
        self.drive.download_file.side_effect = lambda item, dest: dest.write(self.data)

    def upload(self, name, stream, old):
        self.assertEqual(name, INDEX_NAME)
        self.data = stream.read()

    def scan(self, pages, database="db", save=False):
        self.query.reset_mock()
        self.query.get_pages.return_value = pages
        index = PageIndex(database)
        if self.data is not None:
            index.load(self.drive, {INDEX_NAME: {"file": {}, "size": len(self.data)}})
        images = collect_images(self.query, database, index, {})
        if save:
            index.save(self.drive)
        return images

    def test_only_new_and_edited_pages_fetched_while_removed_page_becomes_obsolete(self):
        pages = [page(n) for n in range(352)]
        first = self.scan(pages, save=True)
        self.assertEqual(self.query.get_blocks.call_count, 352)
        pages = pages[1:] + [page(352)]
        pages[10]["last_edited_time"] = "2025-02-01T00:00:00Z"
        second = self.scan(pages, save=True)
        self.assertEqual([c.kwargs["page_id"] for c in self.query.get_blocks.call_args_list], ["11", "352"])
        self.assertEqual(len(second), 352)
        self.assertEqual(len(json.loads(self.data)["pages"]), 352)
        files = {key: {"file": {"mimeType": "image/png"}, "lastModifiedDateTime": "2025-03-01T00:00:00Z"}
                 for key in first}
        self.assertEqual(sync(self.drive, files, second, False, io.StringIO()), 0)
        self.assertIn("351 unchanged, 1 new, 0 updates, 1 obsolete", self.out.getvalue())
        self.drive.delete.assert_not_called()

    def test_title_change_and_filter_change_invalidate_matching_entries(self):
        pages = [page(1), page(2)]
        self.scan(pages, save=True)
        pages[0]["properties"]["Name"]["title"][0]["plain_text"] = "Renamed"
        images = self.scan(pages, save=True)
        self.assertIn("2025_01_01_renamed_01.png", images)
        self.assertEqual(self.query.get_blocks.call_count, 1)
        with patch("settings.page_filters", {"Status": "Done"}):
            self.scan(pages)
        self.assertEqual(self.query.get_blocks.call_count, 2)
        self.scan(pages, database="different")
        self.assertEqual(self.query.get_blocks.call_count, 2)

    def test_recent_edits_and_missing_timestamps_are_rechecked(self):
        recent = datetime.now(timezone.utc).replace(second=0, microsecond=0).isoformat()
        pages = [page(1, recent), page(2, None), page(3)]
        self.scan(pages, save=True)
        self.scan(pages)
        self.assertEqual(self.query.get_blocks.call_count, 2)

    def test_reordered_blocks_replace_same_named_images_even_if_block_timestamp_is_old(self):
        self.query.get_blocks.side_effect = [[block(1), block(2)], [block(2), block(1)]]
        first = self.scan([page(1)], save=True)
        second = self.scan([page(1, "2025-02-01T00:00:00Z")])
        files = {key: {"file": {}, "lastModifiedDateTime": "2025-03-01T00:00:00Z"} for key in first}
        sync(self.drive, files, second, False, io.StringIO())
        self.assertIn("0 unchanged, 0 new, 2 updates", self.out.getvalue())

    def test_truncated_or_unrelated_index_cannot_cause_deletions_or_be_overwritten(self):
        for body in (b'{"partial":', b'{"other": 42}'):
            self.data = body
            self.assertEqual(len(self.scan([page(1), page(2)], save=True)), 2)
            self.assertEqual(self.query.get_blocks.call_count, 2)
            self.assertEqual(self.data, body)
        self.drive.upload.assert_not_called()

    def test_failed_index_download_preserves_existing_file(self):
        self.data = b"existing"
        self.drive.download_file.side_effect = RuntimeError("private")
        self.scan([page(1)], save=True)
        self.assertNotIn("private", self.out.getvalue())
        self.drive.upload.assert_not_called()

    def test_corrupt_cached_image_list_is_rebuilt(self):
        self.scan([page(1), page(2)], save=True)
        doc = json.loads(self.data)
        next(iter(doc["pages"].values()))["images"] = []
        self.data = json.dumps(doc).encode()
        self.assertEqual(len(self.scan([page(1), page(2)], save=True)), 2)
        self.assertEqual(self.query.get_blocks.call_count, 2)
        self.assertEqual(self.drive.upload.call_count, 2)

    def test_empty_current_selection_or_changed_page_stops_before_cache_write(self):
        self.scan([page(1)], save=True)
        self.drive.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "No Notion images"):
            self.scan([], save=True)
        self.query.get_blocks.side_effect = None
        self.query.get_blocks.return_value = []
        with self.assertRaisesRegex(RuntimeError, "has no images"):
            self.scan([page(1, "2025-02-01T00:00:00Z")], save=True)
        self.drive.upload.assert_not_called()

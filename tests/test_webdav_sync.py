import io
import os
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch

import requests
from dateutil import parser
from urllib3.response import HTTPResponse
from webdav3.client import Client


SCRIPT = Path(__file__).resolve().parents[1] / "action-webdav.py"
IMAGE = "2026_01_01_test_01.png"


def remote_image(name, modified="2026-01-01T00:00:00Z"):
    return {"name": name, "content_type": "image/png", "modified": modified}


class WebDAVSyncTests(unittest.TestCase):
    def setUp(self):
        self.notion = Mock()
        self.notion.get_page_title.return_value = "test"
        self.image_url = "https://example.invalid/image.png?signature=private"
        self.notion.get_image_urls.return_value = [self.image_url]
        self.notion.get_url_extensions.return_value = ["png"]
        self.notion.get_block_times.return_value = [parser.parse("2026-01-02T00:00:00Z")]
        self.query = Mock()
        self.query.get_pages.return_value = [{"properties": {"Date": {"date": {"start": "2026-01-01"}}}}]
        self.query.get_blocks.return_value = [{"type": "image"}]
        self.requests = []
        self.downloads = 0
        self.get_status = 200
        self.put_status = 204
        self.delete_status = 405
        self.log_status = {"GET": 200, "PUT": 204}
        self.log_requests = []
        self.broken_streams = 0
        self.uploaded_log = None
        self.output = io.StringIO()

    def request(self, method, url, data=None, **kwargs):
        # Exercise the real WebDAV client, intercepting HTTP before it leaves the test.
        response = requests.Response()
        response.url = url
        response._content_consumed = True
        response._content = b"private response body: quota"
        if url == self.image_url:
            self.downloads += 1
            response.status_code = self.get_status
            if self.get_status == 200:
                response._content = b"new image"
        elif url.endswith(".log"):
            self.log_requests.append(method)
            response.status_code = self.log_status[method]
            if method == "GET" and self.broken_streams:
                self.broken_streams -= 1
                response.status_code = 200
                response.iter_content = self.broken_log
            elif method == "PUT":
                self.uploaded_log = data.read()
        else:
            self.requests.append((method, url.rsplit("/", 1)[-1], data.read() if data else None))
            response.status_code = self.delete_status if method == "DELETE" else self.put_status
        return response

    def broken_log(self, chunk_size):
        yield b"partial content"
        raise requests.exceptions.ChunkedEncodingError("private")

    def run_sync(self, images):
        modules = {
            "notion": self.notion,
            "notion_client": Mock(Query=Mock(return_value=self.query)),
            "settings": Mock(date_property="Date", webdav_outdir="/images/", webdav_logname="test.log"),
        }
        with (
            patch.dict(sys.modules, modules),
            patch.object(sys, "path", sys.path.copy()),
            patch.dict(os.environ, {"WEBDAV_HOSTNAME": "https://dav.example.invalid"}, clear=True),
            patch.object(Client, "list", side_effect=[images]),
            patch("requests.Session.request", side_effect=self.request),
            patch("sys.stdout", self.output),
            self.assertLogs(level="INFO"),
        ):
            return runpy.run_path(str(SCRIPT), run_name="__main__")

    def test_overwrite_without_delete(self):
        self.run_sync([remote_image(IMAGE)])
        self.assertEqual(self.requests, [("PUT", IMAGE, b"new image")])

    def test_new_image_uploaded_before_removing_obsolete_image(self):
        self.delete_status = 204
        self.run_sync([remote_image("old-name.png"), {"name": "other.txt", "content_type": "text/plain"}])
        self.assertEqual(self.requests, [
            ("PUT", IMAGE, b"new image"),
            ("DELETE", "old-name.png", None),
        ])
        self.assertIn("removed 1", self.output.getvalue())

    def test_unchanged_image_and_unsupported_cleanup(self):
        self.run_sync([remote_image(IMAGE, "2026-01-03T00:00:00Z"), remote_image("obsolete.png")])
        self.assertEqual(self.downloads, 0)
        self.assertEqual(self.requests, [("DELETE", "obsolete.png", None)])
        self.assertIn("405", self.output.getvalue())
        self.assertIn("removed 0", self.output.getvalue())

    def test_failed_download_preserves_remote_images(self):
        self.get_status = 403
        with self.assertRaisesRegex(SystemExit, "cleanup was skipped"):
            self.run_sync([remote_image(IMAGE), remote_image("obsolete.png")])
        self.assertEqual(self.requests, [])
        self.assertIn("Notion file GET (HTTP 403)", self.output.getvalue())
        self.assertIn("1 downloads, 0 uploads", self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())

    def test_failed_put_preserves_old_name_and_fails_job(self):
        self.put_status = 405
        with self.assertRaisesRegex(SystemExit, "cleanup was skipped"):
            self.run_sync([remote_image("old-name.png")])
        self.assertEqual(self.requests, [("PUT", IMAGE, b"new image")])
        self.assertIn("PUT (HTTP 405)", self.output.getvalue())

    def test_image_and_log_put_failures_are_visible_without_private_data(self):
        self.put_status = 403
        self.log_status["PUT"] = 507
        with self.assertRaises(SystemExit):
            self.run_sync([remote_image(IMAGE)])
        output = self.output.getvalue()
        self.assertIn("Image 1 update WebDAV PUT (HTTP 403)", output)
        self.assertIn("Server response mentions quota", output)
        self.assertIn("Log WebDAV PUT (HTTP 507)", output)
        self.assertIn("0 downloads, 1 uploads", output)
        for secret in (IMAGE, "private", "dav.example.invalid", "signature"):
            self.assertNotIn(secret, output)

    def test_unreadable_log_is_not_overwritten(self):
        self.log_status["GET"] = 503
        self.run_sync([])
        self.assertEqual(self.log_requests, ["GET"])
        self.assertIn("Log WebDAV GET (HTTP 503)", self.output.getvalue())

    def test_missing_log_is_created(self):
        self.log_status["GET"] = 404
        self.run_sync([])
        self.assertEqual(self.log_requests, ["GET", "PUT"])

    @patch("time.sleep")
    def test_broken_log_stream_restarts_from_scratch(self, sleep):
        self.broken_streams = 1
        self.run_sync([])
        self.assertEqual(self.log_requests, ["GET", "GET", "PUT"])
        self.assertTrue(self.uploaded_log.startswith(b"private response body"))
        self.assertNotIn(b"partial content", self.uploaded_log)
        sleep.assert_called_once_with(1)

    @patch("time.sleep")
    def test_repeatedly_broken_log_never_replaces_original(self, sleep):
        self.broken_streams = 3
        self.run_sync([])
        self.assertEqual(self.log_requests, ["GET"] * 3)
        self.assertIn("Log WebDAV GET (ChunkedEncodingError)", self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())
        self.assertEqual(sleep.call_count, 2)

    @patch("time.sleep")
    def test_later_404_cannot_promote_a_partial_log(self, sleep):
        self.broken_streams = 1
        self.log_status["GET"] = 404
        self.run_sync([])
        self.assertEqual(self.log_requests, ["GET", "GET"])

    def test_failed_listing_stops_all_writes(self):
        with self.assertRaisesRegex(SystemExit, "Cannot list"):
            self.run_sync(requests.Timeout("private"))
        self.assertIn("PROPFIND (Timeout)", self.output.getvalue())
        self.assertEqual(self.downloads, 0)
        self.assertEqual(self.log_requests, [])

    def test_transient_put_retries_with_complete_file(self):
        client = self.run_sync([])["client"]
        client.session.trust_env = False
        bodies = []

        def respond(conn, method, url, body=None, **kwargs):
            self.assertEqual(method, "PUT")
            bodies.append(body.read())
            return HTTPResponse(status=503 if len(bodies) == 1 else 204, body=io.BytesIO())

        with patch("urllib3.connectionpool.HTTPConnectionPool._make_request", side_effect=respond):
            client.upload_sync(remote_path="/images/test", local_path=str(SCRIPT))
        self.assertEqual(bodies, [SCRIPT.read_bytes()] * 2)


if __name__ == "__main__":
    unittest.main()

from datetime import datetime, timezone
import io
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
from urllib3.response import HTTPResponse

from onedrive import DRIVE, OneDrive
from sync import Image, sync


def reply(status=200, data=None, body=b"", **headers):
    return Mock(status_code=status, headers=headers, content=body, json=Mock(return_value=data))


def remote(name, mime="image/png"):
    return {"id": name, "name": name, "file": {"mimeType": mime},
            "lastModifiedDateTime": "2026-01-01T00:00:00Z", "eTag": "v1", "size": 3}


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.auth = Mock()
        self.auth.bearer.return_value = "Bearer private"
        self.drive = OneDrive(self.auth, "/My files/委托 #1/")
        self.request = self.enterContext(patch.object(self.drive.session, "request"))
        self.folder = reply(data={"id": "parent", "folder": {}})

    def test_all_pages_and_encoded_folder(self):
        responses = [self.folder]
        for n in range(0, 811, 200):
            page = {"value": [remote(f"{i}.png") for i in range(n, min(n+200, 811))]}
            if n < 800:
                page["@odata.nextLink"] = DRIVE + f"items/parent/children?$skiptoken={n}%2B"
            responses.append(reply(data=page))
        self.request.side_effect = responses
        files = self.drive.list_files()
        self.assertEqual(len(files), 811)
        self.assertIn("810.png", files)
        self.assertIn("My%20files/%E5%A7%94%E6%89%98%20%231", self.request.call_args_list[0].args[1])
        self.assertTrue(self.request.call_args.args[1].endswith("600%2B"))

    def test_never_send_token_to_untrusted_nextlink(self):
        self.request.side_effect = [self.folder, reply(data={
            "value": [], "@odata.nextLink": "https://graph.microsoft.com.evil.invalid/v1.0/next"
        })]
        with self.assertRaisesRegex(RuntimeError, "Unexpected Graph"):
            self.drive.list_files()
        self.assertEqual(self.request.call_count, 2)

    def test_unlicensed_tenant_has_actionable_hint_without_private_details(self):
        self.request.return_value = reply(400, {"error": {
            "code": "BadRequest", "message": "Tenant does not have a SPO license.",
            "innerError": {"message": "private filename"},
        }})
        with self.assertRaisesRegex(RuntimeError, "folder lookup.*HTTP 400.*SPO.*consumers.*--login") as ctx:
            self.drive.list_files()
        self.assertNotIn("private", str(ctx.exception))
        self.assertNotIn("My%20files", str(ctx.exception))
        self.request.assert_called_once()

    def test_failed_next_page_is_identified_without_exposing_response(self):
        self.request.side_effect = [self.folder, reply(data={
            "value": [], "@odata.nextLink": DRIVE + "items/parent/children?$skiptoken=private",
        }), reply(400, {"error": {"code": "private", "message": "https://files.invalid/private"}})]
        with self.assertRaisesRegex(RuntimeError, "folder listing page 2.*HTTP 400") as ctx:
            self.drive.list_files()
        self.assertNotIn("private", str(ctx.exception))

    def test_non_json_graph_failure_still_reports_status(self):
        response = reply(502)
        response.json.side_effect = ValueError("private")
        self.request.return_value = response
        with self.assertRaisesRegex(RuntimeError, "folder lookup.*HTTP 502") as ctx:
            self.drive.list_files()
        self.assertNotIn("private", str(ctx.exception))

    def test_access_token_expiry_replays_upload_from_start(self):
        bodies = []
        def put(method, url, data, **kwargs):
            bodies.append(data.read())
            return reply(401) if len(bodies) == 1 else reply(data={"id": "confirmed", "size": 3})
        self.request.side_effect = put
        with tempfile.TemporaryFile() as f:
            f.write(b"abc")
            f.seek(0)
            self.drive.upload("a.png", f, remote("a.png"))
        self.assertEqual(bodies, [b"abc", b"abc"])
        self.auth.bearer.assert_called_with(force=True)
        self.assertEqual(self.request.call_args.args, ("PUT", DRIVE + "items/a.png/content"))

    def test_large_upload_uses_separate_signed_url_without_bearer(self):
        self.drive.parent = DRIVE + "items/parent"
        url = "https://upload.example.invalid/file?signature=private"
        self.request.side_effect = [
            reply(data={"uploadUrl": url}), reply(202), reply(201, {"id": "new", "size": 5})
        ]
        with patch("onedrive.DIRECT_LIMIT", 3), patch("onedrive.CHUNK_SIZE", 3), tempfile.TemporaryFile() as f:
            f.write(b"abcde")
            f.seek(0)
            self.drive.upload("a #.png", f)
        start, first, last = self.request.call_args_list
        self.assertTrue(start.args[1].endswith("items/parent:/a%20%23.png:/createUploadSession"))
        self.assertEqual(first.kwargs["headers"], {"Content-Range": "bytes 0-2/5"})
        self.assertEqual(last.kwargs["headers"], {"Content-Range": "bytes 3-4/5"})
        self.assertEqual(last.kwargs["data"], b"de")

    def test_302_log_download_has_no_graph_token(self):
        self.request.side_effect = [reply(302, Location="https://download.example.invalid/file"),
                                    reply(body=b"old")]
        target = io.BytesIO()
        self.drive.download_file(remote("log"), target)
        self.assertEqual(target.getvalue(), b"old")
        self.assertNotIn("headers", self.request.call_args.kwargs)

    def test_unchanged_remote_version_required_for_delete(self):
        self.request.return_value = reply(412)
        with self.assertRaisesRegex(RuntimeError, "HTTP 412"):
            self.drive.delete(remote("old.png"))
        self.assertEqual(self.request.call_args.kwargs["headers"]["If-Match"], "v1")

    def test_interrupted_log_download_does_not_append_partial_data(self):
        self.request.side_effect = [requests.exceptions.ChunkedEncodingError(), reply(body=b"old")]
        target = io.BytesIO()
        self.drive.download_file(remote("log"), target)
        self.assertEqual(target.getvalue(), b"old")
        self.assertEqual(self.request.call_count, 2)

    def test_transient_upload_rewinds_file(self):
        drive = OneDrive(self.auth, "/images")
        drive.session.trust_env = False
        drive.parent = DRIVE + "items/parent"
        bodies = []
        def respond(conn, method, url, body=None, **kwargs):
            bodies.append(body.read())
            return HTTPResponse(status=503 if len(bodies) == 1 else 201,
                                body=io.BytesIO(b'{"id":"new","size":3}'), preload_content=False)
        with patch("urllib3.connectionpool.HTTPConnectionPool._make_request", side_effect=respond):
            with tempfile.TemporaryFile() as f:
                f.write(b"abc")
                f.seek(0)
                drive.upload("a.png", f)
        self.assertEqual(bodies, [b"abc", b"abc"])


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.image = Image("New.png", "https://source.invalid/?secret", datetime(2026, 1, 2, tzinfo=timezone.utc))
        self.drive = Mock()
        self.files = {"old.png": remote("old.png"), "note.txt": remote("note.txt", "text/plain"),
                      "workflow.log": remote("workflow.log", "text/plain"), "album": {"folder": {}}}
        self.download = self.enterContext(patch("sync.download_image"))
        self.enterContext(patch("sync.settings.onedrive_logname", "workflow.log"))
        self.out = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))
        self.enterContext(patch("sync.logging.error"))
        self.enterContext(patch("sync.logging.warning"))

    def run_sync(self, apply=True):
        return sync(self.drive, self.files, {"new.png": self.image}, apply, io.StringIO("log"))

    def test_dry_run_is_read_only(self):
        self.assertEqual(self.run_sync(False), 0)
        self.assertFalse(self.drive.mock_calls)
        self.download.assert_not_called()
        self.assertIn("1 new", self.out.getvalue())

    def test_upload_before_removing_only_obsolete_images(self):
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual([c[0] for c in self.drive.method_calls], ["upload", "delete", "download_file", "upload"])
        self.drive.delete.assert_called_once_with(self.files["old.png"])

    def test_existing_item_is_replaced_by_id_without_predelete(self):
        self.files = {"new.png": remote("NEW.png")}
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(self.drive.upload.call_args_list[0].args[2], self.files["new.png"])
        self.drive.delete.assert_not_called()

    def test_newer_remote_image_is_skipped(self):
        self.files = {"new.png": {**remote("New.png"), "lastModifiedDateTime": "2026-01-03T00:00:00Z"}}
        self.assertEqual(self.run_sync(), 0)
        self.download.assert_not_called()
        self.drive.delete.assert_not_called()

    def test_failed_upload_keeps_all_remote_images(self):
        self.drive.upload.side_effect = [RuntimeError("Graph PUT failed (HTTP 403)"), None]
        self.assertEqual(self.run_sync(), 1)
        self.drive.delete.assert_not_called()
        self.assertIn("HTTP 403", self.out.getvalue())

    def test_failed_download_skips_cleanup_and_log_read_error_skips_log_write(self):
        self.download.side_effect = requests.ConnectionError("private")
        self.drive.download_file.side_effect = requests.exceptions.ChunkedEncodingError("private")
        self.assertEqual(self.run_sync(), 1)
        self.drive.delete.assert_not_called()
        self.drive.upload.assert_not_called()
        self.assertNotIn("private", self.out.getvalue())

    def test_empty_source_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "empty"):
            sync(self.drive, self.files, {}, True, io.StringIO())
        self.assertFalse(self.drive.mock_calls)

"""Run the CLI and real Notion submodule with only HTTP and plotting stubbed."""

import io
import json
import logging
import os
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests

import sync
from onedrive import DRIVE


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.uploads = []
        self.log = None
        self.output = io.StringIO()
        self.files = [{
            "id": f"image-{n}", "name": f"2026_01_01_Test_{n:02d}.png", "size": 3,
            "file": {"mimeType": "image/png"},
            "lastModifiedDateTime": "2026-01-01T00:00:00Z" if n < 14 else "2026-01-03T00:00:00Z",
        } for n in range(12, 825)]
        self.files.append({"id": "log", "name": "workflow.log", "file": {"mimeType": "text/plain"}, "size": 4})
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_ACTIONS": "true", "MS_CLIENT_ID": "test", "MS_TENANT_ID": "common",
            "MS_REFRESH_TOKEN": "testing", "NOTION_TOKEN": "notion-test", "DATABASE_ID": "db",
        }, clear=True))
        self.enterContext(patch.dict(sys.modules, {
            "PIL": Mock(), "matplotlib": Mock(), "matplotlib.pyplot": Mock(), "numpy": Mock(),
        }))
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.enterContext(patch.multiple(
            sync.settings, name_property="Name", date_property="更新日期",
            page_filters={"状态": "完成", "类型": "电绘"}, block_filters={"type": "image"},
            onedrive_logname="workflow.log", onedrive_outdir="/SWAP/Commissions/",
        ))
        self.enterContext(patch.object(logging.root, "handlers", []))
        self.enterContext(patch.object(logging.root, "level", logging.INFO))
        self.enterContext(patch("requests.Session.send", side_effect=self.send))
        self.enterContext(patch("sys.stdout", self.output))

    def send(self, req, **kwargs):
        url = urlsplit(req.url)
        auth = req.headers.get("Authorization")
        if url.hostname == "login.microsoftonline.com":
            data = {"access_token": "graph-test", "expires_in": 3600}
        elif url.hostname == "api.notion.com":
            self.assertEqual(auth, "Bearer notion-test")
            if req.method == "POST":
                page = {"id": "page-id", "properties": {
                    "状态": {"type": "status", "status": {"name": "完成"}},
                    "类型": {"type": "select", "select": {"name": "电绘"}},
                    "Name": {"title": [{"plain_text": "Test"}]},
                    "更新日期": {"date": {"start": "2026-01-01"}},
                }}
                data = {"results": [page], "has_more": False}
            else:
                start = int(parse_qs(url.query).get("start_cursor", ["0"])[0])
                data = {"results": [
                    {"type": "image", "last_edited_time": "2026-01-02T00:00:00Z",
                     "image": {"file": {"url": f"https://source.invalid/{i}.png?sig=secret"}}}
                    for i in range(start, min(start + 100, 824))
                ], "has_more": start + 100 < 824, "next_cursor": str(start + 100)}
        elif url.hostname == "source.invalid":
            self.assertIsNone(auth)
            data = b"png"
        else:
            self.assertEqual(auth, "Bearer graph-test")
            self.assertEqual(url.hostname, "graph.microsoft.com")
            if "/root:/" in url.path:
                data = {"id": "folder", "folder": {}}
            elif url.path.endswith("/children"):
                start = int(parse_qs(url.query).get("start", ["0"])[0])
                data = {"value": self.files[start:start+200]}
                if start + 200 < len(self.files):
                    data["@odata.nextLink"] = DRIVE + f"items/folder/children?start={start+200}"
            elif req.method == "GET" and url.path.endswith("/log/content"):
                data = b"old\n"
            elif req.method == "PUT":
                body = req.body.read()
                if url.path.endswith("/log/content"):
                    self.log = body
                else:
                    self.uploads.append(url.path)
                data = {"id": "saved", "size": len(body)}
            else:
                self.fail("Unexpected Graph request")
        response = requests.Response()
        response.status_code = 200
        response._content = data if isinstance(data, bytes) else json.dumps(data).encode()
        response._content_consumed = True
        return response

    def test_default_only_compares(self):
        with patch.object(sys, "argv", ["sync.py"]):
            self.assertEqual(sync.main(), 0)
        self.assertIn("811 unchanged, 11 new, 2 updates, 0 obsolete", self.output.getvalue())
        self.assertEqual(self.uploads, [])
        self.assertIsNone(self.log)

    def test_apply_only_changes_and_append_log(self):
        with patch.object(sys, "argv", ["sync.py", "--apply"]):
            self.assertEqual(sync.main(), 0)
        self.assertEqual(len(self.uploads), 13)
        self.assertEqual(sum("folder:/" in path for path in self.uploads), 11)
        self.assertTrue(self.log.startswith(b"old\n"))
        self.assertIn(b"uploaded 13", self.log)
        self.assertNotIn(b"secret", self.log)

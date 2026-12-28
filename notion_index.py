"""OneDrive-backed Notion metadata. Never persist signed links or tokens."""

import hashlib
import io
import json
from tempfile import TemporaryFile

import settings


INDEX_NAME = "notion-sync-index.json"
FORMAT = "notion-sync-index/v1"
MAX_BYTES = 16 * 1024 * 1024


def digest(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


class PageIndex:
    def __init__(self, database_id):
        self.scope = digest([database_id, settings.page_filters, settings.block_filters,
                             settings.name_property, settings.date_property])
        self.previous = {}
        self.pages = {}
        self.item = None
        self.writable = True
        self.rebuild = True

    def load(self, drive, files):
        self.item = files.get(INDEX_NAME)
        if self.item is None:
            print("No Notion index. Reading all selected pages.", flush=True)
            return
        # If another file occupies this name, never replace it with our index.
        self.writable = False
        try:
            if self.item.get("file") is None or not 0 < self.item["size"] <= MAX_BYTES:
                raise ValueError
            data = io.BytesIO()
            drive.download_file(self.item, data)
            doc = json.loads(data.getvalue())
            if not isinstance(doc, dict) or doc.get("format") != FORMAT:
                raise ValueError
            self.writable = True
            checksum = doc.pop("checksum", None)
            if checksum != digest(doc) or not isinstance(doc.get("pages"), dict):
                raise ValueError
            if doc.get("scope") != self.scope:
                print("Notion settings changed. Rebuilding index.", flush=True)
                return
            self.previous = doc["pages"]
            self.rebuild = False
        except Exception:
            print("::warning::Cannot use Notion index. Reading all selected pages.", flush=True)
            if not self.writable:
                print("::warning::Existing index file will be preserved.", flush=True)

    def save(self, drive):
        if not self.writable or (not self.rebuild and self.previous == self.pages):
            return
        doc = {"format": FORMAT, "scope": self.scope, "pages": self.pages}
        doc["checksum"] = digest(doc)
        data = json.dumps(doc, separators=(",", ":")).encode()
        if len(data) > MAX_BYTES:
            raise RuntimeError("Notion index exceeds the size limit")
        with TemporaryFile() as out:
            out.write(data)
            out.seek(0)
            drive.upload(INDEX_NAME, out, self.item)
        print(f"Notion index saved for {len(self.pages)} pages.", flush=True)

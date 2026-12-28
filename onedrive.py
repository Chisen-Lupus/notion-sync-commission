"""Microsoft Graph v1.0 operations scoped to one existing OneDrive folder."""

import os
from urllib.parse import quote, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


GRAPH = "https://graph.microsoft.com/v1.0/"
DRIVE = GRAPH + "me/drive/"
DIRECT_LIMIT = 250_000_000
CHUNK_SIZE = 10 * 1024 * 1024  # 32 multiples of 320 KiB.


def session_with_retries():
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=Retry(
        total=3, backoff_factor=1, raise_on_status=False,
        allowed_methods={"GET", "PUT", "DELETE"},
        status_forcelist={408, 423, 429, 500, 502, 503, 504},
    )))
    return session


def require_status(response, expected, operation):
    if response.status_code not in expected:
        raise RuntimeError(f"{operation} failed (HTTP {response.status_code})")


def graph_error_hint(response):
    # Graph messages may contain names or URLs. Only return our own fixed text.
    try:
        body = response.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return ""
    message = error.get("message")
    if (response.status_code == 400 and isinstance(message, str)
            and "tenant does not have a spo license" in message.casefold()):
        return (" 当前租户没有 SharePoint Online (SPO) 许可。个人 OneDrive 请确认应用支持个人账号，"
                "设置 MS_TENANT_ID=consumers 后重新执行 --login。工作或学校账号请核对网盘所属租户。")
    code = error.get("code")
    if not isinstance(code, str):
        return ""
    return {
        "itemnotfound": " 找不到目标项目，请检查登录账号和 OneDrive 路径。",
        "accessdenied": " 请检查当前账号的访问权限及 Files.ReadWrite 委托授权。",
        "invalidauthenticationtoken": " 请重新执行 --login 并更新授权。",
        "invalidrequest": " Graph 请求参数无效。",
    }.get(code.casefold(), "")


def is_graph(url):
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc == "graph.microsoft.com"


def encode_name(name):
    if (not name or name in {".", ".."} or name.endswith((".", " "))
            or any(c in '"*/:<>?\\|' or ord(c) < 32 for c in name)):
        raise ValueError("Invalid OneDrive name")
    return quote(name, safe="")


class OneDrive:
    def __init__(self, auth, folder):
        self.auth = auth
        self.session = session_with_retries()
        self.folder = "/".join(encode_name(p) for p in folder.strip("/").split("/"))
        self.parent = None

    def _request(self, method, url, *, expected=(200,), headers=None, stage="", **kwargs):
        # Never forward a Graph token to an arbitrary nextLink or redirect host.
        if not is_graph(url):
            raise RuntimeError("Unexpected Graph URL")
        for retry in (False, True):
            if retry and hasattr(kwargs.get("data"), "seek"):
                kwargs["data"].seek(0)
            response = self.session.request(
                method, url, headers={**(headers or {}), "Authorization": self.auth.bearer(force=retry)},
                timeout=(15, 120), allow_redirects=False, **kwargs,
            )
            if response.status_code != 401 or retry:
                if response.status_code not in expected:
                    context = f" ({stage})" if stage else ""
                    raise RuntimeError(f"Graph {method}{context} failed (HTTP {response.status_code})."
                                       + graph_error_hint(response))
                return response
            response.close()

    def list_files(self):
        folder = self._request("GET", DRIVE + f"root:/{self.folder}?$select=id,folder",
                               stage="folder lookup").json()
        if folder.get("folder") is None:
            raise RuntimeError("OneDrive target is not a folder")
        self.parent = DRIVE + "items/" + quote(folder["id"], safe="")
        url = self.parent + "/children?$select=id,name,file,folder,lastModifiedDateTime,eTag,size"
        files = {}
        seen = set()
        while url:
            if url in seen:
                raise RuntimeError("Repeated Graph page. Listing incomplete.")
            seen.add(url)
            page = self._request("GET", url, stage=f"folder listing page {len(seen)}").json()
            for item in page["value"]:
                key = item["name"].casefold()
                if key in files:
                    raise RuntimeError("Duplicate name in OneDrive listing")
                files[key] = item
            url = page.get("@odata.nextLink")
        return files

    @staticmethod
    def item_url(item):
        return DRIVE + "items/" + quote(item["id"], safe="")

    def upload(self, name, source, existing=None):
        encoded = encode_name(name)
        if existing is not None:
            if existing.get("file") is None:
                raise RuntimeError("Refusing to replace a folder")
            target = self.item_url(existing)
        else:
            target = f"{self.parent}:/{encoded}:"
        size = os.fstat(source.fileno()).st_size
        if not size:
            raise RuntimeError("Refusing to upload an empty file")
        if size <= DIRECT_LIMIT:
            result = self._request("PUT", target + "/content", data=source, expected=(200, 201),
                                   headers={"Content-Type": "application/octet-stream"}).json()
        else:
            result = self._upload_large(target, source, size)
        if not result.get("id") or result.get("size") != size:
            raise RuntimeError("Graph did not confirm the uploaded file size")

    def _upload_large(self, target, source, size):
        session = self._request("POST", target + "/createUploadSession",
                                json={"item": {"@microsoft.graph.conflictBehavior": "replace"}})
        url = session.json()["uploadUrl"]
        if urlsplit(url).scheme != "https":
            raise RuntimeError("Invalid upload URL")
        offset = 0
        while offset < size:
            data = source.read(CHUNK_SIZE)
            if not data:
                raise RuntimeError("Incomplete local file")
            end = offset + len(data)
            headers = {"Content-Range": f"bytes {offset}-{end - 1}/{size}"}
            expected = (200, 201) if end == size else (202,)
            if is_graph(url):
                response = self._request("PUT", url, data=data, headers=headers, expected=expected)
            else:
                # Pre-authorized upload URLs belong to a separate service.
                response = self.session.put(url, data=data, headers=headers, allow_redirects=False,
                                            timeout=(15, 120))
                require_status(response, expected, "Upload chunk")
            offset = end
        return response.json()

    def delete(self, item):
        if item.get("file") is None or not item.get("eTag"):
            raise RuntimeError("Missing file metadata for safe deletion")
        self._request("DELETE", self.item_url(item), headers={"If-Match": item["eTag"]},
                      expected=(204,))

    def download_file(self, item, dest):
        # Never consume a partial log or index.
        for attempt in range(3):
            try:
                response = self._request("GET", self.item_url(item) + "/content", expected=(200, 302),
                                         stage="metadata download")
                if response.status_code == 302:
                    url = response.headers["Location"]
                    if urlsplit(url).scheme != "https":
                        raise RuntimeError("Invalid metadata redirect")
                    response = self.session.get(url, timeout=(15, 120))
                    require_status(response, (200,), "Download metadata")
                if len(response.content) != item["size"]:
                    raise RuntimeError("Incomplete OneDrive metadata file")
                dest.write(response.content)
                return
            except requests.exceptions.ChunkedEncodingError:
                if attempt == 2:
                    raise

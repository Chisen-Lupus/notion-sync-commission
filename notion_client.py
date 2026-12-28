"""Read-only Notion queries with bounded retries and complete pagination."""

import logging
import math
import time

import requests
from notion import Query as BaseQuery


class Query(BaseQuery):
    def __init__(self, token=None):
        super().__init__(token)
        self.session = requests.Session()

    def set_token(self, token):
        super().set_token(token)
        self._headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Notion-Version": "2022-06-28",
        }

    @staticmethod
    def _retry_delay(response, attempt):
        delay = response.headers.get("Retry-After")
        if delay is None and response.status_code == 429:
            try:
                delay = response.json().get("additional_data", {}).get("retry_after")
            except (ValueError, AttributeError):
                pass
        try:
            delay = float(delay)
            if math.isfinite(delay) and delay >= 0:
                return max(1, delay)
        except (TypeError, ValueError):
            pass
        return 2 ** attempt

    def _request(self, method, url, **kwargs):
        # Both endpoints are reads, including POST /databases/{id}/query.
        for attempt in range(6):
            try:
                response = self.session.request(
                    method, url, headers=self._headers, timeout=(15, 60), **kwargs
                )
            except (requests.Timeout, requests.ConnectionError,
                    requests.exceptions.ChunkedEncodingError) as error:
                reason = type(error).__name__
                delay = 2 ** attempt
            else:
                if response.status_code == 200:
                    return response.json()
                reason = f"HTTP {response.status_code}"
                if response.status_code not in (408, 429, 500, 502, 503, 504):
                    raise RuntimeError(f"Notion API {method} failed ({reason})")
                delay = self._retry_delay(response, attempt)
            if attempt == 5:
                raise RuntimeError(f"Notion API {method} failed after 5 retries ({reason})")
            message = f"Notion API {method} {reason}. Retry {attempt + 1}/5 in {delay:g} seconds."
            logging.warning(message)
            print(message, flush=True)
            time.sleep(delay)

    def get_pages(self, num_pages=None, database_id=None, filters=None):
        database_id = database_id or self.DATABASE_ID
        url = f"https://api.notion.com/v1/databases/{database_id}/query"
        payload = {"page_size": 100}
        results = []
        while True:
            data = self._request("POST", url, json=payload)
            results.extend(
                page for page in data["results"]
                if not filters or self.is_page_selected(page, filters)
            )
            if num_pages is not None and len(results) >= num_pages:
                return results[:num_pages]
            if not data.get("has_more"):
                return results
            payload["start_cursor"] = data["next_cursor"]

    def get_blocks(self, page_id=None, filters=None):
        page_id = page_id or self.PAGE_ID
        url = f"https://api.notion.com/v1/blocks/{page_id}/children"
        params = {"page_size": 100}
        results = []
        while True:
            data = self._request("GET", url, params=params)
            results.extend(
                block for block in data["results"]
                if not filters or self.is_block_selected(block, filters)
            )
            if not data.get("has_more"):
                return results
            params["start_cursor"] = data["next_cursor"]

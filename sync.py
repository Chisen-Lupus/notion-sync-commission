"""Sync Notion images to the signed-in user's OneDrive via Microsoft Graph."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import io
import logging
from pathlib import Path
import sys
from tempfile import TemporaryFile
import time
from urllib.parse import urlsplit

from dateutil.parser import isoparse
import requests

from graph_auth import MicrosoftAuth, configuration
from monthly_status import report_success
from notion_index import INDEX_NAME, PageIndex, digest
from onedrive import OneDrive, encode_name, require_status, session_with_retries
import settings


@dataclass(frozen=True)
class Image:
    name: str
    url: str | None
    modified: datetime
    replaced: bool = False


def up_to_date(image, old):
    if old is None:
        return False
    if old.get("file") is None:
        raise RuntimeError("A target name conflicts with a folder")
    return not image.replaced and image.modified <= isoparse(old["lastModifiedDateTime"])


def notion_images(env, index, files, apply, full_scan):
    sys.path.insert(0, str(Path(__file__).resolve().parent / "notion-query"))
    from notion_client import Query

    query = Query(env["NOTION_TOKEN"])
    with query.session:
        return collect_images(query, env["DATABASE_ID"], index, files, apply, full_scan)


def read_page(query, page_id, number):
    import notion

    blocks = query.get_blocks(page_id=page_id, filters=settings.block_filters)
    if not blocks:
        raise RuntimeError(f"Notion page {number} has no images. Stopping before writes.")
    urls = notion.get_image_urls(blocks)
    rows = []
    for block, url, ext, modified in zip(blocks, urls, notion.get_url_extensions(urls),
                                         notion.get_block_times(blocks), strict=True):
        parts = urlsplit(url)
        if parts.scheme != "https" or modified.tzinfo is None:
            raise RuntimeError(f"Invalid image metadata on Notion page {number}.")
        # The block at a filename's ordinal can change when images are reordered.
        rows.append({"ext": ext, "modified": modified.isoformat(),
                     "source": digest([block.get("id"), parts.path])})
    return rows, urls


def cached_rows(previous, edited):
    if not edited or not isinstance(previous, dict) or previous.get("edited") != edited:
        return None
    rows = previous.get("images")
    if not isinstance(rows, list) or not rows:
        return None
    try:
        for row in rows:
            if not (isinstance(row["ext"], str) and row["ext"] and isinstance(row["source"], str)
                    and isoparse(row["modified"]).tzinfo is not None):
                return None
            encode_name(row["ext"])
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
    return rows


def page_images(prefix, rows, urls, previous):
    old_rows = previous.get("images", []) if isinstance(previous, dict) else []
    for offset, row in enumerate(rows):
        name = f"{prefix}_{offset + 1:02d}.{row['ext']}"
        old = old_rows[offset] if isinstance(old_rows, list) and offset < len(old_rows) else None
        replaced = isinstance(old, dict) and old.get("source") != row["source"]
        yield Image(name, urls[offset] if urls is not None else None, isoparse(row["modified"]), replaced)


def collect_images(query, database_id, index, files, apply=False, full_scan=False):
    import notion

    # Include the complete, current membership so removed/filtered pages disappear.
    # Do not trust a minute-rounded edit timestamp while that minute is still recent.
    stable_before = datetime.now(timezone.utc) - timedelta(minutes=2)
    pages = query.get_pages(database_id=database_id, filters=settings.page_filters)
    print(f"Checking {len(pages)} Notion pages.", flush=True)
    images = {}
    reused = 0
    for number, page in enumerate(pages, 1):
        title = notion.get_page_title(page, name_property=settings.name_property)
        date = page["properties"][settings.date_property]["date"]["start"].replace("-", "_")
        prefix = f"{date}_{title}"
        page_key = digest([page["id"], prefix])
        edited = page.get("last_edited_time")
        if edited and isoparse(edited) >= stable_before:
            edited = None
        previous = index.previous.get(page_key)
        rows = None if full_scan else cached_rows(previous, edited)
        urls = None
        if rows is not None and apply:
            # Signed links are short-lived. Fetch fresh links only for repairs.
            if any(not up_to_date(image, files.get(image.name.casefold()))
                   for image in page_images(prefix, rows, None, previous)):
                rows = None
        if rows is None:
            rows, urls = read_page(query, page["id"], number)
        else:
            reused += 1
        index.pages[page_key] = {"edited": edited, "images": rows}
        for image in page_images(prefix, rows, urls, previous):
            key = image.name.casefold()
            try:
                encode_name(image.name)
            except ValueError:
                raise RuntimeError(f"Notion page {number} has an invalid OneDrive filename.") from None
            if key in images or key in (settings.onedrive_logname.casefold(), INDEX_NAME):
                raise RuntimeError(f"Duplicate output name on Notion page {number}. Stopping before writes.")
            images[key] = image
        if number % 50 == 0 or number == len(pages):
            print(f"Notion: {number}/{len(pages)} pages, {len(images)} images. "
                  f"Fetched {number - reused}, reused {reused} pages.", flush=True)
    if not images:
        raise RuntimeError("No Notion images selected. Stopping before writes.")
    return images


def download_image(session, url, dest):
    for attempt in range(3):
        try:
            with session.get(url, stream=True, timeout=(15, 120)) as response:
                require_status(response, (200,), "Notion file GET")
                dest.seek(0)
                dest.truncate()
                for chunk in response.iter_content(chunk_size=65536):
                    dest.write(chunk)
                if not dest.tell():
                    raise RuntimeError("Empty Notion download")
                dest.seek(0)
                return
        except requests.exceptions.ChunkedEncodingError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def safe_error(error):
    # Only our own RuntimeErrors use sanitized messages. Third-party errors may
    # include signed URLs, access tokens, file names or response bodies.
    return str(error) if type(error) is RuntimeError else type(error).__name__


def append_log(drive, existing, contents):
    with TemporaryFile() as output:
        if existing is not None:
            drive.download_file(existing, output)
        output.write(contents.encode("utf-8"))
        output.seek(0)
        drive.upload(settings.onedrive_logname, output, existing)


def sync(drive, files, images, apply, log, *, page_count=None):
    if not images:
        raise RuntimeError("Refusing to sync an empty source")
    pending = []
    for key, image in images.items():
        old = files.get(key)
        if up_to_date(image, old):
            continue
        if apply and not image.url:
            raise RuntimeError("Missing fresh image URL. Stopping before writes.")
        pending.append((image, old))

    log_key = settings.onedrive_logname.casefold()
    obsolete = [item for key, item in files.items()
                if key not in images and key not in (log_key, INDEX_NAME)
                and (item.get("file") or {}).get("mimeType", "").startswith("image/")]
    skipped = len(images) - len(pending)
    new = sum(old is None for _, old in pending)
    print(f"Plan: {skipped} unchanged, {new} new, {len(pending) - new} updates, "
          f"{len(obsolete)} obsolete images.", flush=True)
    if not apply:
        print("Dry run. No OneDrive writes or deletions.")
        return 0

    uploaded = removed = downloads_failed = uploads_failed = deletes_failed = 0
    with session_with_retries() as source:
        for index, (image, old) in enumerate(pending, 1):
            with TemporaryFile() as temp:
                try:
                    download_image(source, image.url, temp)
                except Exception as error:
                    downloads_failed += 1
                    print(f"::warning::Image {index} download failed. {safe_error(error)}", flush=True)
                    logging.error("DOWNLOAD FAILED %s", image.name)
                    continue
                try:
                    drive.upload(image.name, temp, old)
                    uploaded += 1
                    logging.info("UPLOADED %s", image.name)
                except Exception as error:
                    uploads_failed += 1
                    print(f"::warning::Image {index} upload failed. {safe_error(error)}", flush=True)
                    logging.error("UPLOAD FAILED %s", image.name)

    if downloads_failed or uploads_failed:
        print("Cleanup skipped because image transfers failed.", flush=True)
        logging.warning("Cleanup skipped because image transfers failed.")
    else:
        for item in obsolete:
            try:
                drive.delete(item)
                removed += 1
                logging.info("REMOVED %s", item["name"])
            except Exception as error:
                deletes_failed += 1
                print(f"::warning::Image removal failed. {safe_error(error)}", flush=True)
                logging.error("DELETE FAILED %s", item["name"])

    summary = (f"Summary: skipped {skipped}, uploaded {uploaded}, removed {removed}. "
               f"Failures: {downloads_failed} downloads, {uploads_failed} uploads, {deletes_failed} deletions.")
    print(summary, flush=True)
    logging.info(summary)
    try:
        append_log(drive, files.get(log_key), log.getvalue())
    except Exception as error:
        print(f"::warning::OneDrive log update failed. {safe_error(error)}", flush=True)
    if downloads_failed or uploads_failed or deletes_failed:
        return 1
    if page_count is not None:
        report_success(pages=page_count, images=len(images), uploaded=uploaded, removed=removed)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--login", action="store_true", help="Authorize locally using a Microsoft device code")
    mode.add_argument("--check", action="store_true", help="Only test listing the OneDrive folder")
    mode.add_argument("--dry-run", action="store_true", help="Compare metadata without OneDrive writes (default)")
    mode.add_argument("--apply", action="store_true", help="Upload changes, remove obsolete images and append the log")
    parser.add_argument("--full-scan", action="store_true", help="Refresh all Notion page details")
    args = parser.parse_args()
    log = io.StringIO()
    logging.basicConfig(stream=log, level=logging.INFO, format="%(asctime)s - %(message)s")
    logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)
    try:
        env = configuration(login=args.login, check=args.check)
        auth = MicrosoftAuth(env)
        if args.login:
            auth.login()
            return 0
        logging.info("Starting OneDrive sync")
        drive = OneDrive(auth, settings.onedrive_outdir)
        files = drive.list_files()
        print(f"OneDrive folder read successfully. {len(files)} entries.", flush=True)
        if args.check:
            return 0
        if settings.onedrive_logname.casefold() == INDEX_NAME:
            raise RuntimeError("Log name conflicts with the Notion index")
        index = PageIndex(env["DATABASE_ID"])
        index.load(drive, files)
        images = notion_images(env, index, files, args.apply, args.full_scan)
        result = sync(drive, files, images, args.apply, log, page_count=len(index.pages))
        if args.apply and result == 0:
            try:
                index.save(drive)
            except Exception as error:
                print(f"::warning::Notion index update failed. {safe_error(error)}", flush=True)
        return result
    except Exception as error:
        print(f"::error::Sync stopped. {safe_error(error)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

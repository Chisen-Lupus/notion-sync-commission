import io
import logging
import os
import sys
import time
from tempfile import TemporaryDirectory

import requests
from dateutil import parser
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from webdav3 import exceptions as dav_errors
from webdav3.client import Client
from webdav3.urn import Urn

sys.path.append('notion-query')
import notion
from notion_client import Query

from settings import page_filters, block_filters, date_property, webdav_outdir, name_property, webdav_logname

# initialize logging
log_stream = io.StringIO()
logging.basicConfig(stream=log_stream, level=logging.INFO, format='%(asctime)s - %(message)s')
# Connection retry warnings can include the full signed download URL.
logging.getLogger('urllib3.connectionpool').setLevel(logging.ERROR)
log = logging.getLogger()
log.info('*************** JOB BEGINS ***************')

# Initialize Notion Query
q = Query()
q.set_token(os.getenv('NOTION_TOKEN'))  # Use environment variable for Notion token

database_id = os.getenv('DATABASE_ID')  # Set database ID as an environment variable

# Step 1: Configure WebDAV client with check disabled and environment variables

options = {
    'webdav_hostname': os.getenv('WEBDAV_HOSTNAME'),
    'webdav_login': os.getenv('WEBDAV_LOGIN'),
    'webdav_password': os.getenv('WEBDAV_PASSWORD'),
    'webdav_timeout': 120,
    'disable_check': True
}

def enable_retries(session):
    # The adapter can rewind the seekable file passed by webdavclient3 on PUT.
    retry = Retry(
        total=2, backoff_factor=1, raise_on_status=False,
        allowed_methods={'GET', 'PUT', 'PROPFIND'},
        status_forcelist={408, 423, 429, 500, 502, 503, 504},
    )
    for scheme in ('https://', 'http://'):
        session.mount(scheme, HTTPAdapter(max_retries=retry))

# Overwrite Client to avoid using 'info' method, which is not supported by Koofr
class CustomWebDAVClient(Client):
    def download_file(self, remote_path, local_path):
        urn = Urn(remote_path)
        save_download(lambda: self.execute_request('download', urn.quote()), local_path)

client = CustomWebDAVClient(options)
enable_retries(client.session)
image_session = requests.Session()
enable_retries(image_session)

# Step 2: Define helper functions

def report_failure(operation, error):
    # Avoid logging raw exceptions, which can contain credentials, URLs and response bodies.
    if isinstance(error, dav_errors.ConnectionException):
        error = error.exception
    status = {
        dav_errors.RemoteResourceNotFound: 404,
        dav_errors.MethodNotSupported: 405,
        dav_errors.ResourceLocked: 423,
        dav_errors.NotEnoughSpace: 507,
    }.get(type(error))
    hint = ''
    if isinstance(error, dav_errors.ResponseErrorCode):
        status = error.code
        # Only emit fixed categories, even if the response echoes private data.
        body = error.message[:4096].lower()
        for text, category in (
            (b'quota', 'quota'), (b'transfer limit', 'transfer limit'),
            (b'read-only', 'read-only'), (b'readonly', 'read-only'),
            (b'invalid_grant', 'invalid grant'), (b'expired', 'expiry'),
            (b'accessdenied', 'access denied'), (b'access denied', 'access denied'),
            (b'rate limit', 'rate limit'),
        ):
            if text in body:
                hint = f' Server response mentions {category}.'
                break
    elif isinstance(error, requests.RequestException) and error.response is not None:
        status = error.response.status_code
    detail = f'HTTP {status}' if status else type(error).__name__
    message = f'{operation} ({detail}) failed.{hint}'
    log.error(message)
    print(f'::warning::{message}', flush=True)

def save_download(open_response, path):
    # Adapter retries end at the response headers. A broken stream needs a fresh
    # GET and a truncated local file, or we could append to an incomplete log.
    for attempt in range(3):
        try:
            with open_response() as response:
                if response.status_code != 200:
                    raise requests.HTTPError(response=response)
                with open(path, 'wb') as output:
                    for chunk in response.iter_content(chunk_size=65536):
                        output.write(chunk)
            return
        except requests.exceptions.ChunkedEncodingError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)

def list_webdav_directory(remote_path):
    try:
        return client.list(remote_path, get_info=True)
    except Exception as e:
        report_failure('WebDAV directory PROPFIND', e)
        raise SystemExit('Cannot list WebDAV destination. Sync stopped before making changes.') from None

def upload_file_to_webdav(local_path, remote_path, label):
    try:
        client.upload_sync(remote_path=remote_path, local_path=local_path)
        log.info(f'UPLOADED {remote_path}')
        return True
    except Exception as e:
        report_failure(f'{label} WebDAV PUT', e)
        log.error(f'Failed to upload {remote_path}')
        return False

def append_log_to_webdav():
    remote_log_path = os.path.join(webdav_outdir, webdav_logname)
    with TemporaryDirectory() as folder:
        local_log_path = os.path.join(folder, 'workflow.log')
        try:
            client.download_file(remote_log_path, local_log_path)
        except dav_errors.RemoteResourceNotFound as e:
            if os.path.exists(local_log_path):
                # An earlier GET already received part of an existing log.
                report_failure('Log WebDAV GET retry', e)
                return
        except Exception as e:
            report_failure('Log WebDAV GET', e)
            return
        with open(local_log_path, 'a', encoding='utf-8') as f:
            f.write(log_stream.getvalue())
        upload_file_to_webdav(local_log_path, remote_log_path, 'Log')

# Step 3: Fetch Notion image information

pages = q.get_pages(database_id=database_id, filters=page_filters)

file_urls = []
file_names = []
file_times = []

for page_header in pages:
    page_title = page_header.get('id', '<unknown>')
    try:
        page_title = notion.get_page_title(page_header, name_property=name_property)
        page_id = notion.get_page_id(page_header)
        page_date = page_header['properties'][date_property]['date']['start'].replace('-', '_')
        blocks = q.get_blocks(page_id=page_id, filters=block_filters)
        n_image = len(blocks)
    except Exception as e:
        raise RuntimeError(f'ERROR failed to process page {page_title}: {e}') from e
    if not blocks or n_image==0: 
        raise ValueError(f'{page_title} has 0 images!')

    pagefile_urls = notion.get_image_urls(blocks)
    pagefile_extensions = notion.get_url_extensions(pagefile_urls)
    pagefile_names = [f'{page_date}_{page_title}_{i+1:02d}.{pagefile_extensions[i]}' 
                      for i in range(n_image)]
    pagefile_times = notion.get_block_times(blocks)
    
    file_urls += pagefile_urls
    file_names += pagefile_names
    file_times += pagefile_times

# Step 4: Sync images with WebDAV
remote_files_info = list_webdav_directory(webdav_outdir)
# filter non-image file 
remote_files_info = [file_info for file_info in remote_files_info
                     if isinstance(file_info['content_type'], str)
                     and 'image' in file_info['content_type']]
remote_file_names = [file_info['name'] for file_info in remote_files_info]
remote_file_times = [parser.parse(file_info['modified']) for file_info in remote_files_info]
remote_file_times_dict = dict(zip(remote_file_names, remote_file_times))

# (a) Upload new or modified files
count_uploaded = 0
count_skipped = 0
failed_downloads = 0
failed_uploads = 0
for index, (file_name, file_url, file_time) in enumerate(zip(file_names, file_urls, file_times), 1):
    if file_name in remote_file_times_dict and file_time <= remote_file_times_dict[file_name]:
        count_skipped += 1
        continue

    # PUT creates or replaces the file. A preliminary DELETE can fail with 405
    # or lose the old image if the replacement cannot be downloaded.
    action = 'update' if file_name in remote_file_times_dict else 'create'
    label = f'Image {index} {action}'
    with TemporaryDirectory() as folder:
        local_path = os.path.join(folder, 'image')
        try:
            # The submodule's download_file discards HTTP error codes.
            save_download(lambda: image_session.get(file_url, stream=True, timeout=(15, 120)), local_path)
        except (requests.RequestException, OSError) as e:
            report_failure(f'{label} Notion file GET', e)
            log.error(f'Failed to download {file_name}')
            failed_downloads += 1
            continue
        remote_path = os.path.join(webdav_outdir, file_name)
        if upload_file_to_webdav(local_path, remote_path, label):
            count_uploaded += 1
        else:
            failed_uploads += 1

# (b) Keep old names if a renamed image failed to transfer.
count_failed = failed_downloads + failed_uploads
count_deleted = 0
count_rejected = 0
if count_failed:
    log.warning('Skipping WebDAV cleanup because image transfers failed.')
else:
    for remote_file_name in remote_file_names:
        if remote_file_name in file_names:
            continue
        remote_path = os.path.join(webdav_outdir, remote_file_name)
        try:
            client.clean(remote_path)
            log.info(f'REMOVED {remote_path}')
            count_deleted += 1
        except dav_errors.MethodNotSupported:
            log.warning(f'WebDAV rejected DELETE (HTTP 405) for {remote_path}')
            count_rejected += 1
        except Exception as e:
            report_failure('Obsolete image WebDAV DELETE', e)
            log.error(f'Failed to delete {remote_path}')

if count_rejected:
    print(f'::warning::WebDAV rejected DELETE (HTTP 405) for {count_rejected} obsolete image(s). '
          'Those files remain on the server.')

# finalize job
summary = (f'Summary: Skipped {count_skipped} files; uploaded {count_uploaded} files; '
           f'removed {count_deleted} files; failed {count_failed} image transfers '
           f'({failed_downloads} downloads, {failed_uploads} uploads).')
log.info(summary)
log.info('**************** JOB ENDS ****************')
log.info('')
print(summary, flush=True)
append_log_to_webdav()
if count_failed:
    raise SystemExit('Image transfer failed. WebDAV cleanup was skipped to preserve existing files.')

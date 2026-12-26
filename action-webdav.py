import os
import sys
from dateutil import parser
from librosa import ex
from webdav3.client import Client
from webdav3.exceptions import MethodNotSupported
from webdav3.urn import Urn
from importlib import reload
import logging
import io

sys.path.append('notion-query')
import notion
from notion_client import Query

from settings import page_filters, block_filters, date_property, webdav_outdir, name_property, webdav_logname

# initialize logging
log_stream = io.StringIO()
logging.basicConfig(stream=log_stream, level=logging.INFO, format='%(asctime)s - %(message)s')
log = logging.getLogger()
log.info('*************** JOB BEGINS ***************')

# Initialize Notion Query
q = Query()
q.set_token(os.getenv('NOTION_TOKEN'))  # Use environment variable for Notion token

database_id = os.getenv('DATABASE_ID')  # Set database ID as an environment variable
outdir = './data'

# Step 1: Configure WebDAV client with check disabled and environment variables

options = {
    'webdav_hostname': os.getenv('WEBDAV_HOSTNAME'),
    'webdav_login': os.getenv('WEBDAV_LOGIN'),
    'webdav_password': os.getenv('WEBDAV_PASSWORD'),
    'disable_check': True
}

# Overwrite Client to avoid using 'info' method, which is not supported by Koofr
class CustomWebDAVClient(Client):
    def download_file(self, remote_path, local_path):
        urn = Urn(remote_path)
        with open(local_path, 'wb') as local_file:
            response = self.execute_request('download', urn.quote())
            for block in response.iter_content(chunk_size=self.chunk_size):
                local_file.write(block)

# Initialize and use CustomWebDAVClient instead of Client
client = CustomWebDAVClient(options)
# client = Client(options)

# Step 2: Define helper functions

def list_webdav_directory(remote_path):
    try:
        return client.list(remote_path, get_info=True)
    except Exception as e:
        log.error(f'ERROR failed to list directory: {e}')
        return []

def upload_file_to_webdav(local_path, remote_path):
    try:
        client.upload_sync(remote_path=remote_path, local_path=local_path)
        log.info(f'UPLOADED {local_path} to {remote_path}')
        return True
    except Exception as e:
        log.error(f'ERROR failed to upload {local_path} to {remote_path}: {e}')
        if isinstance(e, MethodNotSupported):
            print('::warning::WebDAV rejected PUT (HTTP 405). Check write access to the destination.')
        return False

def download_file_from_webdav(remote_path, local_path):
    try:
        client.download_file(remote_path=remote_path, local_path=local_path)
        log.info(f'DOWNLOADED {remote_path} to {local_path}')
        return True
    except Exception as e:
        log.error(f'ERROR failed to download {remote_path} to {local_path} from WebDAV: {e}')
        return False

def append_log_to_webdav():
    remote_log_path = os.path.join(webdav_outdir, webdav_logname)
    local_log_path = os.path.join('/tmp', webdav_logname)

    # Step 1: Attempt to download the existing log file from WebDAV
    success = download_file_from_webdav(remote_log_path, local_log_path)
    if success:
        with open(local_log_path, 'r') as f:
            existing_log = f.read()
    if not success: 
        log.warning(f'WARNING failed to download existing log from WebDAV; creating a new log file.')
        existing_log = ''  # Start with an empty log if download fails

    # Step 2: Read new log entries and combine with the existing log
    log.info(f'Uploading appened log to {remote_log_path}...')
    new_log_entries = log_stream.getvalue()
    combined_log = existing_log + new_log_entries

    # Step 3: Write combined log to the local file
    with open(local_log_path, 'w') as f:
        f.write(combined_log)

    # Step 4: Upload the updated log file back to WebDAV
    uploaded = upload_file_to_webdav(local_log_path, remote_log_path)

    # Clean up the temporary local file
    os.remove(local_log_path)
    return uploaded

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
count_failed = 0
for file_name, file_url, file_time in zip(file_names, file_urls, file_times):
    if file_name in remote_file_times_dict and file_time <= remote_file_times_dict[file_name]:
        count_skipped += 1
        continue

    # PUT creates or replaces the file. A preliminary DELETE can fail with 405
    # or lose the old image if the replacement cannot be downloaded.
    local_path = notion.download_file(file_name, file_url, '/tmp', verbose=False)
    if local_path is None:
        log.error(f'ERROR failed to download {file_name} from Notion')
        count_failed += 1
        continue
    remote_path = os.path.join(webdav_outdir, file_name)
    try:
        if upload_file_to_webdav(local_path, remote_path):
            count_uploaded += 1
        else:
            count_failed += 1
    finally:
        os.remove(local_path)

# (b) Keep old names if a renamed image failed to transfer.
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
        except MethodNotSupported:
            log.warning(f'WebDAV rejected DELETE (HTTP 405) for {remote_path}')
            count_rejected += 1
        except Exception as e:
            log.error(f'ERROR failed to delete {remote_path}: {e}')

if count_rejected:
    print(f'::warning::WebDAV rejected DELETE (HTTP 405) for {count_rejected} obsolete image(s). '
          'Those files remain on the server.')

# finalize job
summary = (f'Summary: Skipped {count_skipped} files; uploaded {count_uploaded} files; '
           f'removed {count_deleted} files; failed {count_failed} image transfers.')
log.info(summary)
log.info('**************** JOB ENDS ****************')
log.info('')
print(summary)
if not append_log_to_webdav():
    print('::warning::Failed to upload the WebDAV log.')
if count_failed:
    raise SystemExit('Image transfer failed. WebDAV cleanup was skipped to preserve existing files.')

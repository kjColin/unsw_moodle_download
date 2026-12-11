import asyncio, fcntl, json, os, re, subprocess, sys, time
from contextlib import contextmanager
from pathlib import Path
from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from upload_and_clean_videos import VIDEOS_TO_GDRIVE, video_remotes_done  # noqa: E402

CDP = 'http://127.0.0.1:9222'
REG_PATH = Path('/home/colin/video_sync_registry.json')
LOCK_PATH = Path('/home/colin/video_sync_registry.lock')

@contextmanager
def reg_lock():
    """Exclusive lock spanning a full load-modify-save cycle, so the download
    and upload pipelines can run concurrently without clobbering each other's
    registry updates (lost-update race condition)."""
    with open(LOCK_PATH, 'w') as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)

COOKIE_NAMES = {
    'CloudFront-Key-Pair-Id', 'CloudFront-Policy', 'CloudFront-Signature',
    'ECHO_JWT', 'PLAY_SESSION', 'CloudFront-Tracking2'
}

# Echo360 lectures expose two tracks: s1_v (slides/screen capture, video-only)
# and s2_av (lecturer camera, video+audio). Download both as separate files.
STREAMS = [
    ('slides', 's1_v.m3u8'),
    ('camera', 's2_av.m3u8'),
]

# Pre-recorded items (COMP6714's "Pre-recorded Topic Lectures") are a single
# screen recording, published as one combined track instead of the pair above.
# Without this fallback they look streamless and get filed as no_m3u8 — 13 of
# COMP6714's 22 recordings were lost that way.
SINGLE_STREAM = ('single', 's1_av.m3u8')

STREAM_LABELS = {'slides': 'PPT', 'camera': 'Camera', 'single': 'AV'}

def slug(s: str) -> str:
    s = re.sub(r'\s+', ' ', s or '').strip()
    s = re.sub(r'[^A-Za-z0-9._()\- ]+', '_', s)
    return s[:180].strip() or 'untitled'

def load_reg():
    if REG_PATH.exists():
        return json.loads(REG_PATH.read_text(encoding='utf-8'))
    return {'version': 1, 'courses': {}, 'items': []}

def save_reg(data):
    tmp = REG_PATH.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, REG_PATH)  # atomic — readers never see a half-written file

def upsert_item(item):
  with reg_lock():
    data = load_reg()
    items = data.setdefault('items', [])
    key = item['dedup_key']
    for i, old in enumerate(items):
        if old.get('dedup_key') == key:
            merged = dict(old)
            merged.update(item)
            merged['updated_at'] = int(time.time())
            items[i] = merged
            break
    else:
        item = dict(item)
        item.setdefault('created_at', int(time.time()))
        item['updated_at'] = int(time.time())
        items.append(item)
    courses = data.setdefault('courses', {})
    cname = item.get('course_name', 'UNKNOWN')
    courses.setdefault(cname, {'items': []})
    if key not in courses[cname]['items']:
        courses[cname]['items'].append(key)
    save_reg(data)

def find_item(course_name, dedup_key):
    for item in load_reg().get('items', []):
        if item.get('dedup_key') == dedup_key and item.get('course_name') == course_name:
            return item
    return None

# Notes a human (or a reclassification pass) settled on. A rescan that again
# finds no stream must leave them alone rather than reverting to plain no_m3u8.
SETTLED_NOTES = {
    'no_media_confirmed',
    'superseded_single_stream_fix',
    'stale_section_home_artifact',
    'group_header_artifact',
}

def keep_existing_classification(course_name, dedup_key):
    item = find_item(course_name, dedup_key)
    return bool(item) and item.get('note') in SETTLED_NOTES

def baidu_state_for(course_name, stream_key, base_key, tag):
    """(already on Baidu?, its remote_dir) for a stream about to be fetched.

    Re-fetching a recording just to mirror it to Drive must not upload it to
    Baidu a second time, so the new row inherits the old one's Baidu state.
    Rows from before dual-stream downloads stored the camera track under the
    bare lesson key, so for the camera track that key counts too.
    """
    prior = find_item(course_name, stream_key)
    if not (prior and prior.get('uploaded')) and tag == 'camera':
        prior = find_item(course_name, base_key)
    if prior and prior.get('uploaded'):
        return True, prior.get('remote_dir')
    return False, None

def is_done_or_pending(course_name, dedup_key):
    data = load_reg()
    for item in data.get('items', []):
        if item.get('dedup_key') == dedup_key and item.get('course_name') == course_name:
            # Done means on every remote videos go to (the uploader's rule).
            # With videos to Drive as well, Baidu alone does not count — that is
            # what let a rescan mirror older recordings to Drive.
            if video_remotes_done(item):
                return True
            if item.get('downloaded') and item.get('upload_status') in {'pending', 'uploading'}:
                return True
            if item.get('downloaded') and os.path.exists(item.get('local_path', '')):
                return True
    return False

async def get_ua_and_cookies(ctx):
    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    ua = await page.evaluate('navigator.userAgent')
    cookies = await ctx.cookies(['https://echo360.net.au', 'https://content.echo360.net.au'])
    cookie_header = '; '.join(f"{c['name']}={c['value']}" for c in cookies if c['name'] in COOKIE_NAMES)
    return ua, cookie_header

async def expand_groups(page):
    """Some sections file their recordings in collapsible groups (COMP6714 keeps
    "Live Lecture Recordings" and "Pre-recorded Topic Lectures"). Collapsed, the
    only .class-row elements are the group headers themselves — clicking one as
    if it were a lesson yields NO_M3U8 and the whole section looks empty. Each
    group header carries a button.opener; opening them all reveals the lessons.
    Groups come back collapsed on every page load, so this runs after each goto.
    """
    openers = page.locator('button.opener')
    try:
        n = await openers.count()
    except Exception:
        return 0
    opened = 0
    for i in range(n):
        try:
            if (await openers.nth(i).get_attribute('aria-expanded')) == 'false':
                await openers.nth(i).click(timeout=10000)
                await page.wait_for_timeout(2000)
                opened += 1
        except Exception as e:
            print(f'OPENER_FAIL {i} {str(e)[:60]}')
    if opened:
        await page.wait_for_timeout(2500)
    return opened


def lesson_rows(page):
    """Lesson rows only — group headers share the .class-row class."""
    return page.locator('.class-row:not(.group)')


async def collect_rows(section_url):
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(CDP)
        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(section_url, wait_until='domcontentloaded', timeout=60000)
        await page.wait_for_timeout(3500)
        n_opened = await expand_groups(page)
        if n_opened:
            print(f'EXPANDED_GROUPS {n_opened}')
        rows = lesson_rows(page)
        count = await rows.count()
        out = []
        for i in range(count):
            row = rows.nth(i)
            text = re.sub(r'\s+', ' ', (await row.text_content() or '')).strip()
            aria = await row.get_attribute('aria-label') or ''
            out.append({'index': i, 'text': text, 'aria': aria})
        await browser.close()
        return out

async def capture_lesson(section_url, index):
    reqs = []
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(CDP)
        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        def on_req(req):
            u = req.url
            if '.m3u8' in u and 'content.echo360.net.au' in u:
                reqs.append(u)
        page.on('request', on_req)
        await page.goto(section_url, wait_until='domcontentloaded', timeout=60000)
        await page.wait_for_timeout(3500)
        await expand_groups(page)
        row = lesson_rows(page).nth(index)
        title = re.sub(r'\s+', ' ', (await row.text_content() or '')).strip()
        aria = await row.get_attribute('aria-label') or ''
        await row.click(timeout=15000)
        # Poll instead of a flat wait: dual-stream lectures emit their m3u8
        # within a couple of seconds, while pre-recorded items can take past
        # the old fixed 9s and were being written off as streamless. Give up
        # at 24s so a genuinely empty lesson still ends the loop.
        for _ in range(16):
            await page.wait_for_timeout(1500)
            if reqs:
                break
        await page.wait_for_timeout(2500)  # let the second track follow the first
        lesson_url = page.url
        ua, cookie_header = await get_ua_and_cookies(ctx)
        await browser.close()
    uniq = []
    seen = set()
    for u in reqs:
        if u not in seen:
            seen.add(u)
            uniq.append(u)
    streams = {}
    for tag, suffix in STREAMS:
        streams[tag] = next((u for u in uniq if suffix in u), None)
    if not any(streams.values()):
        tag, suffix = SINGLE_STREAM
        single = next((u for u in uniq if suffix in u), None)
        if single:
            streams[tag] = single
    dedup_key = None
    m = re.search(r'/lesson/([^/]+)/classroom', lesson_url)
    if m:
        dedup_key = m.group(1)
    return {
        'title': title,
        'aria': aria,
        'lesson_url': lesson_url,
        'streams': streams,
        'ua': ua,
        'cookie_header': cookie_header,
        'dedup_key': dedup_key or lesson_url,
    }

MIN_FREE_GB = 8  # pause new downloads below this so the upload+cleanup pipeline can catch up

def free_space_gb(path='/home/colin'):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize / 1e9

def wait_for_disk_space():
    waited = False
    while free_space_gb() < MIN_FREE_GB:
        if not waited:
            print(f'DISK_LOW: free={free_space_gb():.1f}GB < {MIN_FREE_GB}GB — pausing new downloads, waiting for upload+cleanup to free space')
            waited = True
        time.sleep(30)
    if waited:
        print(f'DISK_OK: free={free_space_gb():.1f}GB — resuming downloads')

def ffmpeg_download(m3u8, lesson_url, ua, cookie_header, out_path):
    cmd = [
        'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning', '-stats',
        '-user_agent', ua,
        '-headers', f'Referer: {lesson_url}\r\nCookie: {cookie_header}\r\n',
        '-i', m3u8,
        '-c', 'copy', str(out_path)
    ]
    return subprocess.call(cmd)

def main():
    if len(sys.argv) < 4:
        print('usage: python3 echo360_batch_download.py <COURSE_NAME> <SECTION_URL> <OUT_DIR>')
        raise SystemExit(1)
    course_name, section_url, out_dir = sys.argv[1], sys.argv[2], sys.argv[3]
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = asyncio.run(collect_rows(section_url))
    print(f'FOUND_ROWS {len(rows)}')
    for row in rows:
        print('ROW', row['index'], row['text'])
    for row in rows:
        print(f'PROCESS_ROW {row["index"]}')
        try:
            meta = asyncio.run(capture_lesson(section_url, row['index']))
        except Exception as e:
            print('CAPTURE_FAIL', row['index'], repr(e))
            continue

        base_dedup_key = f'{course_name}::{meta["dedup_key"]}'
        streams = meta.get('streams') or {}

        if not any(streams.values()):
            print('NO_M3U8', row['index'], meta['lesson_url'])
            if keep_existing_classification(course_name, base_dedup_key):
                continue
            prior = find_item(course_name, base_dedup_key)
            if prior and prior.get('uploaded'):
                # Echo360 no longer serves it, but the Baidu copy is real; keep
                # the record of it rather than overwriting with uploaded=False.
                continue
            upsert_item({
                'dedup_key': base_dedup_key,
                'course_name': course_name,
                'title': meta['title'],
                'platform': 'echo360',
                'lesson_url': meta['lesson_url'],
                'downloaded': False,
                'uploaded': False,
                'upload_status': 'not_ready',
                'note': 'no_m3u8',
            })
            continue

        # Iterate the tracks this lesson actually has, so a single-track
        # recording isn't reported as two missing ones.
        for tag in [t for t, _ in STREAMS] + [SINGLE_STREAM[0]]:
            m3u8 = streams.get(tag)
            if not m3u8:
                if tag in streams:
                    print(f'NO_STREAM[{tag}]', row['index'])
                continue

            stream_key = f'{base_dedup_key}::{tag}'
            # Camera stream may already exist under the legacy (pre-dual-stream) dedup_key
            # which has no ::tag suffix — treat that as satisfied too, don't re-download.
            legacy_satisfied = (tag == 'camera') and is_done_or_pending(course_name, base_dedup_key)
            if legacy_satisfied or is_done_or_pending(course_name, stream_key):
                print('SKIP_EXISTING', stream_key)
                continue

            label = STREAM_LABELS[tag]
            filename = slug(meta['title']) + f' ({label}).mp4'
            out_path = out_dir / filename
            on_baidu, baidu_dir = baidu_state_for(course_name, stream_key, base_dedup_key, tag)
            if on_baidu and VIDEOS_TO_GDRIVE:
                print('MIRROR_TO_GDRIVE', stream_key)
            baidu_fields = {
                'uploaded': on_baidu,
                'upload_status': 'done' if on_baidu else 'pending',
            }
            if on_baidu and baidu_dir:
                baidu_fields['remote_dir'] = baidu_dir
            if on_baidu and tag == 'camera' and not find_item(course_name, stream_key):
                # The legacy bare-key row is replaced by this ::camera row; mark it
                # so it stops reading as a recording missing from Drive.
                upsert_item({'dedup_key': base_dedup_key, 'course_name': course_name,
                             'superseded_by': stream_key})
            upsert_item({
                'dedup_key': stream_key,
                'course_name': course_name,
                'title': meta['title'],
                'stream_tag': tag,
                'platform': 'echo360',
                'lesson_url': meta['lesson_url'],
                'm3u8': m3u8,
                'local_path': str(out_path),
                'downloaded': False,
                **baidu_fields,
                'note': 'queued',
            })
            wait_for_disk_space()
            rc = ffmpeg_download(m3u8, meta['lesson_url'], meta['ua'], meta['cookie_header'], out_path)
            if rc == 0 and out_path.exists():
                upsert_item({
                    'dedup_key': stream_key,
                    'course_name': course_name,
                    'title': meta['title'],
                    'stream_tag': tag,
                    'platform': 'echo360',
                    'lesson_url': meta['lesson_url'],
                    'm3u8': m3u8,
                    'local_path': str(out_path),
                    'size_bytes': out_path.stat().st_size,
                    'downloaded': True,
                    **baidu_fields,
                    'note': 'downloaded',
                })
                print('DOWNLOADED', out_path)
            else:
                upsert_item({
                    'dedup_key': stream_key,
                    'course_name': course_name,
                    'title': meta['title'],
                    'stream_tag': tag,
                    'platform': 'echo360',
                    'lesson_url': meta['lesson_url'],
                    'm3u8': m3u8,
                    'local_path': str(out_path),
                    'downloaded': False,
                    # A failed fetch says nothing about the Baidu copy.
                    'uploaded': on_baidu,
                    'upload_status': 'done' if on_baidu else 'failed',
                    'note': f'ffmpeg_rc_{rc}',
                })
                print('DOWNLOAD_FAILED', out_path, rc)

if __name__ == '__main__':
    main()

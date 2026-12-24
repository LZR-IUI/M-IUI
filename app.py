'''
Function:
    A modern web-based music search / download / player powered by musicdl.

    The hard, slow part of musicdl is search: for every track it resolves the real
    audio URL (network round-trips), which is why a naive blocking call feels frozen.
    This server never blocks on that. It drives musicdl's per-result `_search` itself,
    watches the shared result list grow, and streams every track to the browser the
    instant it is resolved (Server-Sent Events). A per-source watchdog abandons any
    source that hangs, so one stuck platform can never freeze the whole UI.

Author:
    Built on top of CharlesPikachu/musicdl.
'''
import os
import re
import io
import sys
import csv
import time
import uuid
import json
import gzip
import base64
import shutil
import zipfile
import tempfile
import subprocess
import urllib.parse
import queue
import inspect
import threading
import requests
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, Response, jsonify, send_from_directory, stream_with_context


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
# 打包成 exe 后：静态资源在 _MEIPASS 临时目录，用户数据（收藏/下载）留在 exe 旁边
if getattr(sys, 'frozen', False):
    DATA_DIR = os.path.dirname(sys.executable)
    BUNDLE_DIR = getattr(sys, '_MEIPASS', DATA_DIR)
else:
    DATA_DIR = HERE
    BUNDLE_DIR = HERE

# 音源热更新：打包后内置的 musicdl 没法再 pip 升级，所以支持把官方新版
# 解到 musicdl_patch/ 下，启动时优先加载它（导入失败会自动退回内置版本）
PATCH_ROOT = os.path.join(DATA_DIR, 'musicdl_patch')
PATCH_VER_FILE = os.path.join(PATCH_ROOT, 'VERSION')
PATCH_ACTIVE = False
if os.path.isdir(os.path.join(PATCH_ROOT, 'musicdl')):
    sys.path.insert(0, PATCH_ROOT)
    PATCH_ACTIVE = True

try:
    from musicdl import musicdl
except Exception:
    if PATCH_ACTIVE:
        try:
            sys.path.remove(PATCH_ROOT)
        except ValueError:
            pass
        del sys.modules['musicdl']
        PATCH_ACTIVE = False
        from musicdl import musicdl
    else:
        raise
STATIC_DIR = os.path.join(BUNDLE_DIR, 'static')
DOWNLOAD_DIR = os.path.join(DATA_DIR, 'downloads')
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# 自定义背景图（放在用户数据目录，重打包也不会丢）
BG_DIR = os.path.join(DATA_DIR, 'backgrounds')
os.makedirs(BG_DIR, exist_ok=True)
BG_EXTS = ('.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif')


def _bg_path():
    for ext in BG_EXTS:
        p = os.path.join(BG_DIR, 'bg' + ext)
        if os.path.exists(p):
            return p
    return None


def _bg_clear():
    for name in os.listdir(BG_DIR):
        try:
            os.remove(os.path.join(BG_DIR, name))
        except OSError:
            pass

# All sources we expose. Only Migu is enabled by default (per requirement);
# the others are one toggle away in the UI.
SUPPORTED_SOURCES = {
    'MiguMusicClient':    {'label': '咪咕音乐', 'short': 'Migu',    'default': True},
    'NeteaseMusicClient': {'label': '网易云音乐', 'short': 'Netease', 'default': False},
    'KuwoMusicClient':    {'label': '酷我音乐', 'short': 'Kuwo',    'default': False},
    'QQMusicClient':      {'label': 'QQ音乐',   'short': 'QQ',      'default': False},
}
SOURCE_ORDER = ['MiguMusicClient', 'NeteaseMusicClient', 'KuwoMusicClient', 'QQMusicClient']

SEARCH_SIZE_PER_SOURCE = 8       # how many tracks to try to resolve per source
PER_SOURCE_TIMEOUT = 35          # seconds before a hanging source is abandoned
SEARCH_IDLE_TIMEOUT = 6          # stop a source after N seconds without new results
RESULT_EXT_TO_MIME = {
    'mp3': 'audio/mpeg', 'flac': 'audio/flac', 'wav': 'audio/wav',
    'm4a': 'audio/mp4', 'aac': 'audio/aac', 'ape': 'audio/x-ape', 'ogg': 'audio/ogg',
}


# ---------------------------------------------------------------------------
# musicdl client manager (one MusicClient, lazily built, holds all sources)
# ---------------------------------------------------------------------------
class ClientManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._mc = None

    def _build(self):
        cfg = {s: {'search_size_per_source': SEARCH_SIZE_PER_SOURCE, 'disable_print': True}
               for s in SUPPORTED_SOURCES}
        return musicdl.MusicClient(music_sources=list(SUPPORTED_SOURCES.keys()),
                                   init_music_clients_cfg=cfg)

    def client(self, source):
        with self._lock:
            if self._mc is None:
                self._mc = self._build()
        return self._mc.music_clients[source]


MANAGER = ClientManager()


# ---------------------------------------------------------------------------
# in-memory registry: token -> resolved track (so play/download need no re-search)
# ---------------------------------------------------------------------------
class TrackRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._tracks = {}

    def add(self, song_info, source):
        token = uuid.uuid4().hex[:16]
        client = MANAGER.client(source)
        headers = dict(getattr(client, 'default_download_headers', {}) or {})
        headers.update(dict(getattr(song_info, 'default_download_headers', {}) or {}))
        cookies = dict(getattr(client, 'default_download_cookies', {}) or {})
        cookies.update(dict(getattr(song_info, 'default_download_cookies', {}) or {}))
        with self._lock:
            self._tracks[token] = {
                'song_info': song_info,
                'source': source,
                'headers': headers,
                'cookies': cookies,
            }
        return token

    def get(self, token):
        with self._lock:
            return self._tracks.get(token)


REGISTRY = TrackRegistry()


class _NullProgress:
    '''A no-op stand-in for rich.Progress so we can call musicdl's `_search`
    without rendering anything to a terminal.'''
    def add_task(self, *a, **k): return 0
    def update(self, *a, **k): pass
    def advance(self, *a, **k): pass
    def __getattr__(self, _): return lambda *a, **k: None


def _track_payload(song_info, token):
    '''Serialize a SongInfo into the minimal JSON the frontend needs.'''
    def s(v):
        return '' if v is None else str(v)
    ext = s(song_info.ext).lower().lstrip('.')
    return {
        'token': token,
        'source': SUPPORTED_SOURCES.get(s(song_info.source), {}).get('short', s(song_info.source)),
        'source_label': SUPPORTED_SOURCES.get(s(song_info.source), {}).get('label', s(song_info.source)),
        'song_name': s(song_info.song_name) or '未知曲目',
        'singers': s(song_info.singers) or '未知艺人',
        'album': s(song_info.album),
        'ext': ext,
        'file_size': s(song_info.file_size),
        'duration': s(song_info.duration),
        'cover_url': s(song_info.cover_url),
        'has_lyric': bool(getattr(song_info, 'lyric', None)),
        'lossless': ext in {'flac', 'wav', 'ape', 'alac'},
    }


# ---------------------------------------------------------------------------
# streaming search: drive musicdl per result, emit each track as it resolves
# ---------------------------------------------------------------------------
def search_stream(keyword, sources):
    '''Generator yielding SSE messages. Every source runs concurrently; each
    resolved track is pushed the moment musicdl appends it to its result list.'''
    out = queue.Queue()
    seen_identifiers = set()
    seen_lock = threading.Lock()
    active = {'n': 0}

    def emit(event, data):
        out.put(f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n')

    def run_source(source):
        try:
            client = MANAGER.client(source)
            progress = _NullProgress()
            try:
                search_urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides={})
            except Exception as err:
                emit('source_error', {'source': source, 'message': str(err)})
                return
            buckets = [[] for _ in search_urls]
            threads = []
            for i, url in enumerate(search_urls):
                t = threading.Thread(
                    target=_safe_search,
                    args=(client, keyword, url, buckets[i], progress),
                    daemon=True,
                )
                t.start()
                threads.append(t)

            deadline = time.time() + PER_SOURCE_TIMEOUT
            cursors = [0] * len(buckets)
            count = 0
            last_growth = time.time()
            while True:
                drained = _drain(buckets, cursors, source, seen_identifiers, seen_lock, emit)
                count += drained
                if drained:
                    last_growth = time.time()
                # a source that already delivered results and then went quiet is
                # done for us -- don't keep the browser connection pinned open
                if count and time.time() - last_growth > SEARCH_IDLE_TIMEOUT:
                    break
                alive = any(t.is_alive() for t in threads)
                if not alive or time.time() > deadline:
                    break
                time.sleep(0.12)
            # final flush of anything that landed at the very end
            count += _drain(buckets, cursors, source, seen_identifiers, seen_lock, emit)
            timed_out = any(t.is_alive() for t in threads)
            emit('source_done', {'source': source, 'count': count, 'timed_out': timed_out})
        except Exception as err:
            emit('source_error', {'source': source, 'message': str(err)})
        finally:
            with seen_lock:
                active['n'] -= 1
                if active['n'] == 0:
                    out.put(None)  # sentinel: all sources finished

    valid = [s for s in SOURCE_ORDER if s in sources]
    if not valid:
        yield 'event: done\ndata: {"count": 0}\n\n'
        return

    active['n'] = len(valid)
    for source in valid:
        emit('source_start', {'source': source,
                              'label': SUPPORTED_SOURCES[source]['label']})
        threading.Thread(target=run_source, args=(source,), daemon=True).start()

    total = 0
    while True:
        try:
            msg = out.get(timeout=2)
        except queue.Empty:
            # keep-alive: stops the browser / any proxy from dropping an idle SSE
            yield ': ping\n\n'
            continue
        if msg is None:
            break
        if msg.startswith('event: result'):
            total += 1
        yield msg
    yield f'event: done\ndata: {{"count": {total}}}\n\n'


def _safe_search(client, keyword, url, bucket, progress):
    # musicdl >= 2.14 removed the `progress_id` argument from the public
    # `_search` signature, so pass it only when the client still accepts it.
    kwargs = dict(keyword=keyword, search_url=url, request_overrides={},
                  song_infos=bucket, progress=progress)
    try:
        params = inspect.signature(client._search).parameters
        if 'progress_id' in params:
            kwargs['progress_id'] = 0
    except Exception:
        pass
    try:
        client._search(**kwargs)
    except TypeError:
        kwargs.pop('progress_id', None)
        try:
            client._search(**kwargs)
        except Exception:
            pass
    except Exception:
        pass


def _drain(buckets, cursors, source, seen, lock, emit):
    '''Emit every newly-appeared track across all page buckets; dedup by id.'''
    emitted = 0
    for i, bucket in enumerate(buckets):
        while cursors[i] < len(bucket):
            song_info = bucket[cursors[i]]
            cursors[i] += 1
            try:
                ident = str(getattr(song_info, 'identifier', None))
                with lock:
                    if ident in seen:
                        continue
                    seen.add(ident)
                token = REGISTRY.add(song_info, source)
                emit('result', _track_payload(song_info, token))
                emitted += 1
            except Exception:
                continue
    return emitted


# ---------------------------------------------------------------------------
# downloads: chunked, with live progress, using the musicdl-resolved URL
# ---------------------------------------------------------------------------
DOWNLOADS = {}
DL_LOCK = threading.Lock()


def _safe_name(name):
    name = re.sub(r'[\\/:*?"<>|]', '_', name or 'track').strip()
    return name[:120] or 'track'


def run_download(download_id, token):
    entry = REGISTRY.get(token)
    if not entry:
        _set_dl(download_id, status='error', message='曲目已过期，请重新搜索')
        return
    song = entry['song_info']
    url = getattr(song, 'download_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        _set_dl(download_id, status='error', message='该曲目没有可用的下载地址')
        return

    source = entry['source']
    sub = os.path.join(DOWNLOAD_DIR, SUPPORTED_SOURCES.get(source, {}).get('short', source))
    os.makedirs(sub, exist_ok=True)
    ext = (str(song.ext) or 'mp3').lstrip('.')
    fname = f"{_safe_name(str(song.song_name))} - {_safe_name(str(song.singers))}.{ext}"
    path = os.path.join(sub, fname)

    try:
        with requests.get(url, headers=entry['headers'], cookies=entry['cookies'],
                          stream=True, timeout=(10, 30), verify=False) as resp:
            resp.raise_for_status()
            total = int(float(resp.headers.get('Content-Length', 0) or 0))
            if total <= 0:
                total = int(getattr(song, 'file_size_bytes', 0) or 0)
            _set_dl(download_id, status='downloading', total=total, downloaded=0,
                    name=fname, path=path)
            done = 0
            last = time.time()
            last_bytes = 0
            tmp = path + '.part'
            with open(tmp, 'wb') as fp:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if not chunk:
                        continue
                    fp.write(chunk)
                    done += len(chunk)
                    now = time.time()
                    if now - last >= 0.25:
                        speed = (done - last_bytes) / (now - last)
                        _set_dl(download_id, downloaded=done, total=total, speed=speed)
                        last, last_bytes = now, done
            os.replace(tmp, path)
            _set_dl(download_id, status='done', downloaded=done,
                    total=total or done, speed=0, name=fname, path=path)
    except Exception as err:
        _set_dl(download_id, status='error', message=str(err))


def _set_dl(download_id, **fields):
    with DL_LOCK:
        rec = DOWNLOADS.setdefault(download_id, {})
        rec.update(fields)
        rec['updated'] = time.time()


def _get_dl(download_id):
    with DL_LOCK:
        return dict(DOWNLOADS.get(download_id, {}))


# ---------------------------------------------------------------------------
# Flask app + routes
# ---------------------------------------------------------------------------
app = Flask(__name__, static_folder=None)
requests.packages.urllib3.disable_warnings()


@app.after_request
def _no_cache(resp):
    resp.headers['Cache-Control'] = 'no-store, max-age=0'
    return resp


@app.route('/')
def index():
    return send_from_directory(STATIC_DIR, 'index.html')


@app.route('/static/<path:fname>')
def static_files(fname):
    return send_from_directory(STATIC_DIR, fname)


@app.route('/api/sources')
def api_sources():
    return jsonify([
        {'id': sid, 'label': SUPPORTED_SOURCES[sid]['label'],
         'short': SUPPORTED_SOURCES[sid]['short'], 'default': SUPPORTED_SOURCES[sid]['default']}
        for sid in SOURCE_ORDER
    ])


# ---------------------------------------------------------------------------
# 音源体检 / 音源热更新
# 音源的解析规则来自 musicdl，平台一改版就得靠上游修。这里提供：
#   1) 体检：拿固定关键词把四个源各跑一遍，看谁还能出结果
#   2) 更新：从 PyPI 拉最新 musicdl 的 wheel，解到 musicdl_patch/，重启生效
# ---------------------------------------------------------------------------
def _builtin_musicdl_version():
    try:
        from importlib.metadata import version
        return version('musicdl')
    except Exception:
        return str(getattr(musicdl, '__version__', '') or '未知')


def _active_musicdl_version():
    if PATCH_ACTIVE and os.path.isfile(PATCH_VER_FILE):
        try:
            with open(PATCH_VER_FILE, 'r', encoding='utf-8') as fp:
                v = fp.read().strip()
            if v:
                return v
        except Exception:
            pass
    return _builtin_musicdl_version()


def _vtuple(v):
    return tuple(int(x) for x in (re.findall(r'\d+', str(v)) or ['0'])[:3])


@app.route('/api/sources/version')
def api_sources_version():
    return jsonify({
        'version': _active_musicdl_version(),
        'builtin': _builtin_musicdl_version(),
        'patched': bool(PATCH_ACTIVE),
        'patch_dir': PATCH_ROOT,
    })


@app.route('/api/sources/probe', methods=['POST'])
def api_sources_probe():
    keyword = '晴天'
    box = {}

    def probe(source):
        started = time.time()
        try:
            client = MANAGER.client(source)
            urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides={})
        except Exception as err:
            box[source] = {'ok': False, 'count': 0, 'ms': 0, 'error': str(err)[:140]}
            return
        if not urls:
            box[source] = {'ok': False, 'count': 0, 'ms': 0, 'error': '没有拼出搜索地址'}
            return
        buckets = [[] for _ in urls]
        threads = []
        for i, url in enumerate(urls):
            t = threading.Thread(target=_safe_search,
                                 args=(client, keyword, url, buckets[i], _NullProgress()),
                                 daemon=True)
            t.start()
            threads.append(t)
        deadline = time.time() + 14
        while time.time() < deadline:
            got = sum(len(b) for b in buckets)
            if got >= 3:
                break
            if not any(t.is_alive() for t in threads):
                break
            time.sleep(0.2)
        got = sum(len(b) for b in buckets)
        box[source] = {'ok': got > 0, 'count': got,
                       'ms': int((time.time() - started) * 1000)}

    workers = []
    for s in SOURCE_ORDER:
        t = threading.Thread(target=probe, args=(s,), daemon=True)
        t.start()
        workers.append(t)
    for t in workers:
        t.join(22)

    out = []
    for s in SOURCE_ORDER:
        info = box.get(s) or {'ok': False, 'count': 0, 'ms': 22000, 'error': '没有响应'}
        out.append({'id': s, 'label': SUPPORTED_SOURCES[s]['label'],
                    'short': SUPPORTED_SOURCES[s]['short'], **info})
    return jsonify({'ok': True, 'keyword': keyword, 'sources': out})


@app.route('/api/sources/update', methods=['POST'])
def api_sources_update():
    cur = _active_musicdl_version()
    try:
        info = requests.get('https://pypi.org/pypi/musicdl/json', timeout=25).json()
    except Exception as err:
        return jsonify({'error': f'连不上 PyPI，检查一下网络：{err}'}), 502

    latest = str(((info.get('info') or {}).get('version')) or '').strip()
    if not latest:
        return jsonify({'error': 'PyPI 没有返回版本号'}), 502
    if _vtuple(latest) <= _vtuple(cur):
        return jsonify({'ok': True, 'updated': False, 'version': cur, 'latest': latest})

    whl = ''
    for f in (info.get('urls') or []):
        if str(f.get('filename', '')).endswith('.whl'):
            whl = f.get('url') or ''
            break
    if not whl:
        return jsonify({'error': '上游这一版没提供 wheel 包，只能等我重新打包'}), 502

    tmp = os.path.join(DATA_DIR, '_musicdl_dl')
    try:
        blob = requests.get(whl, timeout=90).content
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            zf.extractall(tmp)
        src = os.path.join(tmp, 'musicdl')
        if not os.path.isdir(src):
            return jsonify({'error': '下载包里没找到 musicdl 目录'}), 500
        shutil.rmtree(PATCH_ROOT, ignore_errors=True)
        os.makedirs(PATCH_ROOT, exist_ok=True)
        shutil.move(src, os.path.join(PATCH_ROOT, 'musicdl'))
        with open(PATCH_VER_FILE, 'w', encoding='utf-8') as fp:
            fp.write(latest)
    except Exception as err:
        return jsonify({'error': f'更新失败：{err}'}), 500
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    return jsonify({'ok': True, 'updated': True, 'added': None,
                    'from': cur, 'to': latest, 'need_restart': True})


@app.route('/api/sources/update', methods=['DELETE'])
def api_sources_update_reset():
    '''撤销热更新，回到 exe 内置的音源版本。'''
    try:
        shutil.rmtree(PATCH_ROOT, ignore_errors=True)
    except Exception as err:
        return jsonify({'error': f'清理失败：{err}'}), 500
    return jsonify({'ok': True, 'need_restart': True})


@app.route('/api/search')
def api_search():
    keyword = (request.args.get('q') or '').strip()
    raw_sources = (request.args.get('sources') or '').strip()
    sources = [s for s in raw_sources.split(',') if s in SUPPORTED_SOURCES]
    if not sources:
        sources = [s for s in SOURCE_ORDER if SUPPORTED_SOURCES[s]['default']]
    if not keyword:
        return jsonify({'error': '请输入搜索关键词'}), 400

    @stream_with_context
    def generate():
        yield 'retry: 10000\n\n'
        for msg in search_stream(keyword, sources):
            yield msg

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/stream/<token>')
def api_stream(token):
    '''Proxy the upstream audio with Range support so <audio> can seek.'''
    entry = REGISTRY.get(token)
    if not entry:
        return 'expired', 404
    song = entry['song_info']
    url = getattr(song, 'download_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        return 'no audio url', 404

    upstream_headers = dict(entry['headers'])
    range_header = request.headers.get('Range')
    if range_header:
        upstream_headers['Range'] = range_header

    try:
        up = requests.get(url, headers=upstream_headers, cookies=entry['cookies'],
                          stream=True, timeout=(10, 30), verify=False)
    except Exception as err:
        return f'upstream error: {err}', 502

    ext = (str(song.ext) or 'mp3').lstrip('.').lower()
    resp_headers = {
        'Content-Type': RESULT_EXT_TO_MIME.get(ext, 'application/octet-stream'),
        'Accept-Ranges': 'bytes',
        'Cache-Control': 'no-cache',
    }
    for h in ('Content-Length', 'Content-Range'):
        if h in up.headers:
            resp_headers[h] = up.headers[h]

    def generate():
        try:
            for chunk in up.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            up.close()

    return Response(stream_with_context(generate()), status=up.status_code,
                    headers=resp_headers)


@app.route('/api/cover/<token>')
def api_cover(token):
    '''Proxy cover art (some hosts block hotlinking / need referer).'''
    entry = REGISTRY.get(token)
    if not entry:
        return '', 404
    url = getattr(entry['song_info'], 'cover_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        return '', 404
    try:
        up = requests.get(url, headers={'User-Agent': entry['headers'].get('User-Agent', 'Mozilla/5.0')},
                          timeout=(10, 20), verify=False)
        return Response(up.content, status=up.status_code,
                        headers={'Content-Type': up.headers.get('Content-Type', 'image/jpeg'),
                                 'Cache-Control': 'public, max-age=86400'})
    except Exception:
        return '', 502


@app.route('/api/lyric/<token>')
def api_lyric(token):
    entry = REGISTRY.get(token)
    if not entry:
        return jsonify({'lyric': ''})
    return jsonify({'lyric': getattr(entry['song_info'], 'lyric', '') or ''})


@app.route('/lyrics')
def desktop_lyrics_page():
    return send_from_directory(STATIC_DIR, 'lyrics.html')


# 主窗口 -> 服务端的播放状态快照，供桌面歌词窗口读取
PLAYBACK = {'token': '', 'time': 0.0, 'playing': False, 'title': '', 'artist': '', 'updated': 0.0}
PLAYBACK_LOCK = threading.Lock()
DL_STATE = {'on': False, 'w': 0, 'h': 0}


@app.route('/api/playback', methods=['GET', 'POST'])
def api_playback():
    if request.method == 'GET':
        with PLAYBACK_LOCK:
            return jsonify(dict(PLAYBACK))
    data = request.get_json(force=True, silent=True) or {}
    with PLAYBACK_LOCK:
        PLAYBACK.update(token=data.get('token') or '',
                        time=float(data.get('time') or 0),
                        playing=bool(data.get('playing')),
                        title=data.get('title') or '',
                        artist=data.get('artist') or '',
                        updated=time.time())
    return jsonify({'ok': True})


@app.route('/api/glass', methods=['GET', 'POST'])
def api_glass():
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        try:
            a = int(data.get('alpha', 77))
        except Exception:
            a = 77
        DL_STATE['glass_alpha'] = max(0, min(255, a))
        m = str(data.get('material') or '').strip().lower()
        if m in ('accent', 'mica', 'tabbed', 'none'):
            DL_STATE['glass_material'] = m
    return jsonify({'alpha': int(DL_STATE.get('glass_alpha', 77)),
                    'material': str(DL_STATE.get('glass_material', 'accent'))})


MAIN_HWND = 0          # 由 app_gui 的看门狗线程填进来（/api/tone 采样用）


def _screen_tone():
    """采样本窗口范围内的屏幕亮度（0~1）。

    窗口是透明分层窗，页面自己读不到"背后画了什么"；但整块窗口在屏幕上
    合出来的样子就是"背后的画面 + 很薄的一层玻璃 + 一层字"，所以直接采
    窗口范围内的屏幕像素，平均值足以判断背后是白窗口/亮照片还是深色窗口。
    """
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        # 主窗口句柄由外壳的看门狗线程交过来（MAIN_HWND）。这里不能自己
        # EnumWindows：在 Flask 线程里遍历窗口会同步给本进程的窗口发消息，
        # 和 UI 线程互等，直接把请求卡死（实测 /api/tone 超时）。
        hwnd = int(globals().get('MAIN_HWND') or 0)
        if not hwnd:
            return None
        r = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return None
        sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        x0, y0 = max(0, r.left + 10), max(0, r.top + 10)
        x1, y1 = min(sw - 2, r.right - 10), min(sh - 2, r.bottom - 10)
        if x1 - x0 < 60 or y1 - y0 < 60:
            return None
        hdc = user32.GetDC(0)
        if not hdc:
            return None
        gdi32.GetPixel.restype = ctypes.c_uint32   # 默认 c_int 会把 0xFFFFFFFF 读成 -1
        tot, n = 0.0, 0
        y = y0
        while y < y1:
            x = x0
            while x < x1:
                c = gdi32.GetPixel(hdc, x, y)
                if c != 0xFFFFFFFF:
                    b, g_, rr = c & 0xFF, (c >> 8) & 0xFF, (c >> 16) & 0xFF
                    tot += (rr * 0.299 + g_ * 0.587 + b * 0.114) / 255.0
                    n += 1
                x += 26
            y += 22
        user32.ReleaseDC(0, hdc)
        if not n:
            return None
        return tot / n
    except Exception:
        return None


@app.route('/api/tone')
def api_tone():
    lum = _screen_tone()
    if lum is None:
        return jsonify({'ok': False})
    return jsonify({'ok': True, 'luma': round(lum, 3), 'bright': bool(lum > 0.52)})


@app.route('/api/debug')
def api_debug():
    for k, v in request.args.items():
        DL_STATE['dbg_' + k] = v
    return jsonify({k: v for k, v in DL_STATE.items() if k.startswith('dbg_')})


@app.route('/api/desktop-lyrics', methods=['GET', 'POST'])
def api_desktop_lyrics():
    if request.method == 'GET':
        return jsonify({'on': DL_STATE['on'], 'w': DL_STATE.get('w', 0), 'h': DL_STATE.get('h', 0)})
    data = request.get_json(force=True, silent=True) or {}
    DL_STATE['on'] = bool(data.get('on'))
    return jsonify({'on': DL_STATE['on']})


@app.route('/api/lyrics/size', methods=['GET', 'POST'])
def api_lyrics_size():
    """歌词窗把胶囊的实际像素尺寸报上来，主进程据此把窗口收到刚好包住它。"""
    if request.method == 'GET':
        return jsonify({'w': DL_STATE.get('w', 0), 'h': DL_STATE.get('h', 0)})
    d = request.get_json(silent=True) or {}
    try:
        w = int(round(float(d.get('w') or 0)))
        h = int(round(float(d.get('h') or 0)))
    except Exception:
        return jsonify({'ok': False})
    if 80 <= w <= 3200 and 28 <= h <= 600:
        DL_STATE['w'] = w
        DL_STATE['h'] = h
    return jsonify({'ok': True, 'w': DL_STATE.get('w', 0), 'h': DL_STATE.get('h', 0)})


@app.route('/api/download', methods=['POST'])
def api_download():
    data = request.get_json(force=True, silent=True) or {}
    token = data.get('token')
    entry = REGISTRY.get(token)
    if not entry:
        return jsonify({'error': '曲目已过期，请重新搜索'}), 404
    download_id = uuid.uuid4().hex[:16]
    _set_dl(download_id, status='starting', downloaded=0, total=0,
            name=str(entry['song_info'].song_name))
    threading.Thread(target=run_download, args=(download_id, token), daemon=True).start()
    return jsonify({'download_id': download_id})


@app.route('/api/download/<download_id>/progress')
def api_download_progress(download_id):
    @stream_with_context
    def generate():
        yield 'retry: 10000\n\n'
        while True:
            rec = _get_dl(download_id)
            if not rec:
                yield 'event: error\ndata: {"message":"unknown download"}\n\n'
                return
            yield f'event: progress\ndata: {json.dumps(rec, ensure_ascii=False)}\n\n'
            if rec.get('status') in ('done', 'error'):
                return
            time.sleep(0.3)

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/file/<download_id>')
def api_file(download_id):
    rec = _get_dl(download_id)
    if not rec or rec.get('status') != 'done' or not rec.get('path'):
        return 'not ready', 404
    path = rec['path']
    return send_from_directory(os.path.dirname(path), os.path.basename(path), as_attachment=True)


# ---------------------------------------------------------------------------
# favorites / playlist (persisted to favorites.json)
# token_registry 是内存态，重启即失效，所以收藏只存元数据，
# 播放时按「歌名 + 歌手」回源重新解析一次直链。
# ---------------------------------------------------------------------------
FAV_PATH = os.path.join(DATA_DIR, 'favorites.json')
FAV_LOCK = threading.Lock()


def _fav_load():
    """收藏数据结构：{'items': [...], 'folders': [...]}；兼容旧的纯数组文件。"""
    empty = {'items': [], 'folders': []}
    try:
        with open(FAV_PATH, 'r', encoding='utf-8') as fp:
            data = json.load(fp)
    except Exception:
        return empty
    if isinstance(data, list):
        return {'items': data, 'folders': []}
    if isinstance(data, dict):
        items = data.get('items')
        folders = data.get('folders')
        return {'items': items if isinstance(items, list) else [],
                'folders': folders if isinstance(folders, list) else []}
    return empty


def _strip_ts(d):
    if isinstance(d, dict):
        return {k: v for k, v in d.items() if k != 'updated_at'}
    return d


def _stamp(items, prev_items, now):
    """给内容变过的条目补 updated_at（秒级）。跨设备同步靠它判断谁更新。"""
    prev_map = {}
    for it in (prev_items or []):
        if isinstance(it, dict) and it.get('id'):
            prev_map[it['id']] = it
    for it in items:
        if not isinstance(it, dict) or not it.get('id'):
            continue
        prev = prev_map.get(it['id'])
        if not it.get('added_at'):
            old = prev.get('added_at') if prev else None
            if old:
                it['added_at'] = old
        if prev is None:
            it['updated_at'] = now
            continue
        same = (json.dumps(_strip_ts(prev), sort_keys=True, ensure_ascii=False)
                == json.dumps(_strip_ts(it), sort_keys=True, ensure_ascii=False))
        if not same:
            it['updated_at'] = now
        elif prev.get('updated_at'):
            it['updated_at'] = prev['updated_at']
        else:
            it['updated_at'] = it.get('updated_at') or now
    return items


def _fav_save(data, stamp=True):
    if isinstance(data, list):
        data = {'items': data, 'folders': []}
    if stamp:
        now = time.time()
        old = _fav_load()
        _stamp(data.setdefault('items', []), old['items'], now)
        _stamp(data.setdefault('folders', []), old['folders'], now)
    tmp = FAV_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, FAV_PATH)


def _norm_key(s):
    return re.sub(r'[\s\-_·,，.。!！?？\'"“”()（）\[\]【】]', '', str(s or '')).lower()


def _resolve_song(source, song_name, singers, timeout=25):
    '''Re-resolve a stored favorite back into a SongInfo via a fresh search.'''
    if source not in SUPPORTED_SOURCES:
        return None
    client = MANAGER.client(source)
    keyword = f'{song_name} {singers}'.strip()
    try:
        urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides={})
    except Exception:
        return None
    if not urls:
        return None
    bucket = []
    t = threading.Thread(target=_safe_search,
                         args=(client, keyword, urls[0], bucket, _NullProgress()),
                         daemon=True)
    t.start()

    want_name, want_singer = _norm_key(song_name), _norm_key(singers)

    def rank(si):
        got_name = _norm_key(getattr(si, 'song_name', ''))
        got_singer = _norm_key(getattr(si, 'singers', ''))
        score = 0
        if got_name == want_name:
            score += 4
        elif want_name and want_name in got_name:
            score += 2
        if want_singer and got_singer == want_singer:
            score += 3
        elif want_singer and want_singer in got_singer:
            score += 1
        return score

    # musicdl 边解析边往 bucket 里追加结果。一旦出现「歌名+歌手都完全对上」
    # 的曲目就直接返回，不必等它把一整页都解析完（原来要 20 秒左右）。
    deadline = time.time() + timeout
    best, best_score = None, -1
    while time.time() < deadline:
        for si in bucket:
            sc = rank(si)
            if sc > best_score:
                best, best_score = si, sc
        if best_score >= 7:
            return best
        if not t.is_alive():
            break
        time.sleep(0.15)
    return best


@app.route('/api/favorites')
def api_fav_list():
    with FAV_LOCK:
        return jsonify(_fav_load())


@app.route('/api/favorites', methods=['POST'])
def api_fav_add():
    data = request.get_json(force=True, silent=True) or {}
    entry = REGISTRY.get(data.get('token'))
    if not entry:
        return jsonify({'error': '曲目已过期，请重新搜索'}), 404

    song = entry['song_info']
    payload = _track_payload(song, '')
    payload.pop('token', None)
    payload['id'] = uuid.uuid4().hex[:12]
    payload['source_id'] = entry['source']
    payload['added_at'] = time.time()
    payload['folder'] = ''

    with FAV_LOCK:
        store = _fav_load()
        items = store['items']
        key = (payload['source_id'], payload['song_name'], payload['singers'])
        for f in items:
            if (f.get('source_id'), f.get('song_name'), f.get('singers')) == key:
                return jsonify({'ok': True, 'duplicate': True, 'favorite': f,
                                'count': len(items)})
        items.insert(0, payload)
        _fav_save(store)
        return jsonify({'ok': True, 'favorite': payload, 'count': len(items)})


@app.route('/api/favorites/<fav_id>', methods=['DELETE'])
def api_fav_del(fav_id):
    with FAV_LOCK:
        store = _fav_load()
        items = store['items']
        rest = [f for f in items if f.get('id') != fav_id]
        if len(rest) == len(items):
            return jsonify({'error': '收藏不存在'}), 404
        store['items'] = rest
        _fav_save(store)
        return jsonify({'ok': True, 'count': len(rest)})


@app.route('/api/favorites/<fav_id>/folder', methods=['POST'])
def api_fav_move(fav_id):
    """把一条收藏移动到某个收藏文件夹（folder='' 表示未分类）。"""
    folder = (request.get_json(force=True, silent=True) or {}).get('folder', '')
    folder = folder if isinstance(folder, str) else ''
    with FAV_LOCK:
        store = _fav_load()
        items = store['items']
        if folder and not any(f.get('id') == folder for f in store['folders']):
            return jsonify({'error': '文件夹不存在'}), 404
        hit = next((f for f in items if f.get('id') == fav_id), None)
        if not hit:
            return jsonify({'error': '收藏不存在'}), 404
        hit['folder'] = folder
        _fav_save(store)
        return jsonify({'ok': True})


@app.route('/api/fav-folders', methods=['POST'])
def api_folder_add():
    name = str((request.get_json(force=True, silent=True) or {}).get('name', '')).strip()
    if not name:
        return jsonify({'error': '请输入文件夹名称'}), 400
    name = name[:20]
    with FAV_LOCK:
        store = _fav_load()
        if any(f.get('name') == name for f in store['folders']):
            return jsonify({'error': '已经有同名文件夹了'}), 400
        folder = {'id': uuid.uuid4().hex[:8], 'name': name}
        store['folders'].append(folder)
        _fav_save(store)
        return jsonify({'ok': True, 'folder': folder})


@app.route('/api/fav-folders/<fid>', methods=['POST', 'DELETE'])
def api_folder_edit(fid):
    with FAV_LOCK:
        store = _fav_load()
        folder = next((f for f in store['folders'] if f.get('id') == fid), None)
        if not folder:
            return jsonify({'error': '文件夹不存在'}), 404
        if request.method == 'DELETE':
            store['folders'] = [f for f in store['folders'] if f.get('id') != fid]
            for it in store['items']:
                if it.get('folder') == fid:
                    it['folder'] = ''
            _fav_save(store)
            return jsonify({'ok': True})
        name = str((request.get_json(force=True, silent=True) or {}).get('name', '')).strip()
        if not name:
            return jsonify({'error': '请输入文件夹名称'}), 400
        if any(f.get('name') == name and f.get('id') != fid for f in store['folders']):
            return jsonify({'error': '已经有同名文件夹了'}), 400
        folder['name'] = name[:20]
        _fav_save(store)
        return jsonify({'ok': True, 'folder': folder})


@app.route('/api/favorites/<fav_id>/resolve', methods=['POST'])
def api_fav_resolve(fav_id):
    with FAV_LOCK:
        items = _fav_load()['items']
    fav = next((f for f in items if f.get('id') == fav_id), None)
    if not fav:
        return jsonify({'error': '收藏不存在'}), 404
    song_info = _resolve_song(fav.get('source_id'), fav.get('song_name'), fav.get('singers'))
    if song_info is None:
        return jsonify({'error': f"《{fav.get('song_name')}》暂时取不到播放地址，请重新搜索"}), 404
    token = REGISTRY.add(song_info, fav['source_id'])
    return jsonify(_track_payload(song_info, token))


# ---------------------------------------------------------------------------
# 导出收藏：把当前收藏（可按文件夹筛选）落成一份 CSV + 一份 TXT 清单
# CSV 用 utf-8-sig，Excel 双击打开中文不乱码
# ---------------------------------------------------------------------------
EXPORT_DIR = os.path.join(DATA_DIR, 'exports')


def _fav_csv_time(ts):
    try:
        return time.strftime('%Y-%m-%d %H:%M', time.localtime(float(ts))) if ts else ''
    except Exception:
        return ''


@app.route('/api/favorites/export', methods=['POST'])
def api_fav_export():
    folder = (request.get_json(force=True, silent=True) or {}).get('folder', 'all')
    folder = folder if isinstance(folder, str) else 'all'

    with FAV_LOCK:
        store = _fav_load()
    items = store['items']
    if folder == 'none':
        items = [i for i in items if not i.get('folder')]
    elif folder not in ('', 'all'):
        items = [i for i in items if i.get('folder') == folder]
    if not items:
        return jsonify({'error': '这一栏还没有收藏的歌曲，先收藏几首再导出'}), 400

    folder_names = {f.get('id'): f.get('name', '') for f in store['folders']}
    if folder in ('', 'all'):
        scope = '全部收藏'
    elif folder == 'none':
        scope = '未分类'
    else:
        scope = folder_names.get(folder) or '收藏'

    try:
        os.makedirs(EXPORT_DIR, exist_ok=True)
    except Exception as e:
        return jsonify({'error': f'创建导出目录失败：{e}'}), 500

    stamp = time.strftime('%Y%m%d_%H%M')
    base = re.sub(r'[\\/:*?"<>|\s]+', '_', f'M-IUI收藏_{scope}_{stamp}')
    csv_path = os.path.join(EXPORT_DIR, base + '.csv')
    txt_path = os.path.join(EXPORT_DIR, base + '.txt')

    try:
        with open(csv_path, 'w', encoding='utf-8-sig', newline='') as fp:
            w = csv.writer(fp)
            w.writerow(['序号', '歌名', '歌手', '专辑', '时长', '来源', '大小', '文件夹', '收藏时间'])
            for idx, it in enumerate(items, 1):
                w.writerow([
                    idx,
                    it.get('song_name', ''),
                    it.get('singers', ''),
                    it.get('album', ''),
                    it.get('duration') or '',
                    it.get('source', ''),
                    it.get('file_size', ''),
                    folder_names.get(it.get('folder'), '') or '未分类',
                    _fav_csv_time(it.get('added_at')),
                ])

        with open(txt_path, 'w', encoding='utf-8') as fp:
            fp.write(f'M-IUI 收藏清单 · {scope}\n')
            fp.write(f'导出时间：{time.strftime("%Y-%m-%d %H:%M")}    共 {len(items)} 首\n')
            fp.write('-' * 40 + '\n')
            for idx, it in enumerate(items, 1):
                fp.write(f"{idx}. {it.get('singers', '')} - {it.get('song_name', '')}\n")
    except Exception as e:
        return jsonify({'error': f'写入文件失败：{e}'}), 500

    if os.name == 'nt':
        try:
            os.startfile(EXPORT_DIR)   # 导出后直接把目录打开给用户看
        except Exception:
            pass

    return jsonify({'ok': True, 'count': len(items), 'scope': scope,
                    'dir': EXPORT_DIR, 'csv': csv_path, 'txt': txt_path})


# ---------------------------------------------------------------------------
# 收藏分享链接：整份收藏（含文件夹分级）压进一条自带数据的链接里，
# 换设备 / 重装后粘进「导入」就能还原，不依赖服务器也不依赖网络
# 链接形如  miui://fav/<base64url(gzip(json))>
# ---------------------------------------------------------------------------
def _share_build():
    with FAV_LOCK:
        store = _fav_load()
    items = []
    for it in store['items']:
        items.append({
            'song_name': it.get('song_name', ''),
            'singers': it.get('singers', ''),
            'album': it.get('album', ''),
            'source': it.get('source', ''),
            'source_id': it.get('source_id', ''),
            'duration': it.get('duration', ''),
            'ext': it.get('ext', ''),
            'file_size': it.get('file_size', ''),
            'cover_url': it.get('cover_url', ''),
            'folder': it.get('folder', ''),
            'added_at': it.get('added_at', 0),
        })
    payload = {
        'v': 1,
        'app': 'M-IUI',
        'at': int(time.time()),
        'folders': [{'id': f.get('id', ''), 'name': f.get('name', '')} for f in store['folders']],
        'items': items,
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    code = base64.urlsafe_b64encode(gzip.compress(raw, 9)).decode('ascii').rstrip('=')
    return payload, code


@app.route('/api/favorites/share')
def api_fav_share():
    payload, code = _share_build()
    if not payload['items']:
        return jsonify({'error': '收藏还是空的，先收藏几首再导出'}), 400
    link = 'miui://fav/' + code
    return jsonify({'ok': True, 'count': len(payload['items']),
                    'folders': len(payload['folders']),
                    'link': link, 'chars': len(link)})


@app.route('/api/favorites/import', methods=['POST'])
def api_fav_import():
    raw = str((request.get_json(force=True, silent=True) or {}).get('link', '') or '').strip()
    if not raw:
        return jsonify({'error': '先粘贴一条分享链接'}), 400

    code = raw
    if '://' in code:
        code = code.split('://', 1)[1]
    code = code.split('/')[-1].split('?')[0].strip()
    code = urllib.parse.unquote(code).replace(' ', '+').rstrip('=')
    try:
        blob = base64.urlsafe_b64decode(code + '=' * (-len(code) % 4))
        data = json.loads(gzip.decompress(blob).decode('utf-8'))
    except Exception:
        return jsonify({'error': '这条链接读不出来，确认一下有没有复制完整'}), 400

    items_in = data.get('items') if isinstance(data, dict) else None
    if not isinstance(items_in, list) or not items_in:
        return jsonify({'error': '链接里没有可导入的歌曲'}), 400

    with FAV_LOCK:
        store = _fav_load()
        name_to_id = {f.get('name'): f.get('id') for f in store['folders'] if f.get('name')}
        old_name = {}
        for f in (data.get('folders') or []):
            if isinstance(f, dict) and f.get('id'):
                old_name[f.get('id')] = str(f.get('name') or '')[:20]
        # 文件夹按「名字」合并，同名就并到一起，不重复建
        for fname in {v for v in old_name.values() if v}:
            if fname not in name_to_id:
                nid = uuid.uuid4().hex[:8]
                store['folders'].append({'id': nid, 'name': fname})
                name_to_id[fname] = nid

        keys = {(i.get('source_id'), i.get('song_name'), i.get('singers')) for i in store['items']}
        added = 0
        for it in items_in:
            if not isinstance(it, dict):
                continue
            song_name = str(it.get('song_name') or '').strip()
            if not song_name:
                continue
            key = (it.get('source_id'), song_name, it.get('singers'))
            if key in keys:
                continue
            ext = str(it.get('ext') or '').lower().lstrip('.')
            store['items'].append({
                'id': uuid.uuid4().hex[:12],
                'source_id': it.get('source_id', ''),
                'source': it.get('source', ''),
                'song_name': song_name,
                'singers': it.get('singers', ''),
                'album': it.get('album', ''),
                'duration': it.get('duration', ''),
                'ext': ext,
                'file_size': it.get('file_size', ''),
                'cover_url': it.get('cover_url', ''),
                'lossless': ext in {'flac', 'wav', 'ape', 'alac'},
                'has_lyric': False,
                'folder': name_to_id.get(old_name.get(it.get('folder'), ''), ''),
                'added_at': it.get('added_at') or time.time(),
            })
            keys.add(key)
            added += 1

        if added:
            _fav_save(store)
        total = len(store['items'])

    return jsonify({'ok': True, 'added': added,
                    'skipped': max(0, len(items_in) - added), 'count': total})


# ---------------------------------------------------------------------------
# 歌单导入（网易云 / QQ 音乐）
# 只取「歌名 + 歌手」清单存下来，播放时再按需回源解析直链（与收藏同一套机制）
# ---------------------------------------------------------------------------
PLAYLIST_PATH = os.path.join(DATA_DIR, 'playlists.json')
PL_LOCK = threading.Lock()
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36')


def _pl_load():
    try:
        with open(PLAYLIST_PATH, 'r', encoding='utf-8') as fp:
            data = json.load(fp)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _pl_save(items, stamp=True):
    if stamp:
        _stamp(items, _pl_load(), time.time())
    tmp = PLAYLIST_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fp:
        json.dump(items, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, PLAYLIST_PATH)


def _parse_playlist_url(text):
    u = (text or '').strip()
    m = re.search(r'https?://[^\s]+', u)
    if m:
        u = m.group(0)
    if 'music.163.com' in u:
        pid = re.search(r'[?&#]id=(\d+)', u) or re.search(r'/playlist/(\d+)', u)
        return ('netease', pid.group(1)) if pid else (None, None)
    if 'qq.com' in u:
        pid = (re.search(r'/playlist/(\w+)', u) or re.search(r'disstid=(\d+)', u)
               or re.search(r'[?&]id=(\d+)', u))
        return ('qq', pid.group(1)) if pid else (None, None)
    return (None, None)


def _netease_song_map(ids, headers):
    """按歌曲 id 批量取详情。
    歌单详情接口未登录只回前 10 首，所以歌单一大就得靠这个接口补齐。"""
    songs = {}
    for i in range(0, len(ids), 100):
        chunk = [str(x) for x in ids[i:i + 100]]
        try:
            r = requests.get('https://music.163.com/api/song/detail',
                             params={'ids': '[' + ','.join(chunk) + ']'},
                             headers=headers, timeout=15)
            for s in (r.json().get('songs') or []):
                if isinstance(s, dict) and s.get('id'):
                    songs[str(s['id'])] = s
        except Exception:
            continue
    return songs


def _import_netease(pid):
    headers = {'User-Agent': UA, 'Referer': 'https://music.163.com/'}
    r = requests.get('https://music.163.com/api/v6/playlist/detail',
                     params={'id': pid, 'n': 1000, 's': 0}, headers=headers, timeout=15)
    data = r.json()
    pl = data.get('playlist') or {}
    if not pl:
        raise RuntimeError('没取到歌单，可能链接无效或歌单为私密')
    raw = pl.get('tracks') or []
    tids = [t.get('id') for t in (pl.get('trackIds') or [])
            if isinstance(t, dict) and t.get('id')]
    # trackIds 是全量清单；tracks 字段未登录时只给前 10 首，短了就用 id 批量回查
    if tids and len(raw) < len(tids):
        detail = _netease_song_map(tids, headers)
        raw = [detail.get(str(tid)) for tid in tids]
        raw = [x for x in raw if isinstance(x, dict)]
    tracks = []
    for t in raw:
        if not isinstance(t, dict):
            continue
        ar = t.get('ar') or t.get('artists') or []
        singers = '、'.join(a.get('name', '') for a in ar if isinstance(a, dict))
        al = t.get('al') or t.get('album') or {}
        tracks.append({'song_name': t.get('name') or '', 'singers': singers,
                       'album': al.get('name', '') if isinstance(al, dict) else '',
                       'duration': t.get('dt') or t.get('duration') or 0})
    return (pl.get('name') or '网易云歌单'), (pl.get('coverImgUrl') or ''), 'netease', tracks


def _import_qq(disstid):
    headers = {'User-Agent': UA, 'Referer': 'https://y.qq.com/'}
    params = {'type': 1, 'json': 1, 'utf8': 1, 'onlysong': 0, 'disstid': disstid,
              'format': 'json', 'g_tk': 5381, 'loginUin': 0, 'hostUin': 0,
              'inCharset': 'utf8', 'outCharset': 'utf-8', 'notice': 0,
              'platform': 'yqq.json', 'needNewCode': 0}
    r = requests.get('https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg',
                     params=params, headers=headers, timeout=15)
    txt = r.text.strip()
    if txt.lower().startswith('callback') and '(' in txt:
        txt = txt[txt.index('(') + 1: txt.rindex(')')]
    data = json.loads(txt)
    cd = (data.get('cdlist') or [None])[0]
    if not cd:
        raise RuntimeError('没取到歌单，可能链接无效或歌单为私密')
    tracks = []
    for s in (cd.get('songlist') or []):
        singers = '、'.join(x.get('name', '') for x in (s.get('singer') or []))
        tracks.append({'song_name': s.get('songname') or s.get('title') or '',
                       'singers': singers,
                       'album': (s.get('album') or {}).get('name', ''),
                       'duration': (s.get('interval') or 0) * 1000})
    return (cd.get('dissname') or 'QQ音乐歌单'), (cd.get('logo') or ''), 'qq', tracks


@app.route('/api/playlists')
def api_pl_list():
    with PL_LOCK:
        items = _pl_load()
    return jsonify([{k: v for k, v in p.items() if k != 'tracks'} for p in items])


@app.route('/api/playlists/import', methods=['POST'])
def api_pl_import():
    data = request.get_json(force=True, silent=True) or {}
    platform, pid = _parse_playlist_url(data.get('url'))
    if not platform:
        return jsonify({'error': '目前支持网易云和 QQ 音乐的歌单链接，例如 https://music.163.com/playlist?id=123456'}), 400
    try:
        if platform == 'netease':
            name, cover, plat, tracks = _import_netease(pid)
        else:
            name, cover, plat, tracks = _import_qq(pid)
    except Exception as exc:
        return jsonify({'error': '导入失败：%s' % exc}), 502
    if not tracks:
        return jsonify({'error': '这个歌单里没有取到歌曲（可能是私密歌单）'}), 404
    entry = {'id': uuid.uuid4().hex[:12], 'name': name, 'platform': plat, 'cover': cover,
             'count': len(tracks), 'created_at': time.time(), 'tracks': tracks}
    with PL_LOCK:
        items = _pl_load()
        items.insert(0, entry)
        _pl_save(items)
    return jsonify({'ok': True, 'playlist': {k: v for k, v in entry.items() if k != 'tracks'}})


@app.route('/api/playlists/<pl_id>')
def api_pl_detail(pl_id):
    with PL_LOCK:
        items = _pl_load()
    pl = next((p for p in items if p.get('id') == pl_id), None)
    if not pl:
        return jsonify({'error': '歌单不存在'}), 404
    return jsonify(pl)


@app.route('/api/playlists/<pl_id>', methods=['DELETE'])
def api_pl_del(pl_id):
    with PL_LOCK:
        items = _pl_load()
        rest = [p for p in items if p.get('id') != pl_id]
        if len(rest) == len(items):
            return jsonify({'error': '歌单不存在'}), 404
        _pl_save(rest)
    return jsonify({'ok': True})


@app.route('/api/playlists/<pl_id>/tracks/<int:idx>/resolve', methods=['POST'])
def api_pl_resolve(pl_id, idx):
    with PL_LOCK:
        items = _pl_load()
    pl = next((p for p in items if p.get('id') == pl_id), None)
    if not pl:
        return jsonify({'error': '歌单不存在'}), 404
    tracks = pl.get('tracks') or []
    if idx < 0 or idx >= len(tracks):
        return jsonify({'error': '曲目不存在'}), 404
    tr = tracks[idx]
    # 咪咕通常最快且最稳，先试它；再试歌单同源；最后兜其它源
    order = ['MiguMusicClient']
    if pl.get('platform') == 'netease':
        order.append('NeteaseMusicClient')
    elif pl.get('platform') == 'qq':
        order.append('QQMusicClient')
    for s in ['NeteaseMusicClient', 'KuwoMusicClient', 'QQMusicClient']:
        if s not in order:
            order.append(s)
    song_info, used = None, None
    for s in order:
        song_info = _resolve_song(s, tr.get('song_name'), tr.get('singers'), timeout=8)
        if song_info is not None:
            used = s
            break
    if song_info is None:
        return jsonify({'error': '《%s》暂时取不到播放地址' % tr.get('song_name')}), 404
    token = REGISTRY.add(song_info, used)
    payload = _track_payload(song_info, token)
    payload['pl_index'] = idx
    payload['pl_name'] = pl.get('name')
    return jsonify(payload)


@app.route('/api/background', methods=['GET'])
def api_bg_get():
    """自定义背景图：?info=1 只问有没有，否则直接吐图。"""
    path = _bg_path()
    if not path:
        if request.args.get('info'):
            return jsonify({'exists': False})
        return jsonify({'error': '还没有设置背景'}), 404
    if request.args.get('info'):
        return jsonify({'exists': True, 'mtime': int(os.path.getmtime(path))})
    return send_from_directory(BG_DIR, os.path.basename(path))


@app.route('/api/background', methods=['POST'])
def api_bg_set():
    f = request.files.get('file')
    if f is None or not f.filename:
        return jsonify({'error': '没有收到图片'}), 400
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in BG_EXTS:
        ext = '.png'
    _bg_clear()
    f.save(os.path.join(BG_DIR, 'bg' + ext))
    return jsonify({'ok': True})


@app.route('/api/background', methods=['DELETE'])
def api_bg_del():
    _bg_clear()
    return jsonify({'ok': True})


# ---------------------------------------------------------------------------
# 跨设备同步：电脑端只负责「读写本地文件 + 存同步状态」，
# 真正跟云端打交道的是页面里的 static/sync.js（与手机端共用同一份逻辑）
# ---------------------------------------------------------------------------
SYNC_STATE_PATH = os.path.join(DATA_DIR, 'sync_state.json')
SYNC_LOCK = threading.Lock()


def _sync_state_load():
    try:
        with open(SYNC_STATE_PATH, 'r', encoding='utf-8') as fp:
            st = json.load(fp)
        return st if isinstance(st, dict) else {}
    except Exception:
        return {}


def _sync_state_save(st):
    tmp = SYNC_STATE_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fp:
        json.dump(st, fp, ensure_ascii=False)
    os.replace(tmp, SYNC_STATE_PATH)


def _keep_recent_backups(path, keep=3):
    """同步写回前会备份一份，这里只留最近几份，免得分分钟堆出一个文件夹。"""
    try:
        d = os.path.dirname(path) or '.'
        base = os.path.basename(path) + '.bak-'
        olds = sorted(n for n in os.listdir(d) if n.startswith(base))
        for n in olds[:-keep]:
            os.remove(os.path.join(d, n))
    except Exception:
        pass


@app.route('/api/sync/export')
def api_sync_export():
    """把本地收藏 / 收藏夹 / 歌单原样交出去（含 updated_at 时间戳）。"""
    fav = _fav_load()
    return jsonify({'favorites': fav['items'], 'folders': fav['folders'],
                    'playlists': _pl_load()})


@app.route('/api/sync/apply', methods=['POST'])
def api_sync_apply():
    """把合并后的结果写回本地。写之前先备份一份，stamp=False 保留原有时间戳。"""
    body = request.get_json(force=True, silent=True) or {}
    items = body.get('favorites')
    playlists = body.get('playlists')
    folders = body.get('folders')
    if items is not None and not isinstance(items, list):
        return jsonify({'ok': False, 'error': 'favorites 必须是数组'}), 400
    if playlists is not None and not isinstance(playlists, list):
        return jsonify({'ok': False, 'error': 'playlists 必须是数组'}), 400

    tag = time.strftime('%Y%m%d-%H%M%S')
    try:
        for p in (FAV_PATH, PLAYLIST_PATH):
            if os.path.exists(p):
                shutil.copy2(p, p + '.bak-' + tag)
                _keep_recent_backups(p, 3)
    except Exception:
        pass

    with FAV_LOCK:
        cur = _fav_load()
        _fav_save({
            'items': items if items is not None else cur['items'],
            'folders': folders if isinstance(folders, list) else cur['folders'],
        }, stamp=False)
    with PL_LOCK:
        if playlists is not None:
            _pl_save(playlists, stamp=False)

    fav = _fav_load()
    return jsonify({'ok': True, 'backup': tag, 'favorites': len(fav['items']),
                    'folders': len(fav['folders']), 'playlists': len(_pl_load())})


@app.route('/api/sync/state', methods=['GET', 'POST'])
def api_sync_state():
    if request.method == 'GET':
        st = _sync_state_load()
        st.pop('token', None)          # 令牌不回传给页面
        return jsonify({'ok': True, 'state': st, 'hasToken': bool(_sync_state_load().get('token'))})
    body = request.get_json(force=True, silent=True) or {}
    with SYNC_LOCK:
        st = _sync_state_load()
        for k in ('repo', 'branch', 'path', 'code', 'rev', 'doc', 'lastAt', 'enabled', 'theme'):
            if k in body:
                st[k] = body[k]
        if body.get('token'):
            st['token'] = body['token']
        if body.get('clearToken'):
            st.pop('token', None)
        _sync_state_save(st)
    return jsonify({'ok': True})


@app.route('/api/sync/token')
def api_sync_token():
    """页面发起同步时向本机要令牌（只在本机 127.0.0.1 上监听）。"""
    return jsonify({'ok': True, 'token': _sync_state_load().get('token') or ''})


# ---------------------------------------------------------------------------
# 自动更新（GitHub Releases）
#   /api/update/check      查最新版本（10 分钟缓存，失败不打扰）
#   /api/update/download   把 Release 里的 exe 下到临时目录
#   /api/update/apply      写批处理：等本进程退出 → 覆盖 exe → 重新拉起
# ---------------------------------------------------------------------------
APP_VERSION = '1.2.23'
GITHUB_REPO = 'LZR-IUI/M-IUI'
UPDATE_TTL = 600
UPDATE_CACHE = {'at': 0.0, 'data': None}
UPDATE_LOCK = threading.Lock()
UPDATE_DIR = os.path.join(tempfile.gettempdir(), 'MIUI_Update')
UPDATE_HEADERS = {'User-Agent': 'M-IUI-Updater', 'Accept': 'application/vnd.github+json'}

# GitHub Release 直链在国内基本连不上，走镜像；镜像顺序即优先级
UPDATE_MIRRORS = ('https://ghfast.top/', 'https://gh-proxy.com/')
UPDATE_PROGRESS = {'stage': 'idle', 'total': 0, 'got': 0, 'started': 0.0, 'src': ''}


def _mirror_urls(url):
    if not url:
        return []
    return [m + url for m in UPDATE_MIRRORS] + [url]


def _download_seq(url, dst, expect=0):
    got = 0
    with requests.get(url, headers={'User-Agent': 'M-IUI-Updater'}, stream=True,
                      timeout=(8, 60), allow_redirects=True) as up:
        if up.status_code not in (200, 206):
            raise RuntimeError('HTTP ' + str(up.status_code))
        total = int(up.headers.get('Content-Length') or 0) or expect
        UPDATE_PROGRESS.update(total=total, got=0)
        with open(dst, 'wb') as fh:
            for chunk in up.iter_content(256 * 1024):
                if chunk:
                    fh.write(chunk)
                    got += len(chunk)
                    UPDATE_PROGRESS['got'] = got
    return got


def _download_par(url, dst, size, threads=6):
    """分块并发：单连接被限速时能快两三倍，坏块单独重试。"""
    BLOCK = 4 * 1024 * 1024
    blocks = []
    off = 0
    while off < size:
        blocks.append((off, min(off + BLOCK - 1, size - 1)))
        off += BLOCK
    with open(dst, 'wb') as fh:
        fh.truncate(size)
    lock = threading.Lock()
    counter = {'n': 0}
    todo = list(blocks)
    fails = []

    def take():
        with lock:
            return todo.pop(0) if todo else None

    def fetch_block(start, end):
        """下完一整块返回 True；中途出错返回 False（已写的字节会从进度里扣掉）。"""
        for attempt in range(6):
            pos, written = start, 0
            try:
                hdr = {'User-Agent': 'M-IUI-Updater', 'Range': f'bytes={pos}-{end}'}
                with requests.get(url, headers=hdr, timeout=(8, 45), stream=True) as up:
                    if up.status_code != 206:
                        raise RuntimeError('不支持分段（' + str(up.status_code) + '）')
                    with open(dst, 'r+b') as fh:
                        fh.seek(pos)
                        for chunk in up.iter_content(128 * 1024):
                            if not chunk:
                                continue
                            if pos + len(chunk) > end + 1:
                                chunk = chunk[:end + 1 - pos]
                            fh.write(chunk)
                            pos += len(chunk)
                            written += len(chunk)
                            with lock:
                                counter['n'] += len(chunk)
                                UPDATE_PROGRESS['got'] = counter['n']
                if pos == end + 1:
                    return True
            except Exception:
                pass
            with lock:
                counter['n'] -= written
                UPDATE_PROGRESS['got'] = max(0, counter['n'])
            time.sleep(0.5 + attempt * 0.8)
        return False

    def worker():
        while True:
            b = take()
            if not b:
                return
            if not fetch_block(*b):
                with lock:
                    fails.append(b)

    for _ in range(2):      # 第二轮只补失败的块
        ths = [threading.Thread(target=worker, daemon=True) for _ in range(threads)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        if not fails:
            break
        with lock:
            todo[:] = list(fails)
            fails.clear()
    if fails:
        raise RuntimeError(f'{len(fails)} 个分块没下下来')
    if os.path.getsize(dst) != size:
        raise RuntimeError('文件大小不对')
    return size


def _download_one(url, dst, expect=0, threads=6):
    size, ranged = 0, False
    try:
        with requests.get(url, headers={'User-Agent': 'M-IUI-Updater', 'Range': 'bytes=0-0'},
                          timeout=(6, 15), stream=True) as probe:
            if probe.status_code == 206:
                cr = probe.headers.get('Content-Range') or ''
                if '/' in cr:
                    try:
                        size = int(cr.rsplit('/', 1)[1])
                    except Exception:
                        size = 0
                ranged = size > 0
            elif probe.status_code == 200:
                size = int(probe.headers.get('Content-Length') or 0)
    except Exception:
        ranged = False
    UPDATE_PROGRESS.update(total=size or expect, got=0)
    if ranged and size >= 8 * 1024 * 1024:
        try:
            return _download_par(url, dst, size, threads)
        except Exception:
            UPDATE_PROGRESS['got'] = 0
    return _download_seq(url, dst, expect)


def _fetch_update(urls, dst, expect=0):
    """按顺序试下载源，全失败才报错。"""
    last = ''
    for url in urls:
        UPDATE_PROGRESS.update(stage='downloading', got=0, total=expect, started=time.time(), src=url)
        try:
            got = _download_one(url, dst, expect)
            if expect and got < expect * 0.98:
                raise RuntimeError(f'只下到 {got}/{expect} 字节')
            if got < 5 * 1024 * 1024:
                raise RuntimeError('文件太小，可能没下完整')
            UPDATE_PROGRESS.update(stage='done', got=got)
            return got
        except Exception as exc:
            last = type(exc).__name__ + ' ' + str(exc)[:80]
            UPDATE_PROGRESS.update(stage='retry', got=0)
            try:
                if os.path.exists(dst):
                    os.remove(dst)
            except Exception:
                pass
    UPDATE_PROGRESS.update(stage='failed')
    raise RuntimeError(last or '所有下载源都失败')


def _ver_key(v):
    """把 1.2.3 / v1.2.3-beta 之类压成可比较的元组。"""
    nums = re.findall(r'\d+', str(v or ''))
    return tuple(int(x) for x in nums[:4]) if nums else (0,)


def _newer(latest, current):
    return _ver_key(latest) > _ver_key(current)


def _cleanup_update_leftovers():
    """上次自动更新留下的备份 exe，启动时清掉。"""
    try:
        if getattr(sys, 'frozen', False):
            old = sys.executable + '.old'
            if os.path.exists(old):
                os.remove(old)
    except Exception:
        pass


_cleanup_update_leftovers()


@app.route('/api/update/check')
def api_update_check():
    force = request.args.get('force') == '1'
    simulate = request.args.get('simulate') or ''
    debug = request.headers.get('X-MIUI-Debug') == '1'
    now = time.time()

    if not simulate:
        with UPDATE_LOCK:
            cached = UPDATE_CACHE['data']
            if cached and not force and now - UPDATE_CACHE['at'] < UPDATE_TTL:
                return jsonify(cached)

    cur = simulate if (simulate and debug) else APP_VERSION
    out = {
        'current': cur,
        'version': APP_VERSION,
        'repo': GITHUB_REPO,
        'has_update': False,
        'error': None,
        'latest': '',
        'notes': '',
        'download': '',
        'size': 0,
        'page': '',
        'published': '',
        'can_apply': bool(getattr(sys, 'frozen', False)) and os.name == 'nt',
    }
    try:
        r = requests.get(f'https://api.github.com/repos/{GITHUB_REPO}/releases/latest',
                         headers=UPDATE_HEADERS, timeout=(4, 8))
        if r.status_code == 404:
            out['error'] = '仓库还没有发布版本'
        elif r.status_code != 200:
            out['error'] = f'GitHub 返回 {r.status_code}'
        else:
            rel = r.json() or {}
            tag = str(rel.get('tag_name') or '').lstrip('vV')
            asset = None
            for a in rel.get('assets') or []:
                if str(a.get('name', '')).lower().endswith('.exe'):
                    asset = a
                    break
            out.update(
                latest=tag,
                notes=(rel.get('body') or '').strip()[:800],
                page=rel.get('html_url') or '',
                download=(asset or {}).get('browser_download_url') or '',
                size=int((asset or {}).get('size') or 0),
                published=rel.get('published_at') or '',
            )
            out['has_update'] = bool(asset) and _newer(tag, cur)
            out['downloads'] = _mirror_urls(out['download'])
            if not asset:
                out['error'] = '这个 Release 里没有 exe'
    except Exception as exc:
        out['error'] = '连不上 GitHub（' + type(exc).__name__ + '）'

    if not simulate:
        with UPDATE_LOCK:
            UPDATE_CACHE.update(at=now, data=out)
    return jsonify(out)


@app.route('/api/update/download', methods=['POST'])
def api_update_download():
    """只允许下本仓库 Release 里的文件，避免变成任意 URL 下载器。"""
    body = request.get_json(silent=True) or {}
    urls = body.get('urls')
    if not isinstance(urls, list):
        urls = _mirror_urls(str(body.get('url') or ''))
    urls = [str(u) for u in urls if str(u)]
    allowed = f'github.com/{GITHUB_REPO}/releases/download/'
    urls = [u for u in urls if allowed in u]
    if not urls:
        return jsonify({'ok': False, 'error': '下载地址不合法'}), 400

    expect = int(body.get('size') or 0)
    os.makedirs(UPDATE_DIR, exist_ok=True)
    dst = os.path.join(UPDATE_DIR, 'M-IUI.new.exe')
    part = dst + '.part'
    try:
        if os.path.exists(part):
            os.remove(part)
        got = _fetch_update(urls, part, expect)
        os.replace(part, dst)
        return jsonify({'ok': True, 'size': got, 'total': expect or got})
    except Exception as exc:
        try:
            if os.path.exists(part):
                os.remove(part)
        except Exception:
            pass
        return jsonify({'ok': False, 'error': '下载出错（' + str(exc)[:120] + '）'})


@app.route('/api/update/progress')
def api_update_progress():
    p = dict(UPDATE_PROGRESS)
    elapsed = time.time() - (p.get('started') or time.time())
    got = p.get('got') or 0
    p['speed'] = int(got / elapsed / 1024) if elapsed > 0.6 and got else 0
    p['percent'] = round(min(got, p['total']) * 100.0 / p['total'], 1) if p.get('total') else 0
    return jsonify(p)


@app.route('/api/update/apply', methods=['POST'])
def api_update_apply():
    if os.name != 'nt' or not getattr(sys, 'frozen', False):
        return jsonify({'ok': False, 'error': '源码模式下不自动替换，直接 git pull 即可'}), 400
    src = os.path.join(UPDATE_DIR, 'M-IUI.new.exe')
    if not os.path.exists(src) or os.path.getsize(src) < 5 * 1024 * 1024:
        return jsonify({'ok': False, 'error': '还没有下载好更新包'}), 400

    target = sys.executable
    ps1 = os.path.join(UPDATE_DIR, 'apply_update.ps1')
    log = os.path.join(UPDATE_DIR, 'apply.log')

    def q(p):
        return p.replace("'", "''")

    content = '\r\n'.join([
        "$ErrorActionPreference = 'SilentlyContinue'",
        f"$src = '{q(src)}'",
        f"$dst = '{q(target)}'",
        f"$log = '{q(log)}'",
        f"$proc = '{q(os.path.splitext(os.path.basename(target))[0])}'",
        'function Note($m) { "$(Get-Date -Format \'HH:mm:ss\') $m" | Out-File -LiteralPath $log -Append -Encoding utf8 }',
        "Note 'start'",
        "while (Get-Process -Name $proc -ErrorAction SilentlyContinue) { Start-Sleep -Milliseconds 600 }",
        "Note 'exited'",
        "$ok = $false",
        'try {',
        '  Copy-Item -LiteralPath $dst -Destination ($dst + ".old") -Force',
        '  Move-Item -LiteralPath $src -Destination $dst -Force',
        '  $ok = $true',
        '  Note "moved"',
        '} catch {',
        '  Note ("fail: " + $_.Exception.Message)',
        '}',
        'if (-not $ok) { Copy-Item -LiteralPath ($dst + ".old") -Destination $dst -Force }',
        'Start-Process -FilePath $dst',
        "Note 'end'",
        '',
    ])
    try:
        with open(ps1, 'w', encoding='utf-8') as fh:
            fh.write(content)
        flags = 0
        if os.name == 'nt':
            # 必须给个隐藏控制台：DETACHED_PROCESS 下 PowerShell 会直接退出，不执行脚本
            flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
        subprocess.Popen(['powershell', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                          '-WindowStyle', 'Hidden', '-File', ps1],
                         cwd=UPDATE_DIR, close_fds=True, creationflags=flags,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        return jsonify({'ok': False, 'error': '替换失败（' + type(exc).__name__ + '）'})

    # 替换脚本在等本进程退出。窗口 destroy 后进程未必真的结束（还有 Flask 线程），
    # 所以给前端一点时间把提示画出来，然后自己了结，交接给脚本。
    def _handover():
        time.sleep(1.5)
        os._exit(0)

    threading.Thread(target=_handover, daemon=True).start()
    return jsonify({'ok': True, 'target': target})


@app.route('/api/_js', methods=['POST'])
def api_js():
    """调试用：在页面里执行一段 JS 并回传结果（排查绑定/渲染问题）。"""
    code = (request.get_json(silent=True) or {}).get('code', '')
    if request.headers.get('X-MIUI-Debug') != '1':
        return jsonify({'ok': False, 'error': 'disabled'}), 403
    if not code:
        return jsonify({'ok': False, 'error': 'empty'})
    try:
        import sys
        # 桌面入口是以 __main__ 运行的 app_gui，直接 import 会得到另一份模块
        main_mod = sys.modules.get('__main__')
        code = (request.get_json(silent=True) or {}).get('code', '')
        target = (request.get_json(silent=True) or {}).get('target') or 'main'
        win = getattr(main_mod, '_lyrics_win' if target == 'lyrics' else '_main_win', None)
        if not win:
            return jsonify({'ok': False, 'error': 'no window'})
        return jsonify({'ok': True, 'result': win.evaluate_js(code)})
    except Exception as e:
        return jsonify({'ok': False, 'error': repr(e)})


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    print(f'\n  🎵  Music player running at  http://127.0.0.1:{port}\n')
    app.run(host='127.0.0.1', port=port, threaded=True, debug=False)







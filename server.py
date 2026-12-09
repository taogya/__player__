#!/usr/bin/env python3
"""USB Music Player のローカルサーバー

このファイルの1つ上のフォルダ（music/）を音楽ライブラリとして配信します。
- 曲リストはページを開くたびに走査して作ります。
- 音量・ダイナミックレンジ・波形・形式は ffmpeg / ffprobe で裏で解析し、
  data/analysis.json に保存します（新しい曲・変わった曲だけ解析）。
- お気に入り・再生回数は data/userdata.json に保存します。
- アルバムのジャケットは1曲目の埋め込み画像から作り、data/covers/ にキャッシュします。
外部ライブラリは使いません（Python 3.8 以降の標準ライブラリのみ）。
"""
import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLAYER_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(PLAYER_DIR)
DATA_DIR = os.path.join(PLAYER_DIR, 'data')
ANALYSIS_FILE = os.path.join(DATA_DIR, 'analysis.json')
USER_FILE = os.path.join(DATA_DIR, 'userdata.json')
COVER_DIR = os.path.join(DATA_DIR, 'covers')
COVER_PX = 300
COVER_NAMES = ('cover', 'folder', 'front', 'album')

ANALYSIS_VERSION = 1
WAVE_N = 48
AUDIO_EXT = {'mp3', 'm4a', 'aac', 'mp4', 'wav', 'ogg', 'oga', 'opus', 'flac',
             'webm', 'aif', 'aiff', 'wma', 'ape', 'alac'}
SKIP_DIRS = {'$RECYCLE.BIN', 'System Volume Information', os.path.basename(PLAYER_DIR)}
MIME = {
    'mp3': 'audio/mpeg', 'm4a': 'audio/mp4', 'mp4': 'audio/mp4', 'alac': 'audio/mp4',
    'aac': 'audio/aac', 'wav': 'audio/wav', 'ogg': 'audio/ogg', 'oga': 'audio/ogg',
    'opus': 'audio/ogg', 'flac': 'audio/flac', 'webm': 'audio/webm',
    'aif': 'audio/aiff', 'aiff': 'audio/aiff', 'wma': 'audio/x-ms-wma', 'ape': 'audio/ape',
    'html': 'text/html; charset=utf-8', 'js': 'text/javascript; charset=utf-8',
    'css': 'text/css; charset=utf-8', 'json': 'application/json; charset=utf-8',
    'png': 'image/png', 'svg': 'image/svg+xml',
}


def find_tool(name):
    extra = ['/opt/homebrew/bin', '/usr/local/bin', '/usr/bin']
    return shutil.which(name, path=os.pathsep.join([os.environ.get('PATH', '')] + extra))


FFMPEG = find_tool('ffmpeg')
FFPROBE = find_tool('ffprobe')


def write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


# ---------------------------------------------------------------- 走査
def scan_library():
    out = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if not d.startswith('.') and d not in SKIP_DIRS]
        for name in filenames:
            if name.startswith('.') or '.' not in name:
                continue
            if name.rsplit('.', 1)[1].lower() not in AUDIO_EXT:
                continue
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = os.path.relpath(full, ROOT).replace(os.sep, '/')
            out.append((rel, st.st_size, int(st.st_mtime)))
    out.sort()
    return out


# ---------------------------------------------------------------- 解析
RE_FRAME = re.compile(r'\bt:\s*([\d.]+)\s.*?\bM:\s*(-?[\d.]+|-?inf)')
RE_NUM = re.compile(r'(-?[\d.]+|-?inf)')


def _num(s):
    m = RE_NUM.search(s)
    if not m:
        return None
    v = m.group(1)
    return None if 'inf' in v else float(v)


def analyze_file(rel):
    full = os.path.join(ROOT, rel)
    res = {'v': ANALYSIS_VERSION}

    # 形式（デコードしないので速い）
    if FFPROBE:
        try:
            r = subprocess.run(
                [FFPROBE, '-v', 'error', '-select_streams', 'a:0',
                 '-show_entries', 'stream=codec_name,sample_rate,channels,bit_rate:format=duration,bit_rate',
                 '-of', 'json', full],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
            j = json.loads(r.stdout or b'{}')
            s = (j.get('streams') or [{}])[0]
            fm = j.get('format') or {}
            br = s.get('bit_rate') or fm.get('bit_rate')
            res['codec'] = s.get('codec_name')
            res['sr'] = int(s['sample_rate']) if s.get('sample_rate') else None
            res['ch'] = s.get('channels')
            res['br'] = round(int(br) / 1000) if br else None
            res['dur'] = round(float(fm['duration']), 2) if fm.get('duration') else None
        except Exception:
            pass

    # ラウドネス・LRA・ピーク・波形（1回のデコード）
    if not FFMPEG:
        res['err'] = 'noffmpeg'
        return res
    cmd = [FFMPEG, '-nostdin', '-hide_banner', '-nostats', '-i', full,
           '-map', '0:a:0', '-af', 'ebur128=peak=sample', '-f', 'null', '-']
    if os.name == 'posix' and shutil.which('nice'):
        cmd = ['nice', '-n', '10'] + cmd
    frames = []
    summary = False
    section = None
    I = LRA = PK = None
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        killer = threading.Timer(900, p.kill)
        killer.start()
        try:
            for raw in p.stderr:
                line = raw.decode('utf-8', 'replace')
                if not summary:
                    m = RE_FRAME.search(line)
                    if m:
                        t = float(m.group(1))
                        mv = m.group(2)
                        frames.append((t, -120.0 if 'inf' in mv else float(mv)))
                    elif 'Summary:' in line:
                        summary = True
                    continue
                s = line.strip()
                if s.startswith('Integrated loudness'):
                    section = 'I'
                elif s.startswith('Loudness range'):
                    section = 'LRA'
                elif s.startswith('Sample peak') or s.startswith('True peak'):
                    section = 'PK'
                elif s.startswith('I:') and section == 'I':
                    I = _num(s[2:])
                elif s.startswith('LRA:') and section == 'LRA':
                    LRA = _num(s[4:])
                elif s.startswith('Peak:') and section == 'PK':
                    PK = _num(s[5:])
            p.wait()
        finally:
            killer.cancel()
    except Exception:
        res['err'] = 'ffmpeg'
        return res

    if I is None or not frames:
        res['err'] = 'decode'
        return res
    res['lufs'] = round(I, 1)
    res['lra'] = round(LRA, 1) if LRA is not None else None
    res['peak'] = round(PK, 1) if PK is not None else None
    end = frames[-1][0]
    if not res.get('dur'):
        res['dur'] = round(end, 2)
    # 波形：区間ごとのモーメンタリーラウドネス（エネルギー平均）
    sums = [0.0] * WAVE_N
    cnts = [0] * WAVE_N
    for t, mv in frames:
        k = min(WAVE_N - 1, int(t / end * WAVE_N)) if end > 0 else 0
        if mv > -70:
            sums[k] += 10 ** (mv / 10)
        cnts[k] += 1
    wave = []
    for k in range(WAVE_N):
        if cnts[k] and sums[k] > 0:
            wave.append(round(10 * math.log10(sums[k] / cnts[k]), 1))
        else:
            wave.append(-70.0)
    res['wave'] = wave
    return res


class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.analysis = read_json(ANALYSIS_FILE, {})
        if not isinstance(self.analysis, dict):
            self.analysis = {}
        self.seq = 0
        self.log = []          # (seq, rel)
        self.dirty = 0
        self.last_save = time.time()

    def valid(self, rel, size, mtime):
        a = self.analysis.get(rel)
        return bool(a) and a.get('size') == size and a.get('mtime') == mtime and a.get('v') == ANALYSIS_VERSION

    def put(self, rel, res):
        with self.lock:
            self.analysis[rel] = res
            self.seq += 1
            self.log.append((self.seq, rel))
            self.dirty += 1
        self.maybe_save()

    def since(self, seq):
        with self.lock:
            rels = {r for s, r in self.log if s > seq}
            return self.seq, {r: self.analysis[r] for r in rels if r in self.analysis}

    def prune(self, keep):
        with self.lock:
            for k in [k for k in self.analysis if k not in keep]:
                del self.analysis[k]
                self.dirty += 1

    def maybe_save(self, force=False):
        with self.lock:
            if not self.dirty:
                return
            if not force and self.dirty < 100 and time.time() - self.last_save < 20:
                return
            snapshot = dict(self.analysis)
            self.dirty = 0
            self.last_save = time.time()
        write_json_atomic(ANALYSIS_FILE, snapshot)


class Analyzer:
    def __init__(self, store, jobs):
        self.store = store
        self.pool = ThreadPoolExecutor(max_workers=jobs)
        self.pending = set()
        self.lock = threading.Lock()
        self.done_session = 0

    def enqueue(self, items):
        for rel, size, mtime in items:
            with self.lock:
                if rel in self.pending:
                    continue
                self.pending.add(rel)
            self.pool.submit(self._run, rel, size, mtime)

    def _run(self, rel, size, mtime):
        try:
            res = analyze_file(rel)
        except Exception:
            res = {'v': ANALYSIS_VERSION, 'err': 'exception'}
        res['size'] = size
        res['mtime'] = mtime
        self.store.put(rel, res)
        with self.lock:
            self.pending.discard(rel)
            self.done_session += 1

    def status(self):
        with self.lock:
            return {'pending': len(self.pending), 'done': self.done_session,
                    'ffmpeg': bool(FFMPEG)}


# ---------------------------------------------------------------- ジャケット
# アルバムの1曲目に埋め込まれた画像を、COVER_PX 四方に縮めて data/covers/ にキャッシュする。
# 埋め込みがなければ、同じフォルダの cover.jpg などを使う。どちらもなければ「なし」を覚えておく。
COVER_SEM = threading.Semaphore(2)     # ffmpeg を同時に走らせすぎない
COVER_LOCKS = {}
COVER_LOCKS_LOCK = threading.Lock()


def _cover_lock(key):
    with COVER_LOCKS_LOCK:
        return COVER_LOCKS.setdefault(key, threading.Lock())


def _ffmpeg_thumb(args, out):
    tmp = out + '.tmp.jpg'
    cmd = [FFMPEG, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y'] + args + [
        '-frames:v', '1', '-vf',
        "scale='min(%d,iw)':'min(%d,ih)':force_original_aspect_ratio=decrease" % (COVER_PX, COVER_PX),
        '-q:v', '4', tmp]
    try:
        with COVER_SEM:
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        if r.returncode == 0 and os.path.getsize(tmp) > 0:
            os.replace(tmp, out)
            return True
    except Exception:
        pass
    try:
        os.remove(tmp)
    except OSError:
        pass
    return False


def folder_image(dirpath):
    try:
        names = os.listdir(dirpath)
    except OSError:
        return None
    for want in COVER_NAMES:
        for n in names:
            stem, _, ext = n.rpartition('.')
            if stem.lower() == want and ext.lower() in ('jpg', 'jpeg', 'png'):
                return os.path.join(dirpath, n)
    return None


def cover_for(rel):
    """曲 rel のジャケット画像のパスを返す（なければ None）。"""
    full = os.path.realpath(os.path.join(ROOT, rel))
    root_real = os.path.realpath(ROOT)
    if not full.startswith(root_real + os.sep) or not os.path.isfile(full) or not FFMPEG:
        return None
    st = os.stat(full)
    key = hashlib.sha1(('%s\0%d\0%d' % (rel, st.st_size, int(st.st_mtime))).encode('utf-8')).hexdigest()
    out = os.path.join(COVER_DIR, key + '.jpg')
    none = os.path.join(COVER_DIR, key + '.none')
    with _cover_lock(key):
        if os.path.exists(out):
            return out
        if os.path.exists(none):
            return None
        os.makedirs(COVER_DIR, exist_ok=True)
        ok = _ffmpeg_thumb(['-i', full, '-map', '0:v:0?', '-an'], out)
        if not ok:
            img = folder_image(os.path.dirname(full))
            ok = bool(img) and _ffmpeg_thumb(['-i', img], out)
        if ok:
            return out
        open(none, 'w').close()
        return None


STORE = None
ANALYZER = None
USER_LOCK = threading.Lock()


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = 'USBMusicPlayer/1'

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _error(self, code, msg=''):
        body = msg.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(u.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if path == '/':
                self.send_response(302)
                self.send_header('Location', '/__player__/player.html')
                self.send_header('Content-Length', '0')
                self.end_headers()
            elif path == '/favicon.ico':
                self.send_response(204)
                self.end_headers()
            elif path == '/api/ping':
                self._json({'app': 'usbplayer'})
            elif path == '/api/library':
                self.api_library()
            elif path == '/api/analysis':
                seq, items = STORE.since(int((q.get('since') or ['0'])[0]))
                self._json({'seq': seq, 'items': items, 'status': ANALYZER.status()})
            elif path == '/api/userdata':
                with USER_LOCK:
                    self._json(read_json(USER_FILE, {}))
            elif path == '/api/cover':
                img = cover_for((q.get('p') or [''])[0])
                if not img:
                    return self._error(404, 'no cover')
                with open(img, 'rb') as f:
                    body = f.read()
                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'max-age=86400')
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(body)
            elif path.startswith('/m/'):
                self.send_file(ROOT, path[3:], audio=True)
            elif path.startswith('/__player__/'):
                rel = path[len('/__player__/'):]
                if rel.startswith('data/'):
                    return self._error(403)
                self.send_file(PLAYER_DIR, rel)
            else:
                self._error(404, 'not found')
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_PUT(self):
        if urllib.parse.urlsplit(self.path).path != '/api/userdata':
            return self._error(404)
        n = int(self.headers.get('Content-Length') or 0)
        if n > 50 * 1024 * 1024:
            return self._error(413)
        try:
            obj = json.loads(self.rfile.read(n).decode('utf-8'))
            if not isinstance(obj, dict):
                raise ValueError
        except Exception:
            return self._error(400, 'bad json')
        with USER_LOCK:
            write_json_atomic(USER_FILE, obj)
        self._json({'ok': True})

    do_POST = do_PUT

    def do_PATCH(self):
        """変わったところだけを書き込む（古いタブが他の項目を上書きしないように）。
        {"put": {キー: 値}, "set": {キー: {サブキー: 値}}, "del": {キー: [サブキー, …]}}"""
        if urllib.parse.urlsplit(self.path).path != '/api/userdata':
            return self._error(404)
        n = int(self.headers.get('Content-Length') or 0)
        if n > 50 * 1024 * 1024:
            return self._error(413)
        try:
            patch = json.loads(self.rfile.read(n).decode('utf-8'))
            if not isinstance(patch, dict):
                raise ValueError
        except Exception:
            return self._error(400, 'bad json')
        with USER_LOCK:
            data = read_json(USER_FILE, {})
            if not isinstance(data, dict):
                data = {}
            for k, v in (patch.get('put') or {}).items():
                data[k] = v
            for k, subs in (patch.get('set') or {}).items():
                if not isinstance(data.get(k), dict):
                    data[k] = {}
                data[k].update(subs)
            for k, subs in (patch.get('del') or {}).items():
                if isinstance(data.get(k), dict):
                    for s in subs:
                        data[k].pop(s, None)
            write_json_atomic(USER_FILE, data)
        self._json({'ok': True})

    def api_library(self):
        files = scan_library()
        keep = {f[0] for f in files}
        STORE.prune(keep)
        todo = [f for f in files if not STORE.valid(*f)]
        ANALYZER.enqueue(todo)
        seq, _ = STORE.since(10 ** 12)
        with STORE.lock:
            analysis = {f[0]: STORE.analysis[f[0]] for f in files if f[0] in STORE.analysis
                        and STORE.analysis[f[0]].get('size') == f[1]
                        and STORE.analysis[f[0]].get('mtime') == f[2]}
        self._json({
            'root': os.path.basename(ROOT),
            'tracks': [f[0] for f in files],
            'analysis': analysis,
            'seq': seq,
            'status': ANALYZER.status(),
        })

    def send_file(self, base, rel, audio=False):
        full = os.path.realpath(os.path.join(base, rel))
        base_real = os.path.realpath(base)
        if not (full == base_real or full.startswith(base_real + os.sep)) or not os.path.isfile(full):
            return self._error(404, 'not found')
        ext = full.rsplit('.', 1)[-1].lower() if '.' in full else ''
        ctype = MIME.get(ext, 'application/octet-stream')
        size = os.path.getsize(full)
        start, end, code = 0, size - 1, 200
        rng = self.headers.get('Range')
        if rng:
            m = re.match(r'bytes=(\d*)-(\d*)$', rng.strip())
            if m:
                s, e = m.groups()
                if s == '' and e:
                    start = max(0, size - int(e))
                else:
                    start = int(s or 0)
                    if e:
                        end = min(int(e), size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header('Content-Range', 'bytes */%d' % size)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(length))
        self.send_header('Accept-Ranges', 'bytes')
        if code == 206:
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
        self.send_header('Cache-Control', 'no-cache' if not audio else 'max-age=3600')
        self.end_headers()
        if self.command == 'HEAD':
            return
        with open(full, 'rb') as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


def main():
    global STORE, ANALYZER
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=8765)
    ap.add_argument('--open', default='', help='起動後にChromeで開くURL')
    ap.add_argument('--jobs', type=int, default=max(1, (os.cpu_count() or 2) - 1))
    args = ap.parse_args()

    STORE = Store()
    ANALYZER = Analyzer(STORE, args.jobs)
    try:
        httpd = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    except OSError:
        print('ポート %d が使用中のため起動できませんでした。' % args.port)
        sys.exit(1)
    httpd.daemon_threads = True

    print('音楽フォルダ: %s' % ROOT)
    if not FFMPEG:
        print('※ ffmpeg が見つからないため、音量などの解析は行いません（brew install ffmpeg）')
    print('プレイヤー: http://127.0.0.1:%d/' % args.port)
    print('このウィンドウを閉じるか Ctrl+C でプレイヤーを停止します。')

    if args.open:
        def opener():
            time.sleep(0.3)
            if sys.platform == 'darwin':
                r = subprocess.run(['open', '-a', 'Google Chrome', args.open])
                if r.returncode != 0:
                    subprocess.run(['open', args.open])
            else:
                import webbrowser
                webbrowser.open(args.open)
        threading.Thread(target=opener, daemon=True).start()

    def reporter():
        last = None
        while True:
            time.sleep(3)
            STORE.maybe_save()
            st = ANALYZER.status()
            cur = (st['pending'], st['done'])
            if cur != last and (st['pending'] or last and last[0]):
                if st['pending']:
                    print('\r  解析中… 残り %d 曲（このセッションで %d 曲完了）    ' % cur, end='', flush=True)
                else:
                    print('\r  解析が完了しました（%d 曲）                         ' % st['done'], flush=True)
                last = cur
    threading.Thread(target=reporter, daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        print('\n停止しています…')
        STORE.maybe_save(force=True)
        ANALYZER.pool.shutdown(wait=False, cancel_futures=True) if sys.version_info >= (3, 9) else None
        os._exit(0)


if __name__ == '__main__':
    main()

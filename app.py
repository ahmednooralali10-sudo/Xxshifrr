# -*- coding: utf-8 -*-
"""XORE FILE MANAGER V2 - private, single-admin project workspace for Render."""
import os, io, re, json, time, uuid, shutil, zipfile, tarfile, sqlite3, threading, subprocess, signal, hashlib, tempfile, socket, urllib.request, urllib.error, urllib.parse
from pathlib import Path
from functools import wraps
from contextlib import contextmanager
from urllib.parse import urlparse
from flask import Flask, request, jsonify, session, redirect, render_template_string, send_file, abort, Response
from werkzeug.utils import secure_filename

try:
    import py7zr
except Exception:
    py7zr = None
try:
    import rarfile
except Exception:
    rarfile = None
try:
    import resource
except Exception:
    resource = None

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get('DATA_DIR', str(APP_DIR / 'data'))).resolve()
WORKSPACE = DATA_DIR / 'workspace'
DB_PATH = DATA_DIR / 'xore.sqlite3'
WORKSPACE.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)

SECRET_KEY = os.environ.get('SECRET_KEY', 'CHANGE_ME_TO_A_LONG_RANDOM_SECRET')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'CHANGE_ME_NOW')
MAX_UPLOAD_MB = int(os.environ.get('MAX_UPLOAD_MB', '500'))
MAX_PROJECT_MB = int(os.environ.get('MAX_PROJECT_MB', '900'))
MAX_FILE_EDIT_MB = int(os.environ.get('MAX_FILE_EDIT_MB', '3'))
MAX_ACTIVE_JOBS = int(os.environ.get('MAX_ACTIVE_JOBS', '3'))
JOB_MEMORY_MB = int(os.environ.get('JOB_MEMORY_MB', '256'))
JOB_CPU_SECONDS = int(os.environ.get('JOB_CPU_SECONDS', '180'))
JOB_WALL_SECONDS = int(os.environ.get('JOB_WALL_SECONDS', '3600'))
INSTALL_TIMEOUT = int(os.environ.get('INSTALL_TIMEOUT', '240'))
COMMAND_TIMEOUT = int(os.environ.get('COMMAND_TIMEOUT', '45'))
MAX_LOG_CHARS = int(os.environ.get('MAX_LOG_CHARS', '150000'))

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD_MB * 1024 * 1024
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('COOKIE_SECURE', '1') == '1'

LOCK = threading.RLock()
PROCESSES = {}  # in-memory handles; durable status/logs live in SQLite


@contextmanager
def db():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db():
    with db() as con:
        con.executescript('''
        CREATE TABLE IF NOT EXISTS jobs(
          id TEXT PRIMARY KEY, project TEXT NOT NULL, entry TEXT NOT NULL,
          status TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
          log TEXT NOT NULL DEFAULT '', exit_code INTEGER, pid INTEGER,
          slug TEXT, port INTEGER
        );
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        ''')
        # Processes cannot survive a Render deploy/restart. Preserve their logs and mark them honestly.
        con.execute("UPDATE jobs SET status='interrupted', updated=? WHERE status='running'", (time.time(),))
        cols = {r['name'] for r in con.execute('PRAGMA table_info(jobs)').fetchall()}
        if 'slug' not in cols: con.execute('ALTER TABLE jobs ADD COLUMN slug TEXT')
        if 'port' not in cols: con.execute('ALTER TABLE jobs ADD COLUMN port INTEGER')


def require_login(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get('authenticated'):
            if request.path.startswith('/api/'):
                return jsonify(error='يلزم تسجيل الدخول'), 401
            return redirect('/')
        return fn(*args, **kwargs)
    return wrapped


def clean_rel(value):
    value = str(value or '').replace('\\', '/').strip()
    if '\x00' in value:
        raise ValueError('مسار غير صالح')
    while value.startswith('./'):
        value = value[2:]
    return value.strip('/')


def safe_path(value=''):
    rel = clean_rel(value)
    target = (WORKSPACE / rel).resolve()
    if target != WORKSPACE and WORKSPACE not in target.parents:
        raise ValueError('المسار خارج مساحة العمل')
    return target


def rel_path(path):
    return path.resolve().relative_to(WORKSPACE).as_posix()


def project_size(path):
    total = 0
    for p in path.rglob('*'):
        try:
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def ensure_project_budget(path, extra=0):
    size = project_size(path) + extra
    if size > MAX_PROJECT_MB * 1024 * 1024:
        raise ValueError(f'حجم المشروع سيتجاوز الحد المحدد ({MAX_PROJECT_MB}MB)')


def append_log(job_id, text):
    if not text:
        return
    with db() as con:
        row = con.execute('SELECT log FROM jobs WHERE id=?', (job_id,)).fetchone()
        if not row:
            return
        updated = (row['log'] + text)[-MAX_LOG_CHARS:]
        con.execute('UPDATE jobs SET log=?, updated=? WHERE id=?', (updated, time.time(), job_id))


def set_job(job_id, **fields):
    if not fields:
        return
    fields['updated'] = time.time()
    keys = list(fields)
    with db() as con:
        con.execute('UPDATE jobs SET ' + ','.join(k+'=?' for k in keys) + ' WHERE id=?',
                    [fields[k] for k in keys] + [job_id])


def active_jobs():
    with db() as con:
        return con.execute("SELECT * FROM jobs WHERE status='running' ORDER BY created DESC").fetchall()


def linux_limits():
    """Apply inherited per-process limits on Linux. These are guardrails, not a VM/container."""
    if not resource:
        return
    try:
        memory = JOB_MEMORY_MB * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        resource.setrlimit(resource.RLIMIT_CPU, (JOB_CPU_SECONDS, JOB_CPU_SECONDS + 10))
        file_bytes = 128 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_FSIZE, (file_bytes, file_bytes))
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
        if hasattr(resource, 'RLIMIT_CORE'):
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        if hasattr(resource, 'RLIMIT_NPROC'):
            resource.setrlimit(resource.RLIMIT_NPROC, (32, 32))
    except Exception:
        pass


def limited_command(args):
    # Prefer util-linux prlimit (safer than preexec_fn inside a threaded web server).
    prlimit = shutil.which('prlimit')
    if prlimit and os.name == 'posix':
        mem = JOB_MEMORY_MB * 1024 * 1024
        return [prlimit, f'--as={mem}', f'--cpu={JOB_CPU_SECONDS}:{JOB_CPU_SECONDS + 10}',
                '--fsize=134217728:134217728', '--nofile=128:128', '--', *args], None
    return args, (linux_limits if resource and os.name == 'posix' else None)


def run_capture(args, cwd, timeout, limits=True):
    preexec = None
    if limits:
        args, preexec = limited_command(args)
    return subprocess.run(args, cwd=str(cwd), capture_output=True, text=True,
                          errors='replace', timeout=timeout, preexec_fn=preexec)


def wall_watchdog(job_id, proc, wall_started):
    while proc.poll() is None:
        if time.time() - wall_started > JOB_WALL_SECONDS:
            append_log(job_id, '\n[XORE] تم إيقاف المشروع لتجاوز مدة التشغيل المسموحة.\n')
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                try: proc.terminate()
                except Exception: pass
            return
        time.sleep(2)


def reader(job_id, proc, wall_started):
    try:
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            append_log(job_id, line)
        code = proc.wait(timeout=8)
    except Exception as exc:
        code = -1
        append_log(job_id, f'\n[XORE] خطأ في متابعة العملية: {exc}\n')
    with db() as con:
        row = con.execute('SELECT status FROM jobs WHERE id=?', (job_id,)).fetchone()
    was_stopped = bool(row and row['status'] == 'stopped')
    status = 'stopped' if was_stopped or code == 0 else 'error'
    set_job(job_id, status=status, exit_code=code, pid=None)
    append_log(job_id, f'\n[XORE] انتهت العملية برمز خروج {code}.\n')
    with LOCK:
        PROCESSES.pop(job_id, None)


def safe_extract(archive, dest):
    dest.mkdir(parents=True, exist_ok=True)
    name = archive.name.lower()
    if name.endswith('.zip'):
        with zipfile.ZipFile(archive) as z:
            infos = z.infolist()
            if len(infos) > 20000:
                raise ValueError('الأرشيف يحتوي عناصر كثيرة جداً')
            expanded = sum(i.file_size for i in infos)
            if expanded > MAX_PROJECT_MB * 1024 * 1024:
                raise ValueError('الحجم بعد فك الضغط يتجاوز حد المشروع')
            for i in infos:
                target = (dest / i.filename).resolve()
                if target != dest and dest not in target.parents:
                    raise ValueError('الأرشيف يحتوي مساراً غير آمن')
                if i.is_dir():
                    (dest / i.filename).mkdir(parents=True, exist_ok=True)
                else:
                    (dest / i.filename).parent.mkdir(parents=True, exist_ok=True)
                    with z.open(i) as src, open(dest / i.filename, 'wb') as out:
                        shutil.copyfileobj(src, out)
    elif name.endswith(('.tar', '.tar.gz', '.tgz', '.tar.bz2', '.tbz2', '.tar.xz')):
        with tarfile.open(archive, 'r:*') as tf:
            members = tf.getmembers()
            if len(members) > 20000 or sum(max(0, m.size) for m in members) > MAX_PROJECT_MB * 1024 * 1024:
                raise ValueError('الأرشيف يتجاوز حدود الاستخراج')
            for m in members:
                target = (dest / m.name).resolve()
                if target != dest and dest not in target.parents:
                    raise ValueError('الأرشيف يحتوي مساراً غير آمن')
                if m.issym() or m.islnk() or m.isdev():
                    raise ValueError('روابط وأجهزة الأرشيف غير مسموحة')
            tf.extractall(dest, filter='data')
    elif name.endswith('.7z'):
        if not py7zr:
            raise ValueError('دعم 7Z غير مثبت')
        with py7zr.SevenZipFile(archive, 'r') as z:
            names = z.getnames()
            if len(names) > 20000:
                raise ValueError('الأرشيف يحتوي عناصر كثيرة جداً')
            for n in names:
                target = (dest / n).resolve()
                if target != dest and dest not in target.parents:
                    raise ValueError('الأرشيف يحتوي مساراً غير آمن')
            z.extractall(dest)
    elif name.endswith('.rar'):
        if not rarfile:
            raise ValueError('دعم RAR غير مثبت')
        with rarfile.RarFile(archive) as rf:
            for info in rf.infolist():
                target = (dest / info.filename).resolve()
                if target != dest and dest not in target.parents:
                    raise ValueError('الأرشيف يحتوي مساراً غير آمن')
            rf.extractall(dest)
    else:
        raise ValueError('صيغة غير مدعومة')


def valid_github_url(url):
    parsed = urlparse(url)
    if parsed.scheme != 'https' or parsed.hostname not in ('github.com', 'www.github.com'):
        return False
    if parsed.username or parsed.password:
        return False
    return bool(re.match(r'^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?/?$', parsed.path))


def project_folder(value):
    p = safe_path(value)
    if not p.is_dir() or p == WORKSPACE:
        raise ValueError('المجلد غير موجود أو غير صالح')
    return p


@app.get('/')
def home():
    return render_template_string(PAGE)


@app.post('/api/login')
def login():
    if not request.is_json or request.json.get('password') != ADMIN_PASSWORD:
        return jsonify(error='كلمة المرور غير صحيحة'), 403
    session['authenticated'] = True
    return jsonify(ok=True)


@app.get('/api/me')
@require_login
def me():
    return jsonify(ok=True)


@app.post('/api/logout')
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get('/api/list')
@require_login
def list_files():
    try:
        folder = safe_path(request.args.get('path', ''))
        if not folder.is_dir():
            return jsonify(error='المجلد غير موجود'), 404
        items = []
        for p in sorted(folder.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if p.name == '.git' or p.name == '.venv':
                continue
            st = p.stat()
            items.append({'name': p.name, 'path': rel_path(p), 'dir': p.is_dir(),
                          'size': st.st_size if p.is_file() else 0, 'modified': int(st.st_mtime)})
        return jsonify(items=items, path=clean_rel(request.args.get('path', '')),
                       workspace_bytes=project_size(WORKSPACE), max_project_mb=MAX_PROJECT_MB)
    except Exception as e:
        return jsonify(error=str(e)), 400


@app.post('/api/upload')
@require_login
def upload():
    f = request.files.get('file')
    if not f:
        return jsonify(error='اختر ملفاً أولاً'), 400
    try:
        folder = safe_path(request.form.get('path', ''))
        folder.mkdir(parents=True, exist_ok=True)
        name = secure_filename(f.filename or '')
        if not name:
            return jsonify(error='اسم الملف غير صالح'), 400
        target = folder / name
        if target.exists():
            return jsonify(error='يوجد ملف بالاسم نفسه'), 409
        tmp = target.with_name(target.name + '.uploading')
        f.save(tmp)
        ensure_project_budget(WORKSPACE)
        tmp.replace(target)
        return jsonify(ok=True, path=rel_path(target))
    except Exception as e:
        try:
            if 'tmp' in locals(): tmp.unlink(missing_ok=True)
        except Exception: pass
        return jsonify(error=str(e)), 400


@app.post('/api/extract')
@require_login
def extract():
    f = request.files.get('file')
    if not f:
        return jsonify(error='اختر أرشيفاً'), 400
    temp = DATA_DIR / (uuid.uuid4().hex + '_' + secure_filename(f.filename or 'archive'))
    try:
        folder = safe_path(request.form.get('path', ''))
        folder.mkdir(parents=True, exist_ok=True)
        f.save(temp)
        dest_name = secure_filename(Path(f.filename).stem) or 'extracted'
        dest = folder / dest_name
        if dest.exists():
            return jsonify(error='مجلد الاستخراج موجود مسبقاً'), 409
        safe_extract(temp, dest)
        ensure_project_budget(WORKSPACE)
        return jsonify(ok=True, path=rel_path(dest))
    except Exception as e:
        if 'dest' in locals() and dest.exists(): shutil.rmtree(dest, ignore_errors=True)
        return jsonify(error=str(e)), 400
    finally:
        temp.unlink(missing_ok=True)


@app.post('/api/clone')
@require_login
def clone_repo():
    d = request.get_json(silent=True) or {}
    url, branch = str(d.get('url', '')).strip(), str(d.get('branch', '')).strip()
    name = secure_filename(d.get('name') or Path(urlparse(url).path).stem.replace('.git', ''))
    if not valid_github_url(url):
        return jsonify(error='استخدم رابط مستودع GitHub عام بصيغة HTTPS صحيحة'), 400
    if not name or name in ('.', '..'):
        return jsonify(error='اسم المشروع غير صالح'), 400
    if branch and not re.fullmatch(r'[A-Za-z0-9._/-]{1,120}', branch):
        return jsonify(error='اسم الفرع غير صالح'), 400
    dest = safe_path(name)
    if dest.exists(): return jsonify(error='يوجد مشروع بهذا الاسم مسبقاً'), 409
    try:
        args = ['git', 'clone', '--depth', '1', '--single-branch']
        if branch: args += ['--branch', branch]
        args += [url, str(dest)]
        result = subprocess.run(args, cwd=str(WORKSPACE), capture_output=True, text=True, timeout=240)
        if result.returncode:
            shutil.rmtree(dest, ignore_errors=True)
            return jsonify(error=(result.stderr or result.stdout)[-5000:] or 'فشل الاستنساخ'), 400
        if project_size(WORKSPACE) > MAX_PROJECT_MB * 1024 * 1024:
            shutil.rmtree(dest, ignore_errors=True)
            return jsonify(error=f'مساحة المشاريع تجاوزت الحد المحدد ({MAX_PROJECT_MB}MB)'), 413
        return jsonify(ok=True, path=rel_path(dest), message='تم استيراد المستودع')
    except subprocess.TimeoutExpired:
        shutil.rmtree(dest, ignore_errors=True)
        return jsonify(error='انتهت مهلة استيراد GitHub'), 408
    except Exception as e:
        shutil.rmtree(dest, ignore_errors=True)
        return jsonify(error=str(e)), 400


@app.post('/api/git-pull')
@require_login
def git_pull():
    try:
        folder = project_folder((request.get_json(silent=True) or {}).get('path', ''))
        if not (folder / '.git').exists(): return jsonify(error='هذا المجلد ليس مستودع Git'), 400
        r = subprocess.run(['git', 'pull', '--ff-only'], cwd=str(folder), capture_output=True, text=True, timeout=120)
        if r.returncode: return jsonify(error=(r.stderr or r.stdout)[-4000:]), 400
        return jsonify(ok=True, output=r.stdout[-4000:])
    except Exception as e: return jsonify(error=str(e)), 400


@app.get('/api/file')
@require_login
def read_file():
    try:
        p = safe_path(request.args.get('path', ''))
        if not p.is_file(): return jsonify(error='الملف غير موجود'), 404
        if p.is_symlink() or p.stat().st_size > MAX_FILE_EDIT_MB * 1024 * 1024:
            return jsonify(error=f'الملف كبير أو غير آمن للتحرير (الحد {MAX_FILE_EDIT_MB}MB)'), 413
        try: content = p.read_text(encoding='utf-8')
        except UnicodeDecodeError: return jsonify(error='ملف ثنائي لا يمكن تحريره كنص'), 415
        return jsonify(path=rel_path(p), content=content, size=p.stat().st_size)
    except Exception as e: return jsonify(error=str(e)), 400


@app.put('/api/file')
@require_login
def write_file():
    d = request.get_json(silent=True) or {}
    try:
        p = safe_path(d.get('path', ''))
        if not p.is_file() or p.is_symlink(): return jsonify(error='الملف غير موجود'), 404
        content = d.get('content', '')
        if not isinstance(content, str): return jsonify(error='محتوى غير صالح'), 400
        raw = content.encode('utf-8')
        if len(raw) > MAX_FILE_EDIT_MB * 1024 * 1024: return jsonify(error='المحتوى أكبر من حد المحرر'), 413
        temp = p.with_name(p.name + '.saving')
        temp.write_bytes(raw); temp.replace(p)
        return jsonify(ok=True)
    except Exception as e: return jsonify(error=str(e)), 400


@app.post('/api/create')
@require_login
def create_item():
    d = request.get_json(silent=True) or {}
    try:
        p = safe_path(d.get('path', ''))
        if p.exists(): return jsonify(error='الاسم موجود مسبقاً'), 409
        p.parent.mkdir(parents=True, exist_ok=True)
        if d.get('type') == 'folder': p.mkdir()
        else: p.touch()
        return jsonify(ok=True)
    except Exception as e: return jsonify(error=str(e)), 400


@app.post('/api/rename')
@require_login
def rename_item():
    d = request.get_json(silent=True) or {}
    try:
        p = safe_path(d.get('path', ''))
        name = secure_filename(d.get('name', ''))
        if not p.exists() or not name: return jsonify(error='بيانات غير صحيحة'), 400
        target = p.parent / name
        if target.exists(): return jsonify(error='الاسم مستخدم'), 409
        p.rename(target); return jsonify(ok=True)
    except Exception as e: return jsonify(error=str(e)), 400


@app.post('/api/delete')
@require_login
def delete_item():
    try:
        p = safe_path((request.get_json(silent=True) or {}).get('path', ''))
        if p == WORKSPACE or not p.exists(): return jsonify(error='المسار غير موجود'), 404
        shutil.rmtree(p) if p.is_dir() else p.unlink()
        return jsonify(ok=True)
    except Exception as e: return jsonify(error=str(e)), 400


@app.get('/api/download')
@require_login
def download_file():
    try:
        p = safe_path(request.args.get('path', ''))
        if not p.is_file(): return jsonify(error='الملف غير موجود'), 404
        return send_file(p, as_attachment=True, download_name=p.name)
    except Exception as e: return jsonify(error=str(e)), 400


@app.get('/api/download-zip')
@require_login
def download_zip():
    fd, archive_path = tempfile.mkstemp(prefix='xore-export-', suffix='.zip', dir=str(DATA_DIR))
    os.close(fd)
    with zipfile.ZipFile(archive_path, 'w', zipfile.ZIP_DEFLATED) as z:
        for p in WORKSPACE.rglob('*'):
            if p.is_file() and '.git' not in p.parts and '.venv' not in p.parts:
                z.write(p, rel_path(p))
    response = send_file(archive_path, as_attachment=True, download_name='xore-workspace.zip', mimetype='application/zip')
    response.call_on_close(lambda: os.path.exists(archive_path) and os.unlink(archive_path))
    return response


@app.get('/api/search')
@require_login
def search():
    q = request.args.get('q', '').strip().lower()
    if not q: return jsonify(results=[])
    results = []
    for p in WORKSPACE.rglob('*'):
        if len(results) >= 300: break
        if '.git' in p.parts or '.venv' in p.parts: continue
        if q in p.name.lower(): results.append({'path': rel_path(p), 'line': None, 'kind': 'name'})
        elif p.is_file() and p.stat().st_size <= 1_000_000:
            try:
                with p.open('r', encoding='utf-8', errors='ignore') as f:
                    for i, line in enumerate(f, 1):
                        if q in line.lower():
                            results.append({'path': rel_path(p), 'line': i, 'kind': 'content'}); break
            except OSError: pass
    return jsonify(results=results)


@app.post('/api/run')
@require_login
def run_project():
    d = request.get_json(silent=True) or {}
    try:
        folder = project_folder(d.get('path', ''))
        entry = clean_rel(d.get('entry', ''))
        slug = str(d.get('slug', '')).strip().lower()
        if not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?', slug):
            return jsonify(error='اسم الرابط يجب أن يكون إنجليزياً: حروف صغيرة وأرقام وشرطة فقط، من 1 إلى 40 حرفاً.'), 400
        if slug in ('api','static','favicon','robots','admin','login'): return jsonify(error='هذا الاسم محجوز، اختر اسماً آخر.'), 409
        if not entry: return jsonify(error='حدد ملف التشغيل'), 400
        entry_path = safe_path((Path(rel_path(folder)) / entry).as_posix())
        if not entry_path.is_file() or entry_path.is_symlink(): return jsonify(error='ملف التشغيل غير موجود'), 404
        ensure_project_budget(folder)
        with LOCK:
            current = active_jobs()
            if len(current) >= MAX_ACTIVE_JOBS:
                return jsonify(error=f'حد العمليات النشطة هو {MAX_ACTIVE_JOBS}. أوقف عملية أو انتظر انتهاءها.'), 429
        with db() as con:
            conflict = con.execute("SELECT id FROM jobs WHERE slug=? AND status='running'", (slug,)).fetchone()
        if conflict: return jsonify(error='اسم الرابط مستخدم من مشروع يعمل حالياً.'), 409
        req_name = clean_rel(d.get('requirements', 'requirements.txt'))
        venv = folder / '.venv'
        log_header = f'\n[XORE] بدء تشغيل {entry}\n[XORE] حد الذاكرة للعملية: {JOB_MEMORY_MB}MB | CPU: {JOB_CPU_SECONDS}s\n'
        if req_name:
            req_path = safe_path((Path(rel_path(folder)) / req_name).as_posix())
            if req_path.is_file():
                if not (venv / 'bin' / 'python').exists():
                    append = run_capture(['python', '-m', 'venv', str(venv)], folder, 90)
                    if append.returncode: return jsonify(error='فشل إنشاء بيئة Python: '+(append.stderr or '')[-2000:]), 400
                pip = venv / 'bin' / 'python'
                install = run_capture([str(pip), '-m', 'pip', 'install', '--disable-pip-version-check', '-r', str(req_path)], folder, INSTALL_TIMEOUT)
                log_header += (install.stdout or '')[-12000:] + (install.stderr or '')[-12000:]
                if install.returncode:
                    return jsonify(error='فشل تثبيت الاعتمادات. راجع سجل التثبيت.', install_log=log_header[-10000:]), 400
            elif req_name != 'requirements.txt':
                return jsonify(error='ملف الاعتمادات المحدد غير موجود'), 404
        python_bin = str(venv / 'bin' / 'python') if (venv / 'bin' / 'python').exists() else 'python'
        job_id = uuid.uuid4().hex[:12]
        internal_port = allocate_internal_port()
        public_base = request.host_url.rstrip('/') + '/' + slug
        child_env = os.environ.copy()
        child_env.update({'PORT': str(internal_port), 'HOST': '0.0.0.0', 'XORE_PORT': str(internal_port),
                          'XORE_SLUG': slug, 'XORE_BASE_PATH': '/' + slug, 'XORE_PUBLIC_URL': public_base})
        command, preexec = limited_command([python_bin, '-u', str(entry_path)])
        proc = subprocess.Popen(command, cwd=str(folder), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1,
                                start_new_session=True, preexec_fn=preexec, env=child_env)
        with db() as con:
            con.execute('INSERT INTO jobs(id,project,entry,status,created,updated,log,pid,slug,port) VALUES(?,?,?,?,?,?,?,?,?,?)',
                        (job_id, rel_path(folder), entry, 'running', time.time(), time.time(), log_header, proc.pid, slug, internal_port))
        with LOCK: PROCESSES[job_id] = proc
        started_at = time.time()
        threading.Thread(target=reader, args=(job_id, proc, started_at), daemon=True).start()
        threading.Thread(target=wall_watchdog, args=(job_id, proc, started_at), daemon=True).start()
        return jsonify(ok=True, id=job_id, log=log_header, slug=slug, port=internal_port, url=public_base)
    except Exception as e:
        return jsonify(error=str(e)), 400


@app.get('/api/jobs')
@require_login
def jobs():
    with db() as con:
        rows = con.execute('SELECT id,project,entry,status,created,updated,exit_code,slug,port FROM jobs ORDER BY created DESC LIMIT 50').fetchall()
    return jsonify(jobs=[dict(r) for r in rows])


@app.get('/api/job')
@require_login
def job_detail():
    jid = request.args.get('id', '')
    with db() as con: row = con.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone()
    if not row: return jsonify(error='العملية غير موجودة'), 404
    return jsonify(id=row['id'], project=row['project'], entry=row['entry'], status=row['status'],
                   log=row['log'], exit_code=row['exit_code'], slug=row['slug'], port=row['port'],
                   url=(request.host_url.rstrip('/') + '/' + row['slug']) if row['slug'] else None)


@app.post('/api/command')
@require_login
def terminal_command():
    d = request.get_json(silent=True) or {}
    jid, command = d.get('id', ''), str(d.get('command', '')).strip()
    if not command: return jsonify(error='اكتب أمراً'), 400
    with db() as con: row = con.execute('SELECT * FROM jobs WHERE id=?', (jid,)).fetchone()
    if not row: return jsonify(error='العملية غير موجودة'), 404
    if row['status'] != 'running': return jsonify(error='شغّل المشروع أولاً لتنفيذ أوامر مرتبطة به'), 400
    cwd = safe_path(row['project'])
    try:
        result = run_capture(['/bin/sh', '-lc', command], cwd, COMMAND_TIMEOUT)
        output = '\n$ ' + command + '\n' + (result.stdout or '') + (result.stderr or '')
        if not output.endswith('\n'): output += '\n'
        append_log(jid, output[-20000:])
        return jsonify(ok=True, returncode=result.returncode, output=output)
    except subprocess.TimeoutExpired:
        append_log(jid, f'\n[XORE] انتهت مهلة الأمر بعد {COMMAND_TIMEOUT} ثانية.\n')
        return jsonify(error=f'انتهت مهلة الأمر ({COMMAND_TIMEOUT} ثانية)'), 408
    except Exception as e: return jsonify(error=str(e)), 400


@app.post('/api/stop')
@require_login
def stop_job():
    jid = (request.get_json(silent=True) or {}).get('id', '')
    with LOCK: proc = PROCESSES.get(jid)
    if not proc: return jsonify(error='العملية غير موجودة في هذه النسخة من الخدمة أو توقفت'), 404
    try: os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        try: proc.terminate()
        except Exception: pass
    set_job(jid, status='stopped', pid=None)
    append_log(jid, '\n[XORE] طلب إيقاف العملية.\n')
    return jsonify(ok=True)


def allocate_internal_port():
    # Reserve an ephemeral loopback port; the child binds to this port after launch.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def active_project_for_slug(slug):
    with db() as con:
        return con.execute("SELECT id,project,entry,status,port FROM jobs WHERE slug=? ORDER BY created DESC LIMIT 1", (slug,)).fetchone()


def proxy_project(slug, subpath=''):
    row = active_project_for_slug(slug)
    if not row or row['status'] != 'running' or not row['port']:
        return Response('المشروع غير نشط حالياً أو لم يبدأ خادم HTTP بعد.', status=404, content_type='text/plain; charset=utf-8')
    tail = '/' + subpath if subpath else '/'
    target = f"http://127.0.0.1:{int(row['port'])}{tail}"
    if request.query_string:
        target += '?' + request.query_string.decode('latin1')
    excluded = {'host','content-length','connection','transfer-encoding','accept-encoding'}
    headers = {k: v for k, v in request.headers.items() if k.lower() not in excluded}
    headers['X-Forwarded-Host'] = request.host
    headers['X-Forwarded-Proto'] = request.scheme
    headers['X-Forwarded-Prefix'] = '/' + slug
    data = request.get_data() if request.method not in ('GET','HEAD') else None
    req = urllib.request.Request(target, data=data, headers=headers, method=request.method)
    try:
        upstream = urllib.request.urlopen(req, timeout=25)
        body = upstream.read()
        status = upstream.status
        response_headers = upstream.headers
    except urllib.error.HTTPError as e:
        body, status, response_headers = e.read(), e.code, e.headers
    except Exception as e:
        return Response('تعذر الاتصال بالتطبيق: ' + str(e), status=502, content_type='text/plain; charset=utf-8')
    out_headers = {}
    for key, value in response_headers.items():
        low = key.lower()
        if low in ('connection','transfer-encoding','content-length','content-encoding','keep-alive'):
            continue
        if low == 'location':
            # Keep same-app absolute redirects inside the project prefix.
            if value.startswith('/') and not value.startswith('/' + slug + '/'):
                value = '/' + slug + value
        if low == 'set-cookie':
            value = re.sub(r'(?i)path=/', 'Path=/' + slug + '/', value)
        out_headers[key] = value
    content_type = response_headers.get('Content-Type', '')
    if 'text/html' in content_type.lower():
        try:
            html = body.decode(response_headers.get_content_charset() or 'utf-8')
            prefix = '/' + slug
            # Rewrite common root-relative HTML resources and form actions.
            html = re.sub(r'(?i)(\b(?:href|src|action|poster)=([\"\']))/(?!/|'+re.escape(slug)+r'/)', lambda m: m.group(1) + prefix + '/', html)
            body = html.encode(response_headers.get_content_charset() or 'utf-8')
        except Exception:
            pass
    return Response(body, status=status, headers=out_headers)


@app.route('/<slug>', methods=['GET','POST','PUT','PATCH','DELETE','OPTIONS','HEAD'])
def project_root_proxy(slug):
    if slug in ('api', 'static', 'favicon.ico', 'robots.txt'):
        abort(404)
    row = active_project_for_slug(slug)
    if not row:
        abort(404)
    return redirect('/' + slug + '/', code=307)


@app.route('/<slug>/', defaults={'subpath': ''}, methods=['GET','POST','PUT','PATCH','DELETE','OPTIONS','HEAD'])
@app.route('/<slug>/<path:subpath>', methods=['GET','POST','PUT','PATCH','DELETE','OPTIONS','HEAD'])
def project_path_proxy(slug, subpath):
    if slug in ('api', 'static', 'favicon.ico', 'robots.txt'):
        abort(404)
    return proxy_project(slug, subpath)


@app.get('/api/health')
def health():
    # Minimal health check; do not expose private workspace or secrets.
    return jsonify(ok=True)


@app.errorhandler(413)
def too_large(_):
    return jsonify(error=f'حجم الملف أكبر من الحد المسموح للرفع ({MAX_UPLOAD_MB}MB)'), 413


PAGE = r'''<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#09090e"><title>XORE FILE MANAGER</title>
<style>
:root{--bg:#09090e;--panel:#11111a;--panel2:#181823;--line:#2b2b3a;--red:#ff3158;--txt:#f5f5fa;--muted:#9999ad;--green:#60e6a4}*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 80% -15%,#421326 0,transparent 42%),var(--bg);color:var(--txt);font-family:system-ui,-apple-system,Segoe UI,sans-serif}header{height:68px;display:flex;align-items:center;justify-content:space-between;padding:0 22px;border-bottom:1px solid var(--line);background:#0b0b11ed;position:sticky;top:0;z-index:10;backdrop-filter:blur(16px)}.brand{font-weight:950;letter-spacing:1px}.brand b{color:var(--red)}.wrap{max-width:1600px;margin:auto;padding:20px}.panel,.stat,.toolbar{background:var(--panel);border:1px solid var(--line);border-radius:15px}.toolbar{padding:12px;display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}button,.btn{border:1px solid var(--line);background:var(--panel2);color:var(--txt);padding:10px 13px;border-radius:10px;cursor:pointer;font-weight:650}button:hover{border-color:var(--red)}.primary{background:var(--red);border-color:var(--red);color:white}.danger{color:#ff8498}input,textarea,select{background:#09090f;color:var(--txt);border:1px solid var(--line);border-radius:9px;padding:11px;outline:none;min-width:0}input:focus,textarea:focus{border-color:var(--red)}.search{flex:1;min-width:180px}.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:14px}.stat{padding:13px}.stat strong{font-size:20px;display:block}.stat span,.muted{color:var(--muted);font-size:12px}.layout{display:grid;grid-template-columns:minmax(240px,340px) minmax(0,1fr);gap:14px}.panel{padding:15px;min-width:0}.panel h3{font-size:15px;margin:0 0 12px}.file{display:flex;align-items:center;gap:9px;padding:10px;border-radius:9px;border:1px solid transparent;user-select:none;cursor:pointer}.file:hover,.file.active{background:#24141e;border-color:#63223a}.fname{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.file small{color:var(--muted)}.crumb{font-size:12px;color:var(--muted);margin-bottom:10px;word-break:break-all}.editor{width:100%;min-height:380px;resize:vertical;direction:ltr;text-align:left;white-space:pre;tab-size:4;font:13px/1.65 ui-monospace,monospace}.row{display:flex;gap:8px;flex-wrap:wrap;margin:9px 0}.row input{flex:1}.hidden{display:none!important}#terminal{height:280px;overflow:auto;background:#050609;border:1px solid #292938;border-radius:10px;padding:12px;color:#b9f7c8;font:12px/1.6 ui-monospace,monospace;direction:ltr;text-align:left;white-space:pre-wrap}.context{position:fixed;z-index:30;min-width:190px;background:#191923;border:1px solid #555;border-radius:12px;padding:7px;box-shadow:0 15px 50px #000b}.context button{display:block;width:100%;text-align:right;border:0;margin:2px 0}.modal{position:fixed;inset:0;background:#000b;z-index:40;display:grid;place-items:center;padding:14px}.dialog{width:min(620px,100%);max-height:90vh;overflow:auto;background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:18px}.dialog h2{margin:0 0 12px}.dialog label{display:block;margin:12px 0 5px}.dialog input{width:100%}.login{max-width:390px;margin:13vh auto;padding:24px}.login input{width:100%;margin:9px 0}#toast{position:fixed;bottom:18px;left:18px;background:#252530;padding:12px 16px;border-radius:10px;z-index:60;display:none;max-width:90vw}.pill{font-size:11px;color:var(--green);border:1px solid #23553d;padding:4px 8px;border-radius:20px}.section-title{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}.job{padding:9px;border:1px solid var(--line);border-radius:9px;margin:6px 0;cursor:pointer}.job:hover{border-color:var(--red)}@media(max-width:850px){.wrap{padding:11px}.layout{grid-template-columns:1fr}.stats{grid-template-columns:repeat(3,1fr)}header{padding:0 12px}.panel{padding:12px}}@media(max-width:430px){.stats{grid-template-columns:1fr 1fr}.stats .stat:last-child{grid-column:span 2}}

/* Mobile-first comfort layer */
:root{color-scheme:dark}button,input,textarea{font:inherit}button{min-height:42px;touch-action:manipulation}input,textarea{font-size:16px}header{min-height:64px;height:auto;gap:10px;flex-wrap:wrap;padding-top:10px;padding-bottom:10px}.brand{font-size:clamp(15px,4vw,21px)}.wrap{padding:clamp(10px,2.5vw,22px)}.panel,.stat,.toolbar{border-radius:18px;box-shadow:0 12px 36px #0002}.toolbar{position:relative;gap:9px}.layout{align-items:start}.file{min-height:48px}.job{min-height:44px;display:flex;align-items:center;word-break:break-word}#terminal{min-height:220px;font-size:13px}.dialog{border-radius:22px}.dialog input{min-height:48px}
@media(max-width:700px){header{position:sticky;top:0}.wrap{padding:10px}.toolbar>*{flex:1 1 calc(50% - 8px)}.toolbar .search{flex:1 1 100%;order:-1}.toolbar button{min-height:46px}.layout{grid-template-columns:minmax(0,1fr);gap:11px}.panel{padding:13px}.stats{gap:7px}.stat{padding:10px;min-width:0}.stat strong{font-size:17px;overflow-wrap:anywhere}.stat span{font-size:11px}.editor{min-height:48vh;font-size:13px}.row>*{min-width:0}.row input{flex-basis:100%;width:100%}#terminal{height:34vh;min-height:190px}.section-title{gap:8px;flex-wrap:wrap}}
@media(max-width:390px){.pill{display:none}.stats{grid-template-columns:1fr 1fr}.stats .stat:last-child{grid-column:span 2}.toolbar>*{flex-basis:100%}.brand{font-size:15px}}
</style></head><body><header><div class="brand">XORE <b>FILE MANAGER</b></div><div><span class="pill">PRIVATE WORKSPACE</span> <button onclick="logout()">خروج</button></div></header>
<div id="loginBox" class="login panel hidden"><h2>تسجيل الدخول</h2><p class="muted">مساحة عمل خاصة بالمدير</p><input id="password" type="password" placeholder="كلمة مرور المدير"><button class="primary" style="width:100%" onclick="login()">دخول</button></div>
<main id="app" class="wrap hidden"><div class="stats"><div class="stat"><strong id="count">0</strong><span>العناصر في المجلد</span></div><div class="stat"><strong id="pathLabel">/</strong><span>المسار الحالي</span></div><div class="stat"><strong id="usage">—</strong><span>حجم مساحة العمل</span></div></div>
<div class="toolbar"><button class="primary" onclick="$('upload').click()">＋ رفع ملفات</button><input id="upload" type="file" multiple hidden onchange="uploadFiles(this.files)"><button onclick="$('archive').click()">رفع وفك أرشيف</button><input id="archive" type="file" accept=".zip,.rar,.7z,.tar,.gz,.tgz,.bz2,.xz" hidden onchange="uploadArchive(this.files[0])"><button onclick="newItem('file')">＋ ملف</button><button onclick="newItem('folder')">＋ مجلد</button><button onclick="showGit()">⇩ استيراد GitHub</button><input id="search" class="search" placeholder="بحث بالاسم أو داخل المحتوى" onkeydown="if(event.key==='Enter')searchAll()"><button onclick="searchAll()">بحث</button><button onclick="refresh()">تحديث</button><button onclick="location.href='/api/download-zip'">تنزيل ZIP</button></div>
<div class="layout"><section class="panel"><div class="section-title"><h3>📁 مستكشف الملفات</h3><button onclick="gitPull()">تحديث Git</button></div><div class="crumb" id="crumb">/</div><div id="files"></div><hr style="border-color:var(--line);margin:16px 0"><h3>عمليات التشغيل السابقة</h3><div id="jobs" class="muted">تحميل...</div></section>
<section class="panel"><h3 id="editorTitle">📝 محرر الملفات</h3><div id="empty" class="muted">اختر ملفاً لفتحه أو مجلداً لعرض محتوياته. اضغط مطولاً على عنصر لعرض خياراته.</div><div id="editorArea" class="hidden"><div class="row"><button class="primary" onclick="saveFile()">حفظ</button><button onclick="downloadCurrent()">تنزيل</button><span class="muted" id="fileInfo"></span></div><textarea id="editor" class="editor" spellcheck="false"></textarea></div><hr style="border-color:var(--line);margin:18px 0"><div class="section-title"><h3>⌨️ Terminal & Logs</h3><span id="jobStatus" class="pill">لا توجد عملية</span></div><div id="terminal">XORE Terminal Ready.\nيمكنك استيراد مستودع أو اختيار مجلد ثم تشغيله.</div><div class="row"><input id="command" placeholder="أمر shell (للأدمن فقط)" onkeydown="if(event.key==='Enter')sendCommand()"><button class="primary" onclick="sendCommand()">تنفيذ</button><button class="danger" onclick="stopRun()">إيقاف</button><button onclick="clearTerminal()">مسح العرض</button></div><div class="row"><button onclick="loadJobs()">تحديث السجل</button><button onclick="restartLast()">إعداد إعادة التشغيل</button></div></section></div>
<div class="panel" style="margin-top:14px"><h3>🔎 نتائج البحث</h3><div id="results" class="muted">ابحث عن اسم ملف أو كلمة داخل محتوى الملفات.</div></div><p class="muted">ملاحظة: السجلات محفوظة في SQLite على القرص الدائم. عند إعادة تشغيل Render تبقى السجلات، لكن العمليات الحية نفسها لا يمكن ضمان استمرارها.</p></main>
<div id="context" class="context hidden"></div><div id="modal" class="modal hidden"><div id="dialog" class="dialog"></div></div><div id="toast"></div>
<script>
const $=id=>document.getElementById(id);let cwd='',selected='',activeJob='',lastConfig=null,poll=null,pressTimer=null,longDone=false;
async function api(url,opt={}){let r=await fetch(url,opt);let d=await r.json().catch(()=>({error:'استجابة غير مفهومة'}));if(!r.ok)throw Error(d.error||'حدث خطأ');return d}function toast(t){$('toast').textContent=t;$('toast').style.display='block';setTimeout(()=>$('toast').style.display='none',3000)}function esc(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}function modal(h){$('dialog').innerHTML=h;$('modal').classList.remove('hidden')}function closeModal(){$('modal').classList.add('hidden')}$('modal').onclick=e=>{if(e.target===$('modal'))closeModal()};
async function boot(){try{await api('/api/me');$('loginBox').classList.add('hidden');$('app').classList.remove('hidden');await refresh();await loadJobs()}catch(e){$('loginBox').classList.remove('hidden')}}async function login(){try{await api('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:$('password').value})});boot()}catch(e){toast(e.message)}}async function logout(){await fetch('/api/logout',{method:'POST'});location.reload()}
async function refresh(){try{let d=await api('/api/list?path='+encodeURIComponent(cwd));$('count').textContent=d.items.length;$('pathLabel').textContent=cwd||'/';$('usage').textContent=(d.workspace_bytes/1048576).toFixed(1)+' MB';$('crumb').textContent='/'+cwd;render(d.items)}catch(e){toast(e.message)}}function icon(n){let ext=n.split('.').pop().toLowerCase();return ({py:'🐍',js:'📜',html:'🌐',css:'🎨',json:'🧩',txt:'📄',md:'📘',zip:'🗜️',yml:'⚙️',yaml:'⚙️'})[ext]||'📄'}function size(n){return n<1024?n+' B':n<1048576?(n/1024).toFixed(1)+' KB':(n/1048576).toFixed(1)+' MB'}
function render(items){$('files').innerHTML='';if(cwd){let up=document.createElement('div');up.className='file';up.innerHTML='<span>⬅️</span><span class="fname">المجلد السابق</span>';up.onclick=()=>{cwd=cwd.split('/').slice(0,-1).join('/');refresh()};$('files').append(up)}items.forEach(it=>{let el=document.createElement('div');el.className='file'+(selected===it.path?' active':'');el.innerHTML=`<span>${it.dir?'📁':icon(it.name)}</span><span class="fname"></span><small>${it.dir?'مجلد':size(it.size)}</small>`;el.querySelector('.fname').textContent=it.name;el.onclick=()=>{if(longDone){longDone=false;return}if(it.dir){cwd=it.path;refresh()}else openFile(it.path)};el.oncontextmenu=e=>{e.preventDefault();showContext(e.clientX,e.clientY,it)};el.addEventListener('touchstart',()=>{longDone=false;pressTimer=setTimeout(()=>{longDone=true;showContext(innerWidth/2,innerHeight/2,it)},550)},{passive:true});el.addEventListener('touchend',()=>clearTimeout(pressTimer));el.addEventListener('touchmove',()=>clearTimeout(pressTimer));$('files').append(el)})}
function showContext(x,y,it){let c=$('context');c.innerHTML='';c.classList.remove('hidden');c.style.left=Math.max(8,Math.min(x,innerWidth-205))+'px';c.style.top=Math.max(8,Math.min(y,innerHeight-300))+'px';let opts=[['نسخ الاسم',()=>copy(it.name)],['نسخ المسار',()=>copy(it.path)],['إعادة تسمية',()=>renameItem(it.path)],['حذف',()=>deleteItem(it.path)]];if(it.dir)opts.unshift(['فتح المجلد',()=>{cwd=it.path;refresh()}],['▶ تشغيل المجلد',()=>runFolder(it.path)]);else opts.unshift(['فتح / تعديل',()=>openFile(it.path)],['تنزيل',()=>download(it.path)]);opts.forEach(([label,fn])=>{let b=document.createElement('button');b.textContent=label;b.onclick=()=>{c.classList.add('hidden');fn()};c.append(b)})}document.addEventListener('click',e=>{if(!$('context').contains(e.target))$('context').classList.add('hidden')});async function copy(t){try{await navigator.clipboard.writeText(t);toast('تم النسخ: '+t)}catch(e){toast('تعذر النسخ؛ تحقق من صلاحية المتصفح')}}
async function openFile(p){try{let d=await api('/api/file?path='+encodeURIComponent(p));selected=p;$('editor').value=d.content;$('editorTitle').textContent='📝 '+p;$('fileInfo').textContent=size(d.size);$('editorArea').classList.remove('hidden');$('empty').classList.add('hidden');refresh()}catch(e){toast(e.message)}}async function saveFile(){try{await api('/api/file',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:selected,content:$('editor').value})});toast('تم حفظ الملف')}catch(e){toast(e.message)}}async function newItem(type){let n=prompt(type==='file'?'اسم الملف':'اسم المجلد');if(!n)return;try{await api('/api/create',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:(cwd?cwd+'/':'')+n,type})});refresh()}catch(e){toast(e.message)}}async function renameItem(p){let n=prompt('الاسم الجديد',p.split('/').pop());if(!n)return;try{await api('/api/rename',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:p,name:n})});refresh()}catch(e){toast(e.message)}}async function deleteItem(p){if(!confirm('حذف '+p+' نهائياً؟'))return;try{await api('/api/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:p})});if(selected===p){selected='';$('editorArea').classList.add('hidden');$('empty').classList.remove('hidden')}refresh()}catch(e){toast(e.message)}}
async function uploadFiles(files){for(let f of files){let fd=new FormData();fd.append('file',f);fd.append('path',cwd);try{await api('/api/upload',{method:'POST',body:fd})}catch(e){toast(e.message)}}$('upload').value='';refresh();toast('اكتمل رفع الملفات')}async function uploadArchive(f){if(!f)return;let fd=new FormData();fd.append('file',f);fd.append('path',cwd);try{let d=await api('/api/extract',{method:'POST',body:fd});toast('تم الاستخراج: '+d.path);refresh()}catch(e){toast(e.message)}$('archive').value=''}
function showGit(){modal(`<h2>استيراد مشروع من GitHub</h2><label>رابط المستودع HTTPS</label><input id="gitUrl" value="https://github.com/Itz-Jahid-X/JXE-GLORY-V3.2.git"><label>اسم الفرع (اختياري)</label><input id="gitBranch" placeholder="main"><label>اسم مجلد المشروع (اختياري)</label><input id="gitName" placeholder="JXE-GLORY-V3.2"><p class="muted">الاستيراد الحالي للمستودعات العامة فقط، باستخدام shallow clone لتقليل الوقت والمساحة.</p><div class="row"><button class="primary" onclick="cloneGit()">استيراد المستودع</button><button onclick="closeModal()">إلغاء</button></div><div id="gitProgress" class="muted"></div>`)}async function cloneGit(){let url=$('gitUrl').value,branch=$('gitBranch').value,name=$('gitName').value;$('gitProgress').textContent='جارٍ استيراد المستودع...';try{let d=await api('/api/clone',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url,branch,name})});closeModal();cwd=d.path;refresh();toast('تم استيراد المشروع')}catch(e){$('gitProgress').textContent=e.message}}async function gitPull(){if(!cwd){toast('ادخل مجلد مستودع Git أولاً');return}try{let d=await api('/api/git-pull',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:cwd})});toast('تم تحديث Git');refresh()}catch(e){toast(e.message)}}
async function searchAll(){let q=$('search').value;if(!q)return;try{let d=await api('/api/search?q='+encodeURIComponent(q));$('results').innerHTML='';if(!d.results.length){$('results').textContent='لا توجد نتائج';return}d.results.forEach(r=>{let b=document.createElement('button');b.style.display='block';b.style.width='100%';b.style.textAlign='right';b.style.margin='5px 0';b.textContent=r.path+(r.line?' — سطر '+r.line:'')+(r.kind==='name'?' — اسم':' — محتوى');b.onclick=()=>{let parts=r.path.split('/');cwd=parts.slice(0,-1).join('/');refresh();if(r.line)openFile(r.path);else if(!r.path.includes('.')){cwd=r.path;refresh()}else openFile(r.path)};$('results').append(b)})}catch(e){toast(e.message)}}function download(p){location.href='/api/download?path='+encodeURIComponent(p)}function downloadCurrent(){if(selected)download(selected)}
function runFolder(path){let suggested=path.split('/').filter(Boolean).pop()||'my-project';suggested=suggested.toLowerCase().replace(/[^a-z0-9-]+/g,'-').replace(/^-+|-+$/g,'').slice(0,40)||'my-project';modal(`<h2>تشغيل ونشر المشروع</h2><p class="muted">${esc(path)}</p><label>اسم الرابط (بالإنجليزية)</label><input id="slug" value="${esc(suggested)}" placeholder="my-project"><div class="muted" style="margin-top:5px">سيكون الرابط: ${location.origin}/<b id="slugPreview">${esc(suggested)}</b>/</div><label>ملف التشغيل</label><input id="entry" placeholder="app.py أو main.py" value="app.py"><label>ملف الاعتمادات</label><input id="req" value="requirements.txt"><p class="muted">إذا لم يوجد requirements.txt اترك القيمة الافتراضية وسيكمل دون تثبيت حزم.</p><div class="row"><button class="primary" onclick="startProject('${encodeURIComponent(path)}')">تشغيل</button><button onclick="closeModal()">إلغاء</button></div><div class="muted">كل تطبيق يحتاج أن يقرأ PORT من متغيرات البيئة حتى يستمع على المنفذ الداخلي المخصص له.</div>`);$('slug').addEventListener('input',()=>{$('slugPreview').textContent=$('slug').value.toLowerCase()})}async function startProject(enc){let path=decodeURIComponent(enc),entry=$('entry').value,requirements=$('req').value,slug=$('slug').value;try{let d=await api('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path,entry,requirements,slug})});activeJob=d.id;lastConfig={path,entry,requirements,slug};$('terminal').textContent=d.log+'\n[XORE] رابط المشروع: '+d.url+'\n[XORE] المنفذ الداخلي: '+d.port+'\n';$('jobStatus').textContent='يعمل';closeModal();pollJob();loadJobs();toast('بدأ تشغيل المشروع: '+d.url)}catch(e){toast(e.message)}}function pollJob(){if(poll)clearInterval(poll);poll=setInterval(async()=>{if(!activeJob)return;try{let d=await api('/api/job?id='+activeJob);$('terminal').textContent=d.log;$('terminal').scrollTop=$('terminal').scrollHeight;$('jobStatus').textContent=d.status;if(d.status!=='running'){clearInterval(poll);poll=null;loadJobs()}}catch(e){}},1200)}async function sendCommand(){let command=$('command').value;if(!command.trim())return;$('command').value='';if(!activeJob){toast('اختر عملية تشغيل نشطة من السجل');return}try{let d=await api('/api/command',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:activeJob,command})});$('terminal').textContent+="\n"+d.output;$('terminal').scrollTop=$('terminal').scrollHeight}catch(e){toast(e.message)}}async function stopRun(){if(!activeJob)return;try{await api('/api/stop',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:activeJob})});toast('تم إرسال طلب الإيقاف')}catch(e){toast(e.message)}}function clearTerminal(){$('terminal').textContent=''}function restartLast(){if(lastConfig)runFolder(lastConfig.path);else toast('اختر مجلداً أولاً')}async function loadJobs(){try{let d=await api('/api/jobs');$('jobs').innerHTML='';if(!d.jobs.length){$('jobs').textContent='لا توجد عمليات سابقة';return}d.jobs.forEach(j=>{let el=document.createElement('div');el.className='job';el.textContent=j.project+' / '+j.entry+' — '+j.status+(j.slug?' | /'+j.slug+'/':'');el.onclick=async()=>{activeJob=j.id;let x=await api('/api/job?id='+j.id);$('terminal').textContent=x.log;$('jobStatus').textContent=x.status;if(x.status==='running')pollJob()};$('jobs').append(el)})}catch(e){$('jobs').textContent=e.message}}
boot();
</script></body></html>'''

init_db()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', '5000')))

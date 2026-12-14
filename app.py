# -*- coding: utf-8 -*-
import os, io, json, time, uuid, shutil, zipfile, tarfile, threading, subprocess
from pathlib import Path
from functools import wraps
from flask import Flask, request, jsonify, session, redirect, render_template_string, send_file, abort
from werkzeug.utils import secure_filename

try:
    import py7zr
except Exception:
    py7zr = None
try:
    import rarfile
except Exception:
    rarfile = None

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", APP_DIR / "data")).resolve()
ROOT = (DATA_DIR / "workspace").resolve()
ROOT.mkdir(parents=True, exist_ok=True)
SECRET = os.environ.get("SECRET_KEY", "change-this-secret-before-deploying")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "change-me-now")
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "300"))

app = Flask(__name__)
app.secret_key = SECRET
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
processes = {}
process_lock = threading.Lock()

def logged_in(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not session.get("ok"):
            if request.path.startswith("/api/"):
                return jsonify(error="يلزم تسجيل الدخول"), 401
            return redirect("/")
        return fn(*a, **kw)
    return wrapper

def safe_path(rel=""):
    rel = (rel or "").replace("\\", "/").strip("/")
    p = (ROOT / rel).resolve()
    if p != ROOT and ROOT not in p.parents:
        abort(400, "مسار غير مسموح")
    return p

def relpath(p):
    return str(p.resolve().relative_to(ROOT)).replace("\\", "/")

def tree(path, depth=0):
    out = []
    try:
        entries = sorted(path.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
    except (PermissionError, FileNotFoundError):
        return out
    for p in entries:
        if p.name.startswith(".") and p.name in {".git"}:
            continue
        item = {"name": p.name, "path": relpath(p), "dir": p.is_dir(),
                "size": p.stat().st_size if p.is_file() else 0,
                "modified": int(p.stat().st_mtime)}
        out.append(item)
    return out

def extract_archive(src, dest):
    name = src.name.lower()
    dest.mkdir(parents=True, exist_ok=True)
    if name.endswith(".zip"):
        with zipfile.ZipFile(src) as z:
            for info in z.infolist():
                target = (dest / info.filename).resolve()
                if target != dest and dest not in target.parents:
                    raise ValueError("الأرشيف يحتوي مساراً غير آمن")
            z.extractall(dest)
    elif name.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz")):
        with tarfile.open(src, "r:*") as t:
            for m in t.getmembers():
                target = (dest / m.name).resolve()
                if target != dest and dest not in target.parents:
                    raise ValueError("الأرشيف يحتوي مساراً غير آمن")
            t.extractall(dest, filter="data")
    elif name.endswith(".7z"):
        if not py7zr:
            raise RuntimeError("دعم 7Z غير مثبت. أضف py7zr إلى requirements.txt")
        with py7zr.SevenZipFile(src, mode="r") as z:
            z.extractall(path=dest)
    elif name.endswith(".rar"):
        if not rarfile:
            raise RuntimeError("دعم RAR غير مثبت.")
        with rarfile.RarFile(src) as r:
            for info in r.infolist():
                target = (dest / info.filename).resolve()
                if target != dest and dest not in target.parents:
                    raise ValueError("الأرشيف يحتوي مساراً غير آمن")
            r.extractall(dest)
    else:
        raise ValueError("صيغة الأرشيف غير مدعومة")
    return True

def proc_reader(pid, proc):
    try:
        for line in iter(proc.stdout.readline, ""):
            with process_lock:
                item = processes.get(pid)
                if item:
                    item["log"] = (item.get("log", "") + line)[-120000:]
        code = proc.wait()
        with process_lock:
            if pid in processes:
                processes[pid]["status"] = "stopped" if code == 0 else "error"
                processes[pid]["exit_code"] = code
                processes[pid]["log"] += f"\\n[انتهت العملية: {code}]\\n"
    except Exception as e:
        with process_lock:
            if pid in processes:
                processes[pid]["log"] += f"\\n[خطأ: {e}]\\n"
                processes[pid]["status"] = "error"

PAGE = r"""
<!doctype html><html lang="ar" dir="rtl"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#09090d"><title>XORE FILE MANAGER</title>
<style>
:root{--bg:#09090d;--panel:#111119;--panel2:#171722;--line:#292938;--red:#ff3158;--muted:#9696aa;--txt:#f5f5fa}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 85% 0,#29101d 0,transparent 32%),var(--bg);color:var(--txt);font-family:system-ui,-apple-system,Segoe UI,sans-serif}
header{height:68px;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;padding:0 22px;background:#0b0b10eF;position:sticky;top:0;z-index:5;backdrop-filter:blur(14px)}
.brand{font-weight:900;letter-spacing:1px}.brand b{color:var(--red)}.wrap{max-width:1500px;margin:auto;padding:22px}
.toolbar,.panel,.stat{background:var(--panel);border:1px solid var(--line);border-radius:15px}
.toolbar{padding:13px;display:flex;gap:9px;flex-wrap:wrap;margin-bottom:15px}
button,.btn{background:var(--panel2);border:1px solid var(--line);color:var(--txt);padding:10px 13px;border-radius:10px;cursor:pointer;font-weight:650}
button:hover,.btn:hover{border-color:var(--red);color:#fff}.primary{background:var(--red);border-color:var(--red);color:white}.danger{color:#ff718b}
input,textarea,select{background:#09090f;color:var(--txt);border:1px solid var(--line);border-radius:9px;padding:11px;outline:none;min-width:0}
input:focus,textarea:focus,select:focus{border-color:var(--red)}
.search{flex:1;min-width:190px}.layout{display:grid;grid-template-columns:minmax(250px,340px) 1fr;gap:15px}
.panel{padding:15px;min-height:350px}.panel h3{margin:0 0 13px;font-size:15px}.muted{color:var(--muted);font-size:12px}
.file{display:flex;align-items:center;gap:9px;padding:10px;border-radius:9px;cursor:pointer;border:1px solid transparent;user-select:none}
.file:hover,.file.active{background:#20151d;border-color:#542033}.file .fname{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.file small{color:var(--muted)}.crumb{color:var(--muted);font-size:13px;margin-bottom:12px;word-break:break-all}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:15px}.stat{padding:14px}.stat strong{font-size:21px;display:block}.stat span{font-size:12px;color:var(--muted)}
.editor{width:100%;min-height:420px;resize:vertical;font:13px/1.7 ui-monospace,monospace;direction:ltr;text-align:left;white-space:pre;tab-size:4}
#terminal{height:290px;overflow:auto;background:#050609;border:1px solid #242432;border-radius:10px;padding:12px;color:#b9f7c8;font:12px/1.6 ui-monospace,monospace;direction:ltr;text-align:left;white-space:pre-wrap}
.row{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0}.row input{flex:1}.hidden{display:none!important}
.context{position:fixed;z-index:20;background:#171720;border:1px solid #444;border-radius:12px;padding:7px;min-width:190px;box-shadow:0 15px 45px #000a}
.context button{display:block;width:100%;text-align:right;margin:2px 0;border:0}.modal{position:fixed;inset:0;background:#000b;display:grid;place-items:center;z-index:30;padding:15px}
.dialog{width:min(620px,100%);max-height:90vh;overflow:auto;background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:18px}.dialog h2{margin-top:0}
.login{max-width:390px;margin:13vh auto;padding:25px}.login input{width:100%;margin:10px 0}
#toast{position:fixed;bottom:20px;left:20px;background:#222;padding:12px 16px;border-radius:10px;z-index:50;display:none}
@media(max-width:800px){.wrap{padding:12px}.layout{grid-template-columns:1fr}.stats{grid-template-columns:repeat(3,1fr)}.panel{min-height:180px}header{padding:0 13px}}
</style></head><body>
<header><div class="brand">XORE <b>FILE MANAGER</b></div><div><span class="muted">Developer Workspace</span> <button onclick="logout()">خروج</button></div></header>
<div id="loginBox" class="login panel hidden"><h2>تسجيل الدخول</h2><p class="muted">ادخل كلمة مرور المدير للمتابعة</p><input id="password" type="password" placeholder="كلمة المرور"><button class="primary" style="width:100%" onclick="login()">دخول</button></div>
<main id="app" class="wrap hidden">
<div class="stats"><div class="stat"><strong id="fileCount">0</strong><span>العناصر الظاهرة</span></div><div class="stat"><strong id="currentPath">/</strong><span>المسار الحالي</span></div><div class="stat"><strong id="workspaceSize">—</strong><span>مساحة العمل</span></div></div>
<div class="toolbar">
<button class="primary" onclick="document.getElementById('upload').click()">＋ رفع ملفات</button><input id="upload" type="file" multiple hidden onchange="uploadFiles(this.files)">
<button onclick="newItem('file')">＋ ملف جديد</button><button onclick="newItem('folder')">＋ مجلد جديد</button>
<button onclick="document.getElementById('archive').click()">رفع أرشيف</button><input id="archive" type="file" accept=".zip,.rar,.7z,.tar,.gz,.tgz,.bz2,.xz" hidden onchange="uploadArchive(this.files[0])">
<input id="search" class="search" placeholder="ابحث عن ملف أو كلمة داخل الملفات..." onkeydown="if(event.key==='Enter')searchAll()">
<button onclick="searchAll()">بحث</button><button onclick="refresh()">تحديث</button><button onclick="downloadZip()">تنزيل ZIP</button>
</div>
<div class="layout">
<section class="panel"><h3>📁 مستكشف الملفات</h3><div class="crumb" id="crumb">/</div><div id="files"></div></section>
<section class="panel"><h3 id="editorTitle">📝 مساحة التحرير</h3><div id="editorEmpty" class="muted">اختر ملفاً لعرضه أو تعديله، أو اضغط مطولاً على مجلد لعرض خياراته.</div>
<div id="editorArea" class="hidden"><div class="row"><button class="primary" onclick="saveFile()">حفظ التعديلات</button><button onclick="downloadCurrent()">تنزيل الملف</button><span class="muted" id="fileInfo"></span></div><textarea id="editor" class="editor" spellcheck="false"></textarea></div>
<hr style="border-color:var(--line);margin:20px 0">
<h3>⌨️ Terminal</h3><div id="terminal">XORE Terminal Ready.\nاختر مجلداً للتشغيل أو اكتب أمراً بالأسفل.</div>
<div class="row"><input id="command" placeholder="اكتب أمراً... (مثال: python --version)" onkeydown="if(event.key==='Enter')sendCommand()"><button class="primary" onclick="sendCommand()">تنفيذ</button><button onclick="stopRun()">إيقاف</button></div>
<div class="row"><button onclick="clearTerminal()">مسح الشاشة</button><button onclick="restartRun()">إعادة تشغيل آخر مشروع</button></div>
</section></div>
<div class="panel" style="margin-top:15px"><h3>🔎 نتائج البحث داخل المحتوى</h3><div id="results" class="muted">اكتب كلمة في مربع البحث واضغط بحث.</div></div>
</main>
<div id="context" class="context hidden"></div><div id="modal" class="modal hidden"><div class="dialog" id="dialog"></div></div><div id="toast"></div>
<script>
let cwd='',selected='',activeRun=null,lastRun=null,pollTimer=null,pressTimer=null,longPressed=false;
const $=id=>document.getElementById(id);
async function api(url,opts={}){let r=await fetch(url,opts);let d=await r.json().catch(()=>({error:'استجابة غير مفهومة'}));if(!r.ok)throw Error(d.error||'حدث خطأ');return d}
function toast(t){$('toast').textContent=t;$('toast').style.display='block';setTimeout(()=>$('toast').style.display='none',2600)}
function showModal(html){$('dialog').innerHTML=html;$('modal').classList.remove('hidden')}
function closeModal(){$('modal').classList.add('hidden')}
$('modal').addEventListener('click',e=>{if(e.target===$('modal'))closeModal()});
async function boot(){try{await api('/api/me');$('loginBox').classList.add('hidden');$('app').classList.remove('hidden');refresh()}catch(e){$('loginBox').classList.remove('hidden')}}
async function login(){try{await api('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:$('password').value})});boot()}catch(e){toast(e.message)}}
async function logout(){await fetch('/api/logout',{method:'POST'});location.reload()}
async function refresh(){let d=await api('/api/list?path='+encodeURIComponent(cwd));renderFiles(d.items);$('crumb').textContent='/'+cwd;$('currentPath').textContent=cwd||'/';$('fileCount').textContent=d.items.length;$('workspaceSize').textContent=d.total_size+' B'}
function renderFiles(items){$('files').innerHTML='';if(cwd){let b=document.createElement('div');b.className='file';b.innerHTML='<span>⬅️</span><span class="fname">المجلد السابق</span>';b.onclick=()=>{cwd=cwd.split('/').slice(0,-1).join('/');refresh()};$('files').append(b)}
items.forEach(it=>{let el=document.createElement('div');el.className='file'+(selected===it.path?' active':'');let ico=it.dir?'📁':icon(it.name);el.innerHTML=`<span>${ico}</span><span class="fname"></span><small>${it.dir?'مجلد':fmt(it.size)}</small>`;el.querySelector('.fname').textContent=it.name;
el.onclick=()=>{if(it.dir){cwd=it.path;refresh()}else openFile(it.path)};
el.addEventListener('contextmenu',e=>{e.preventDefault();showContext(e.clientX,e.clientY,it)});
el.addEventListener('touchstart',()=>{longPressed=false;pressTimer=setTimeout(()=>{longPressed=true;showContext(innerWidth/2,innerHeight/2,it)},550)},{passive:true});
el.addEventListener('touchend',()=>clearTimeout(pressTimer));el.addEventListener('touchmove',()=>clearTimeout(pressTimer));
$('files').append(el)})}
function icon(n){let x=n.split('.').pop().toLowerCase();return ({py:'🐍',js:'📜',html:'🌐',css:'🎨',json:'🧩',txt:'📄',md:'📘',yml:'⚙️',yaml:'⚙️',zip:'🗜️'})[x]||'📄'}
function fmt(n){return n<1024?n+' B':n<1048576?(n/1024).toFixed(1)+' KB':(n/1048576).toFixed(1)+' MB'}
function showContext(x,y,it){let c=$('context');c.innerHTML='';c.classList.remove('hidden');c.style.left=Math.min(x,innerWidth-205)+'px';c.style.top=Math.min(y,innerHeight-260)+'px';
let opts=it.dir?[['فتح المجلد',()=>{cwd=it.path;refresh()}],['▶ تشغيل المجلد',()=>runFolder(it.path)],['إعادة تسمية',()=>renameItem(it.path)],['نسخ المسار',()=>copyText(it.path)],['حذف المجلد',()=>deleteItem(it.path)]]:[['فتح / تعديل',()=>openFile(it.path)],['تنزيل',()=>downloadPath(it.path)],['إعادة تسمية',()=>renameItem(it.path)],['نسخ المسار',()=>copyText(it.path)],['حذف',()=>deleteItem(it.path)]];
opts.forEach(([t,f])=>{let b=document.createElement('button');b.textContent=t;b.onclick=()=>{c.classList.add('hidden');f()};c.append(b)})}
document.addEventListener('click',e=>{if(!$('context').contains(e.target))$('context').classList.add('hidden')});
async function openFile(p){try{let d=await api('/api/file?path='+encodeURIComponent(p));selected=p;$('editor').value=d.content;$('editorTitle').textContent='📝 '+p;$('fileInfo').textContent=fmt(d.size);$('editorArea').classList.remove('hidden');$('editorEmpty').classList.add('hidden');refresh()}catch(e){toast(e.message)}}
async function saveFile(){try{await api('/api/file',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:selected,content:$('editor').value})});toast('تم حفظ الملف');}catch(e){toast(e.message)}}
async function newItem(type){let name=prompt(type==='file'?'اسم الملف':'اسم المجلد');if(!name)return;try{await api('/api/create',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:(cwd?cwd+'/':'')+name,type})});refresh()}catch(e){toast(e.message)}}
async function renameItem(p){let n=prompt('الاسم الجديد',p.split('/').pop());if(!n)return;try{await api('/api/rename',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:p,name:n})});refresh()}catch(e){toast(e.message)}}
async function deleteItem(p){if(!confirm('متأكد من حذف '+p+' ؟'))return;try{await api('/api/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:p})});if(selected===p){selected='';$('editorArea').classList.add('hidden');$('editorEmpty').classList.remove('hidden')}refresh()}catch(e){toast(e.message)}}
async function uploadFiles(files){for(let f of files){let fd=new FormData();fd.append('file',f);fd.append('path',cwd);try{await api('/api/upload',{method:'POST',body:fd})}catch(e){toast(e.message)}}$('upload').value='';refresh();toast('اكتمل الرفع')}
async function uploadArchive(f){if(!f)return;let fd=new FormData();fd.append('file',f);fd.append('path',cwd);try{let d=await api('/api/extract',{method:'POST',body:fd});toast('تم فك الضغط: '+d.message);refresh()}catch(e){toast(e.message)}$('archive').value=''}
async function searchAll(){let q=$('search').value;if(!q)return;try{let d=await api('/api/search?q='+encodeURIComponent(q));$('results').innerHTML='';if(!d.results.length){$('results').textContent='لا توجد نتائج';return}d.results.forEach(r=>{let b=document.createElement('button');b.style.display='block';b.style.width='100%';b.style.textAlign='right';b.style.margin='5px 0';b.textContent=r.path+(r.line?' : سطر '+r.line:'');b.onclick=()=>r.dir?(cwd=r.path,refresh()):openFile(r.path);$('results').append(b)})}catch(e){toast(e.message)}}
function downloadPath(p){location.href='/api/download?path='+encodeURIComponent(p)}
function downloadCurrent(){if(selected)downloadPath(selected)}
function downloadZip(){location.href='/api/download-zip'}
function copyText(t){navigator.clipboard?.writeText(t);toast('تم نسخ المسار')}
function runFolder(path){showModal(`<h2>▶ إعداد تشغيل المشروع</h2><p class="muted">المجلد: ${esc(path)}</p><label>ملف التشغيل</label><input id="entry" style="width:100%" placeholder="app.py" value="app.py"><label>ملف الاعتمادات</label><input id="req" style="width:100%" value="requirements.txt"><p class="muted">سيتم اكتشاف requirements.txt تلقائياً عند وجوده. يمكنك تغيير الاسم أو تركه فارغاً.</p><div class="row"><button class="primary" onclick="startProject('${encodeURIComponent(path)}')">تشغيل المشروع</button><button onclick="closeModal()">إلغاء</button></div>`)}
function esc(s){return s.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;')}
async function startProject(encoded){let path=decodeURIComponent(encoded),entry=$('entry').value,req=$('req').value;try{let d=await api('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path,entry,requirements:req})});activeRun=d.id;lastRun={path,entry,requirements:req};$('terminal').textContent='[بدأ التشغيل]\\n';closeModal();startPolling();toast('بدأ تشغيل المشروع')}catch(e){toast(e.message)}}
function startPolling(){if(pollTimer)clearInterval(pollTimer);pollTimer=setInterval(async()=>{if(!activeRun)return;try{let d=await api('/api/process?id='+activeRun);$('terminal').textContent=d.log;$('terminal').scrollTop=$('terminal').scrollHeight;if(['stopped','error'].includes(d.status)){clearInterval(pollTimer);pollTimer=null}}catch(e){}},1000)}
async function sendCommand(){let command=$('command').value;if(!command.trim())return;$('command').value='';if(!activeRun){toast('شغّل مجلداً أولاً');return}try{await api('/api/command',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:activeRun,command})})}catch(e){toast(e.message)}}
async function stopRun(){if(!activeRun)return;try{await api('/api/stop',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:activeRun})});toast('تم طلب إيقاف العملية')}catch(e){toast(e.message)}}
async function restartRun(){if(lastRun)runFolder(lastRun.path);else toast('لا يوجد مشروع سابق')}
function clearTerminal(){$('terminal').textContent=''}
boot();
</script></body></html>
"""

@app.route("/")
def index():
    if session.get("ok"):
        return render_template_string(PAGE)
    return render_template_string(PAGE)

@app.post("/api/login")
def api_login():
    if request.json.get("password", "") != ADMIN_PASSWORD:
        return jsonify(error="كلمة المرور غير صحيحة"), 403
    session["ok"] = True
    return jsonify(ok=True)

@app.get("/api/me")
@logged_in
def api_me(): return jsonify(ok=True)

@app.post("/api/logout")
def api_logout():
    session.clear()
    return jsonify(ok=True)

@app.get("/api/list")
@logged_in
def api_list():
    p = safe_path(request.args.get("path", ""))
    if not p.exists() or not p.is_dir(): return jsonify(error="المجلد غير موجود"), 404
    total = sum(x.stat().st_size for x in ROOT.rglob("*") if x.is_file())
    return jsonify(items=tree(p), total_size=total)

@app.get("/api/file")
@logged_in
def api_file():
    p = safe_path(request.args.get("path", ""))
    if not p.is_file(): return jsonify(error="الملف غير موجود"), 404
    if p.stat().st_size > 2_000_000: return jsonify(error="الملف أكبر من حد المحرر (2MB)"), 413
    try: content = p.read_text(encoding="utf-8")
    except UnicodeDecodeError: return jsonify(error="هذا ملف ثنائي ولا يمكن تحريره كنص")
    return jsonify(content=content, size=p.stat().st_size)

@app.put("/api/file")
@logged_in
def api_save():
    d=request.json; p=safe_path(d.get("path",""))
    if not p.is_file(): return jsonify(error="الملف غير موجود"),404
    p.write_text(d.get("content",""),encoding="utf-8")
    return jsonify(ok=True)

@app.post("/api/create")
@logged_in
def api_create():
    d=request.json; p=safe_path(d.get("path",""))
    if p.exists(): return jsonify(error="الاسم مستخدم"),409
    p.parent.mkdir(parents=True,exist_ok=True)
    if d.get("type")=="folder": p.mkdir()
    else: p.touch()
    return jsonify(ok=True)

@app.post("/api/rename")
@logged_in
def api_rename():
    d=request.json; p=safe_path(d.get("path","")); name=secure_filename(d.get("name",""))
    if not p.exists() or not name: return jsonify(error="بيانات غير صحيحة"),400
    target=p.parent/name
    if target.exists(): return jsonify(error="الاسم موجود"),409
    p.rename(target); return jsonify(ok=True)

@app.post("/api/delete")
@logged_in
def api_delete():
    p=safe_path(request.json.get("path",""))
    if p==ROOT or not p.exists(): return jsonify(error="المسار غير موجود"),404
    shutil.rmtree(p) if p.is_dir() else p.unlink()
    return jsonify(ok=True)

@app.post("/api/upload")
@logged_in
def api_upload():
    f=request.files.get("file")
    if not f: return jsonify(error="لم يتم اختيار ملف"),400
    folder=safe_path(request.form.get("path","")); folder.mkdir(parents=True,exist_ok=True)
    name=secure_filename(f.filename)
    if not name: return jsonify(error="اسم ملف غير صالح"),400
    f.save(folder/name); return jsonify(ok=True)

@app.post("/api/extract")
@logged_in
def api_extract():
    f=request.files.get("file")
    if not f: return jsonify(error="لم يتم اختيار أرشيف"),400
    folder=safe_path(request.form.get("path","")); folder.mkdir(parents=True,exist_ok=True)
    name=secure_filename(f.filename); temp=DATA_DIR/(uuid.uuid4().hex+"_"+name); f.save(temp)
    dest=folder/Path(name).name.rsplit(".",1)[0]
    try:
        extract_archive(temp,dest)
        return jsonify(ok=True,message=relpath(dest))
    except Exception as e:
        if dest.exists(): shutil.rmtree(dest,ignore_errors=True)
        return jsonify(error=str(e)),400
    finally: temp.unlink(missing_ok=True)

@app.get("/api/search")
@logged_in
def api_search():
    q=request.args.get("q","").strip().lower()
    if not q: return jsonify(results=[])
    results=[]
    for p in ROOT.rglob("*"):
        if len(results)>=250: break
        if q in p.name.lower(): results.append({"path":relpath(p),"dir":p.is_dir()})
        elif p.is_file() and p.stat().st_size<1_000_000:
            try:
                for i,line in enumerate(p.read_text(encoding="utf-8").splitlines(),1):
                    if q in line.lower():
                        results.append({"path":relpath(p),"line":i}); break
            except Exception: pass
    return jsonify(results=results)

@app.get("/api/download")
@logged_in
def api_download():
    p=safe_path(request.args.get("path",""))
    if not p.is_file(): return jsonify(error="الملف غير موجود"),404
    return send_file(p,as_attachment=True,download_name=p.name)

@app.get("/api/download-zip")
@logged_in
def api_download_zip():
    mem=io.BytesIO()
    with zipfile.ZipFile(mem,"w",zipfile.ZIP_DEFLATED) as z:
        for p in ROOT.rglob("*"):
            if p.is_file(): z.write(p,relpath(p))
    mem.seek(0)
    return send_file(mem,as_attachment=True,download_name="xore-workspace.zip",mimetype="application/zip")

@app.post("/api/run")
@logged_in
def api_run():
    d=request.json; folder=safe_path(d.get("path","")); entry=d.get("entry","").strip()
    req=d.get("requirements","").strip()
    if not folder.is_dir() or not entry: return jsonify(error="حدد مجلداً وملف تشغيل"),400
    entry_path=safe_path(str(Path(relpath(folder))/entry))
    if not entry_path.is_file(): return jsonify(error="ملف التشغيل غير موجود داخل المجلد"),404
    if req:
        req_path=safe_path(str(Path(relpath(folder))/req))
        if req == "requirements.txt" and not req_path.is_file():
            req = ""
        elif not req_path.is_file():
            return jsonify(error="ملف الاعتمادات غير موجود"),404
    # Only one managed process per app instance to avoid uncontrolled resource use.
    with process_lock:
        for old in processes.values():
            if old["status"]=="running":
                try: old["proc"].terminate()
                except Exception: pass
        pid=uuid.uuid4().hex[:10]
        log=f"$ python {entry}\\n"
        try:
            if req:
                install=subprocess.run(["python","-m","pip","install","-r",str(req_path)],cwd=str(folder),capture_output=True,text=True,timeout=300)
                log += install.stdout[-20000:] + install.stderr[-20000:]
                if install.returncode:
                    processes[pid]={"status":"error","log":log+"\\n[فشل تثبيت الاعتمادات]","exit_code":install.returncode}
                    return jsonify(id=pid,warning="فشل تثبيت الاعتمادات")
            proc=subprocess.Popen(["python","-u",str(entry_path)],cwd=str(folder),stdout=subprocess.PIPE,stderr=subprocess.STDOUT,stdin=subprocess.PIPE,text=True,bufsize=1)
            processes[pid]={"proc":proc,"status":"running","log":log,"cwd":str(folder)}
            threading.Thread(target=proc_reader,args=(pid,proc),daemon=True).start()
        except Exception as e: return jsonify(error=str(e)),500
    return jsonify(id=pid)

@app.get("/api/process")
@logged_in
def api_process():
    pid=request.args.get("id")
    with process_lock:
        p=processes.get(pid)
        if not p:return jsonify(error="العملية غير موجودة"),404
        return jsonify(log=p.get("log",""),status=p["status"],exit_code=p.get("exit_code"))

@app.post("/api/command")
@logged_in
def api_command():
    d=request.json; pid=d.get("id"); command=d.get("command","")
    if not command.strip():return jsonify(error="اكتب أمراً"),400
    with process_lock:
        p=processes.get(pid)
        if not p or p["status"]!="running":return jsonify(error="لا توجد عملية نشطة"),400
        cwd=p["cwd"]
    try:
        result=subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=60)
        output="\n$ "+command+"\n"+(result.stdout or "")+(result.stderr or "")
        if not output.endswith("\n"): output+="\n"
        with process_lock:
            if pid in processes: processes[pid]["log"] += output[-30000:]
        return jsonify(ok=True, output=output)
    except subprocess.TimeoutExpired:
        return jsonify(error="انتهت مهلة الأمر (60 ثانية)"),408
    except Exception as e:
        return jsonify(error=str(e)),400

@app.post("/api/stop")
@logged_in
def api_stop():
    pid=request.json.get("id")
    with process_lock:
        p=processes.get(pid)
        if not p:return jsonify(error="العملية غير موجودة"),404
        try:p["proc"].terminate()
        except Exception:pass
        p["status"]="stopped"
    return jsonify(ok=True)

@app.errorhandler(413)
def too_large(e): return jsonify(error=f"حجم الرفع يتجاوز {MAX_UPLOAD_MB}MB"),413

if __name__ == "__main__":
    app.run(host="0.0.0.0",port=int(os.environ.get("PORT",5000)))

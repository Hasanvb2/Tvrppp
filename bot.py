import ast, io, json, os, re, secrets, shutil, signal, subprocess, sys, threading, time, zipfile
from collections import defaultdict, deque
from datetime import datetime
from flask import Flask, jsonify
import psutil
import telebot
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

# ========== AYAR ==========
TOKEN = os.environ.get("BOT_TOKEN", "9222035439:AAHF4IAoI5MUPSROjq7MTxLOAdcOZqN0jCQ")
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "9055233259").split(",") if x.strip().isdigit()}
BASE = os.path.abspath(os.environ.get("DATA_DIR", "data"))
os.makedirs(BASE, exist_ok=True)
MAX_ACTIVE = int(os.environ.get("MAX_ACTIVE", "3"))
MAX_MB = int(os.environ.get("MAX_MB", "10"))
SUP_INT = int(os.environ.get("SUP_INT", "8"))  # supervisor uyku (sn)

bot = telebot.TeleBot(TOKEN, threaded=True)
LOCK = threading.RLock()
rt = {}          # rt[uid][name] = {proc, log, restarts, ar, backoff, stop}
pending = {}     # pending[jid] = {uid, name, zip}
sched = {}       # sched[uid][name] = {intv, last}
flows = {}
banned = set()
START = time.time()
STOP = threading.Event()
_pip = threading.Lock()

PKG_MAP = {"telebot":"pyTelegramBotAPI","cv2":"opencv-python-headless","PIL":"Pillow",
           "bs4":"beautifulsoup4","yaml":"PyYAML","sklearn":"scikit-learn",
           "dotenv":"python-dotenv","discord":"discord.py","aiohttp":"aiohttp"}

# ========== FLASK (RENDER) ==========
app = Flask(__name__)
@app.route("/")
def _():
    m = psutil.virtual_memory()
    return jsonify(status="ok", active=sum(1 for u in rt.values() for i in u.values()
               if i.get("proc") and i["proc"].poll() is None),
               users=len(rt), uptime=int(time.time()-START),
               cpu=psutil.cpu_percent(interval=None), mem=f"{m.percent:.0f}%")

def run_flask():
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)),
            threaded=True, use_reloader=False)

# ========== YARDIMCI ==========
def jload(p, d):
    try:
        with open(p, "r", encoding="utf-8") as f: return json.load(f)
    except: return d

def jsave(p, d):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = f"{p}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f: json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, p)

def root(uid):
    p = os.path.join(BASE, "users", str(uid))
    for s in ("pending","scripts","logs","config"): os.makedirs(os.path.join(p,s), exist_ok=True)
    return p

def env_of(uid): return jload(os.path.join(root(uid),"config","env.json"), {})
def set_env(uid, k, v):
    e = env_of(uid); e[k] = v; jsave(os.path.join(root(uid),"config","env.json"), e)
def active(uid): return sum(1 for i in rt.get(uid,{}).values() if i.get("proc") and i["proc"].poll() is None)
def safe_name(n):
    n = re.sub(r"[^a-zA-Z0-9._-]", "_", os.path.basename(n or ""))
    return n[:80] if n and not n.startswith(".") else f"s_{secrets.token_hex(4)}.py"

def persist():
    try:
        jsave(os.path.join(BASE,"pending.json"), pending)
        jsave(os.path.join(BASE,"sched.json"), {str(k):v for k,v in sched.items()})
        jsave(os.path.join(BASE,"banned.json"), list(banned))
    except: pass

def restore():
    global pending, sched, banned
    pending = jload(os.path.join(BASE,"pending.json"), {})
    sched = {int(k):v for k,v in jload(os.path.join(BASE,"sched.json"), {}).items() if str(k).isdigit()}
    banned = set(jload(os.path.join(BASE,"banned.json"), []))

def imports_of(path):
    std = getattr(sys, "stdlib_module_names", set()); out = set()
    try:
        t = ast.parse(open(path, encoding="utf-8", errors="ignore").read())
        for n in ast.walk(t):
            if isinstance(n, ast.Import):
                for a in n.names: out.add(a.name.split(".")[0])
            elif isinstance(n, ast.ImportFrom) and n.module:
                out.add(n.module.split(".")[0])
    except: pass
    return sorted({PKG_MAP.get(m,m) for m in out if m and not m.startswith("_")
                   and m not in std and m not in {"flask","psutil"}})

def pip_force(pkgs):
    """Zorla kur: normal -> force-reinstall --no-deps fallback."""
    ok, fail = [], []
    for p in pkgs:
        with _pip:
            base = [sys.executable,"-m","pip","install",p,"--quiet",
                    "--no-cache-dir","--disable-pip-version-check"]
            try:
                subprocess.check_call(base, timeout=200,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                ok.append(p); continue
            except: pass
            try:
                subprocess.check_call(base+["--force-reinstall","--no-deps"], timeout=200,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                ok.append(f"{p} (force)")
            except: fail.append(p)
    return ok, fail

def tail(path, n=40):
    if not os.path.exists(path): return "(log yok)"
    try: return "".join(open(path, encoding="utf-8", errors="ignore").readlines()[-n:]) or "(boş)"
    except: return "(okunamadı)"

# ========== SÜREÇ YÖNETİMİ ==========
def launch(uid, name, reset=True):
    sp = os.path.join(root(uid), "scripts", name)
    lp = os.path.join(root(uid), "logs", f"{name}.log")
    if not os.path.exists(sp): return False, "Dosya yok"
    with LOCK:
        cur = rt.setdefault(uid, {}).get(name)
        if cur and cur.get("proc") and cur["proc"].poll() is None:
            return False, "Zaten çalışıyor"
        if active(uid) >= MAX_ACTIVE: return False, f"Kota {MAX_ACTIVE}"
        env = os.environ.copy(); env.update({k:str(v) for k,v in env_of(uid).items()})
        env["PYTHONUNBUFFERED"] = "1"; env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            if os.path.exists(lp) and os.path.getsize(lp) > 1048576: os.replace(lp, lp+".1")
            fh = open(lp, "a", encoding="utf-8", buffering=1)
            proc = subprocess.Popen([sys.executable,"-u",sp], stdout=fh, stderr=subprocess.STDOUT,
                cwd=os.path.join(root(uid),"scripts"), env=env,
                preexec_fn=os.setsid if os.name != "nt" else None)
        except Exception as e: return False, str(e)
        rt[uid][name] = {"proc":proc, "log":fh, "start":time.time(),
            "ar":(cur or {}).get("ar", True), "restarts":0 if reset else (cur or {}).get("restarts",0),
            "backoff":5 if reset else min((cur or {}).get("backoff",5)*2, 120),
            "stop":False, "last_err":0.0}
    return True, f"🚀 {name} PID {proc.pid}"

def stop(uid, name):
    with LOCK:
        i = rt.get(uid,{}).get(name)
        if not i: return False, "Çalışmıyor"
        i["stop"] = True; p = i.get("proc")
        if p and p.poll() is None:
            try:
                if os.name != "nt": os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                else: p.terminate()
                try: p.wait(timeout=3)
                except: p.kill()
            except: pass
        try: i["log"].close()
        except: pass
    return True, f"⏹ {name} durdu"

# ========== EVENT-DRIVEN SUPERVISOR ==========
def supervisor():
    """Sadece değişimde iş yapar. Boşta sadece 8 sn'de bir O(n) kontrol."""
    last_sched = 0
    while not STOP.is_set():
        STOP.wait(SUP_INT)
        if STOP.is_set(): break
        try:
            now = time.time()
            # 1) Ölü süreçler
            with LOCK:
                dead = [(u,n,i.get("ar",True),i.get("backoff",5),i.get("restarts",0))
                        for u,sc in rt.items() for n,i in sc.items()
                        if i.get("proc") and i["proc"].poll() is not None and not i.get("stop")]
            for u,n,ar,bo,rs in dead:
                with LOCK:
                    cur = rt.get(u,{}).get(n)
                    if not cur or cur.get("stop"): continue
                    cur["restarts"] = rs + 1
                if ar:
                    time.sleep(min(bo, 10))
                    ok, msg = launch(u, n, reset=False)
                    if ok:
                        try: bot.send_message(u, f"🔁 Auto-restart: {msg}")
                        except: pass
                else:
                    try: bot.send_message(u, f"💥 {n} kapandı.\n{tail(os.path.join(root(u),'logs',f'{n}.log'),15)[-500:]}")
                    except: pass
            # 2) Zamanlamalar
            if now - last_sched >= 10:
                last_sched = now
                for u, jobs in list(sched.items()):
                    for n, j in list(jobs.items()):
                        if now - j.get("last",0) >= j["intv"]:
                            j["last"] = now; stop(u,n); launch(u,n,True)
        except Exception: pass

# ========== KLAVYE ==========
def kb_main(uid):
    k = InlineKeyboardMarkup(row_width=2)
    k.add(InlineKeyboardButton("📂 Scriptler", callback_data="m|scripts"),
          InlineKeyboardButton("⏳ Onayda", callback_data="m|pending"),
          InlineKeyboardButton("🔐 Env", callback_data="m|env"),
          InlineKeyboardButton("📦 Pip Kur", callback_data="m|pip"),
          InlineKeyboardButton("📊 Kaynak", callback_data="m|stats"),
          InlineKeyboardButton("⏰ Zamanla", callback_data="m|sched"))
    if uid in ADMIN_IDS:
        k.add(InlineKeyboardButton("🛡 Onay Kuyruğu", callback_data="a|queue"),
              InlineKeyboardButton("🖥 Canlı Panel", callback_data="a|dash"),
              InlineKeyboardButton("📣 Duyuru", callback_data="a|bcast"),
              InlineKeyboardButton("📜 Audit", callback_data="a|audit"))
    return k

def kb_script(name, ar, running):
    k = InlineKeyboardMarkup(row_width=2)
    k.add(InlineKeyboardButton("⏹ Durdur" if running else "▶️ Başlat",
            callback_data=f"x|{'stop' if running else 'start'}|{name}"),
          InlineKeyboardButton("🔄 Restart", callback_data=f"x|restart|{name}"),
          InlineKeyboardButton("🔁 Auto:"+("AÇIK" if ar else "KAPALI"), callback_data=f"x|ar|{name}"),
          InlineKeyboardButton("📜 Log", callback_data=f"x|log|{name}"),
          InlineKeyboardButton("📊 Kaynak", callback_data=f"x|stats|{name}"),
          InlineKeyboardButton("⏰ Zamanla", callback_data=f"x|sched|{name}"),
          InlineKeyboardButton("🧪 Force Pip", callback_data=f"x|fpip|{name}"),
          InlineKeyboardButton("⬇️ İndir", callback_data=f"x|dl|{name}"),
          InlineKeyboardButton("🗑 Sil", callback_data=f"x|del|{name}"),
          InlineKeyboardButton("⬅️ Menü", callback_data="m|home"))
    return k

def kb_approve(jid):
    k = InlineKeyboardMarkup(row_width=2)
    k.add(InlineKeyboardButton("✅ Onayla", callback_data=f"p|yes|{jid}"),
          InlineKeyboardButton("⚡ Onayla+Force", callback_data=f"p|force|{jid}"),
          InlineKeyboardButton("❌ Reddet", callback_data=f"p|no|{jid}"))
    return k

# ========== OTOMATİK İŞLEM ==========
def approve_and_run(uid, name, pfile, is_zip, force=False):
    """Dosyayı yerleştir, paketleri kur, başlat. Hata olursa force dene."""
    sdir = os.path.join(root(uid), "scripts")
    if is_zip:
        try:
            with zipfile.ZipFile(pfile) as z:
                # zip bomb koruması
                total = sum(i.file_size for i in z.infolist())
                if total > 50 * 1048576: return False, "ZIP çok büyük"
                z.extractall(sdir)
        except Exception as e: return False, f"ZIP hata: {e}"
        entry = next((x for x in ("main.py","bot.py","app.py") if os.path.exists(os.path.join(sdir,x))), None)
        if not entry:
            py = [f for f in os.listdir(sdir) if f.endswith(".py")]
            entry = py[0] if py else None
        if not entry: return False, "ZIP'te .py yok"
        name = entry
    else:
        dest = os.path.join(sdir, name)
        if os.path.exists(dest):
            stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
            shutil.copy2(dest, os.path.join(root(uid),"config",f"{stamp}__{name}"))
        shutil.move(pfile, dest)

    sp = os.path.join(sdir, name)
    pkgs = imports_of(sp)
    ok, fail = pip_force(pkgs) if (force or pkgs) else ([], [])

    stop(uid, name)
    ok_l, msg = launch(uid, name, True)
    if not ok_l:
        return False, f"Paketler: {ok}/{fail} | Başlatma: {msg}"
    return True, f"✅ {name} | Paket: {len(ok)}/{len(pkgs)} | {msg}"

# ========== MESAJ İŞLEYİCİ ==========
@bot.message_handler(commands=["start"])
def _start(m):
    if m.from_user.id in banned: return bot.send_message(m.chat.id, "🚫 Yasaklısın")
    root(m.from_user.id); flows.pop(m.from_user.id, None)
    bot.send_message(m.chat.id,
        "🐍 **Python Runner v6**\n\n"
        "`.py`/`.zip` gönder → admin onayı → **paketler otomatik kurulur, çalışır, çökerse tekrar dener.**",
        parse_mode="Markdown", reply_markup=kb_main(m.from_user.id))

@bot.message_handler(content_types=["document"])
def _doc(m):
    uid = m.from_user.id
    if uid in banned: return
    d = m.document; name = safe_name(d.file_name)
    if not name.endswith((".py",".zip")): return bot.send_message(m.chat.id, "⚠️ .py veya .zip")
    if d.file_size and d.file_size > MAX_MB * 1048576:
        return bot.send_message(m.chat.id, f"⚠️ Max {MAX_MB}MB")
    root(uid); pdir = os.path.join(root(uid),"pending")
    pfile = os.path.join(pdir, name)
    try:
        raw = bot.download_file(bot.get_file(d.file_id).file_path)
        open(pfile,"wb").write(raw)
    except Exception as e: return bot.send_message(m.chat.id, f"❌ İndirme: {e}")
    jid = f"{uid}_{int(time.time()*1000)}"
    pending[jid] = {"uid":uid, "name":name, "zip":name.endswith(".zip"),
                    "ts":datetime.utcnow().strftime("%H:%M")}
    persist()
    bot.send_message(m.chat.id, f"⏳ {name} admin onayına gönderildi.", reply_markup=kb_main(uid))
    for aid in ADMIN_IDS:
        try:
            bot.send_message(aid, f"🛡 Yeni dosya\n👤 {uid}\n📄 {name}\n🕐 {pending[jid]['ts']}",
                             reply_markup=kb_approve(jid))
        except: pass

@bot.message_handler(func=lambda m: True, content_types=["text"])
def _text(m):
    uid = m.from_user.id; f = flows.get(uid)
    if not f: return bot.send_message(m.chat.id, "Butonları kullan 👇", reply_markup=kb_main(uid))
    txt = m.text.strip(); mode = f["mode"]
    if mode == "env_k":
        f["tmp"]["k"] = txt; f["mode"] = "env_v"
        return bot.send_message(m.chat.id, f"'{txt}' değeri:")
    if mode == "env_v":
        set_env(uid, f["tmp"]["k"], txt); flows.pop(uid,None)
        return bot.send_message(m.chat.id, f"✅ {f['tmp']['k']} kaydedildi", reply_markup=kb_main(uid))
    if mode == "pip":
        flows.pop(uid,None)
        ok, fail = pip_force([txt])
        return bot.send_message(m.chat.id, f"✅ {txt} kuruldu" if ok else f"❌ {txt} kurulamadı",
                                reply_markup=kb_main(uid))
    if mode == "sched":
        flows.pop(uid,None)
        if not txt.isdigit() or int(txt) < 1: return bot.send_message(m.chat.id, "Geçerli dakika gir")
        sched.setdefault(uid,{})[f["tmp"]["n"]] = {"intv":int(txt)*60, "last":time.time()}
        persist()
        return bot.send_message(m.chat.id, f"⏰ {f['tmp']['n']} her {txt} dk", reply_markup=kb_main(uid))
    if mode == "bcast" and uid in ADMIN_IDS:
        flows.pop(uid,None); sent = 0
        udir = os.path.join(BASE,"users")
        for u in (os.listdir(udir) if os.path.exists(udir) else []):
            if u.isdigit():
                try: bot.send_message(int(u), f"📣 {txt}"); sent += 1
                except: pass
        return bot.send_message(m.chat.id, f"✅ {sent} kişiye gönderildi")

# ========== CALLBACK ==========
@bot.callback_query_handler(func=lambda c: True)
def _cb(c):
    uid = c.from_user.id; d = c.data.split("|"); k = d[0]
    try:
        if k == "m": return _menu(c, d[1])
        if k == "x": return _script_act(c, d[1], d[2])
        if k == "p": return _approve(c, d[1], d[2])
        if k == "a": return _admin(c, d[1])
    except Exception as e:
        bot.answer_callback_query(c.id, f"Hata: {e}", show_alert=True)

def _menu(c, sub):
    uid = c.from_user.id; chat = c.message.chat.id
    if sub == "home":
        return bot.edit_message_text("🐍 Python Runner v6", chat, c.message.message_id, reply_markup=kb_main(uid))
    if sub == "scripts":
        sdir = os.path.join(root(uid),"scripts")
        fs = sorted(f for f in os.listdir(sdir) if f.endswith(".py")) if os.path.exists(sdir) else []
        if not fs: return bot.answer_callback_query(c.id, "Script yok", show_alert=True)
        for f in fs:
            i = rt.get(uid,{}).get(f,{})
            run = bool(i.get("proc") and i["proc"].poll() is None)
            bot.send_message(chat, f"📄 {f} — {'🟢' if run else '🔴'}",
                             reply_markup=kb_script(f, i.get("ar",True), run))
        return bot.answer_callback_query(c.id)
    if sub == "pending":
        mine = [(j,i) for j,i in pending.items() if i["uid"]==uid]
        txt = "\n".join(f"⏳ {i['name']} ({i['ts']})" for _,i in mine) or "Bekleyen yok"
        return bot.send_message(chat, txt, reply_markup=kb_main(uid)) and bot.answer_callback_query(c.id)
    if sub == "env":
        e = env_of(uid); lines = [f"• {k} = ***{str(v)[-3:]}" for k,v in e.items()] or ["Env yok"]
        k = InlineKeyboardMarkup().add(
            InlineKeyboardButton("➕ Ekle", callback_data="f|env"),
            InlineKeyboardButton("⬅️", callback_data="m|home"))
        return bot.send_message(chat, "\n".join(lines), reply_markup=k) and bot.answer_callback_query(c.id)
    if sub == "pip":
        flows[uid] = {"mode":"pip","tmp":{}}
        return bot.send_message(chat, "Paket adını yaz (örn: requests):") and bot.answer_callback_query(c.id)
    if sub == "stats":
        m = psutil.virtual_memory(); lines = []
        for n,i in rt.get(uid,{}).items():
            p = i.get("proc")
            if p and p.poll() is None:
                try:
                    pr = psutil.Process(p.pid)
                    lines.append(f"🟢 {n} | PID {p.pid} | RAM {pr.memory_info().rss/1048576:.1f}MB")
                except: lines.append(f"🟢 {n}")
        lines.append(f"💻 Sistem CPU {psutil.cpu_percent(interval=None)}% | RAM {m.percent:.0f}%")
        return bot.send_message(chat, "\n".join(lines), reply_markup=kb_main(uid)) and bot.answer_callback_query(c.id)
    if sub == "sched":
        j = sched.get(uid,{})
        txt = "\n".join(f"⏰ {k}: her {v['intv']//60}dk" for k,v in j.items()) or "Zamanlama yok"
        return bot.send_message(chat, txt, reply_markup=kb_main(uid)) and bot.answer_callback_query(c.id)

def _script_act(c, op, name):
    uid = c.from_user.id; sp = os.path.join(root(uid),"scripts",name)
    lp = os.path.join(root(uid),"logs",f"{name}.log")
    if op == "start": bot.answer_callback_query(c.id, launch(uid,name,True)[1], show_alert=True)
    elif op == "stop": bot.answer_callback_query(c.id, stop(uid,name)[1], show_alert=True)
    elif op == "restart": stop(uid,name); bot.answer_callback_query(c.id, launch(uid,name,True)[1], show_alert=True)
    elif op == "ar":
        with LOCK:
            i = rt.setdefault(uid,{}).setdefault(name, {"ar":True})
            i["ar"] = not i.get("ar",True); ar = i["ar"]
        try: bot.edit_message_reply_markup(c.message.chat.id, c.message.message_id,
                reply_markup=kb_script(name, ar, bool(i.get("proc") and i["proc"].poll() is None)))
        except: pass
        bot.answer_callback_query(c.id, f"Auto: {'AÇIK' if ar else 'KAPALI'}")
    elif op == "log":
        bot.send_message(c.message.chat.id, f"📜 {name}\n{tail(lp,60)[-3500:]}")
        bot.answer_callback_query(c.id)
    elif op == "stats":
        i = rt.get(uid,{}).get(name,{}); p = i.get("proc")
        if p and p.poll() is None:
            try:
                pr = psutil.Process(p.pid)
                bot.answer_callback_query(c.id, f"PID {p.pid} | RAM {pr.memory_info().rss/1048576:.1f}MB", show_alert=True)
            except: bot.answer_callback_query(c.id, "Aktif")
        else: bot.answer_callback_query(c.id, "Kapalı", show_alert=True)
    elif op == "sched":
        flows[uid] = {"mode":"sched","tmp":{"n":name}}
        bot.send_message(c.message.chat.id, f"{name} kaç dk'da bir çalışsın?"); bot.answer_callback_query(c.id)
    elif op == "fpip":
        if not os.path.exists(sp): return bot.answer_callback_query(c.id, "Dosya yok", show_alert=True)
        pkgs = imports_of(sp); ok, fail = pip_force(pkgs)
        stop(uid,name); ok_l, msg = launch(uid,name,True)
        bot.answer_callback_query(c.id, f"Force: {len(ok)}/{len(pkgs)} | {msg}", show_alert=True)
    elif op == "dl":
        if os.path.exists(sp):
            with open(sp,"rb") as f: bot.send_document(c.message.chat.id, f)
        bot.answer_callback_query(c.id)
    elif op == "del":
        stop(uid,name)
        try: os.remove(sp)
        except: pass
        sched.get(uid,{}).pop(name,None); persist()
        try: bot.delete_message(c.message.chat.id, c.message.message_id)
        except: pass
        bot.answer_callback_query(c.id, "Silindi")

def _approve(c, decision, jid):
    uid = c.from_user.id
    if uid not in ADMIN_IDS: return bot.answer_callback_query(c.id, "Yetkisiz", show_alert=True)
    job = pending.pop(jid, None); persist()
    if not job: return bot.answer_callback_query(c.id, "Kayıt yok", show_alert=True)
    t_uid, name = job["uid"], job["name"]
    pfile = os.path.join(root(t_uid),"pending",name)
    if decision == "no":
        try: os.remove(pfile)
        except: pass
        bot.edit_message_text(f"❌ Reddedildi: {name}", c.message.chat.id, c.message.message_id)
        try: bot.send_message(t_uid, f"❌ {name} reddedildi")
        except: pass
        return bot.answer_callback_query(c.id, "Reddedildi")
    # Onayla → otomatik kur + çalıştır
    bot.answer_callback_query(c.id, "İşleniyor...")
    def worker():
        ok, msg = approve_and_run(t_uid, name, pfile, job["zip"], force=(decision=="force"))
        bot.edit_message_text(("✅ " if ok else "⚠️ ") + msg,
                              c.message.chat.id, c.message.message_id)
        try:
            if ok:
                i = rt.get(t_uid,{}).get(name,{})
                bot.send_message(t_uid, f"✅ {msg}",
                    reply_markup=kb_script(name, i.get("ar",True), True))
            else:
                bot.send_message(t_uid, f"⚠️ {msg}")
        except: pass
    threading.Thread(target=worker, daemon=True).start()

def _admin(c, sub):
    uid = c.from_user.id
    if uid not in ADMIN_IDS: return bot.answer_callback_query(c.id, "Yetkisiz", show_alert=True)
    chat = c.message.chat.id
    if sub == "queue":
        if not pending: return bot.answer_callback_query(c.id, "Kuyruk boş", show_alert=True)
        for jid, i in list(pending.items()):
            bot.send_message(chat, f"🛡 {i['name']} | 👤 {i['uid']} | {i['ts']}",
                             reply_markup=kb_approve(jid))
        return bot.answer_callback_query(c.id)
    if sub == "dash":
        m = psutil.virtual_memory()
        active = sum(1 for u in rt.values() for i in u.values()
                     if i.get("proc") and i["proc"].poll() is None)
        txt = (f"🖥 **CANLI PANEL**\n"
               f"⏱ Uptime: {int(time.time()-START)//3600}s\n"
               f"🟢 Aktif: {active}\n👥 Kullanıcı: {len(rt)}\n"
               f"⏳ Bekleyen: {len(pending)}\n🚫 Banlı: {len(banned)}\n"
               f"💻 CPU: {psutil.cpu_percent(interval=None)}%\n"
               f"🧠 RAM: {m.used/1048576:.0f}/{m.total/1048576:.0f}MB ({m.percent:.0f}%)\n"
               f"🕐 {datetime.utcnow().strftime('%H:%M:%S')}")
        k = InlineKeyboardMarkup().add(InlineKeyboardButton("🔄 Yenile", callback_data="a|dash"))
        try:
            bot.edit_message_text(txt, chat, c.message.message_id, parse_mode="Markdown", reply_markup=k)
        except:
            bot.send_message(chat, txt, parse_mode="Markdown", reply_markup=k)
        return bot.answer_callback_query(c.id)
    if sub == "bcast":
        flows[uid] = {"mode":"bcast","tmp":{}}
        return bot.send_message(chat, "Duyuru metnini yaz:") and bot.answer_callback_query(c.id)
    if sub == "audit":
        lines = [f"{i}: {len(pending)} pending, {len(rt)} users, {len(banned)} banned"]
        return bot.send_message(chat, "\n".join(lines)) and bot.answer_callback_query(c.id)

if __name__ == "__main__":
    restore()
    threading.Thread(target=run_flask, daemon=True).start()
    threading.Thread(target=supervisor, daemon=True).start()
    print(f"🚀 Runner v6 | Admin: {len(ADMIN_IDS)} | Data: {BASE}")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)

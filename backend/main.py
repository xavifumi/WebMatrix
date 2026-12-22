"""Backend de la Fase 0: muestrea la API de MediaMTX, calcula métricas y sirve el panel."""
import asyncio, hmac, json, logging, os, re, secrets, sqlite3, statistics, threading, time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from urllib.parse import parse_qs

from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

import outputs
import recordings
import resources
import security
from switcher import Program

API = os.getenv("MEDIAMTX_API", "http://mediamtx:9997")
DB_PATH = os.getenv("DB_PATH", "/data/verneta.db")
STATIC = os.getenv("STATIC_DIR", os.path.join(os.path.dirname(__file__), "static"))
RTSP = os.getenv("MEDIAMTX_RTSP", "rtsp://mediamtx:8554")
INTERNAL_KEY = os.getenv("INTERNAL_KEY") or secrets.token_urlsafe(24)   # credencial interna del conmutador y las salidas
RTMP = os.getenv("MEDIAMTX_RTMP", "rtmp://mediamtx:1935")
logging.getLogger("httpx").setLevel(logging.WARNING)
programs = {}
PORTS = {"host": os.getenv("PUBLIC_HOST", ""), "webrtc": int(os.getenv("PUBLIC_WEBRTC_PORT", 8889)),
         "srt": int(os.getenv("PUBLIC_SRT_PORT", 8890)),
         "rtmp": int(os.getenv("PUBLIC_RTMP_PORT", 1935))}
HIST, INTERVAL = 150, 2.0   # 150 muestras x 2 s = 5 min de gráfica
PROTO = {"srtConn": "SRT", "rtmpConn": "RTMP", "rtmpsConn": "RTMPS", "rtspSession": "RTSP",
         "rtspsSession": "RTSPS", "webRTCSession": "WebRTC", "srtSource": "SRT (pull)",
         "rtmpSource": "RTMP (pull)", "rtspSource": "RTSP (pull)"}

os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.executescript("""
create table if not exists usage(day text, channel text, direction text, bytes integer,
  primary key(day, channel, direction));
create table if not exists events(ts text, channel text, type text, message text);
create table if not exists channels(name text primary key, created text);
create table if not exists inputs(channel text, role text, key text, primary key(channel, role));
create table if not exists outputs(id integer primary key autoincrement, channel text, name text, kind text,
  protocol text, url text, key text, enabled integer default 1);
""")
for col, ddl in (("mode", "text default 'auto'"), ("locked", "integer default 0"),
                 ("rec_on", "integer default 0"), ("rec_auto", "integer default 0")):
    try:
        db.execute(f"alter table channels add column {col} {ddl}")
    except sqlite3.OperationalError:
        pass

recordings.init(db)
security.init(db, INTERNAL_KEY)
if os.getenv("ADMIN_USER") and os.getenv("ADMIN_PASSWORD") and security.count_users() == 0:
    security.create_user(os.environ["ADMIN_USER"], os.environ["ADMIN_PASSWORD"], "admin")
rt, known, sess = {}, {}, {}   # métricas por path, canales vistos, sesión por canal
view = {"ok": False, "error": "arrancando", "channels": [], "usage": {}}
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


def new_key(): return secrets.token_urlsafe(16)


# ---- Vúmetros: ffmpeg lee SOLO la pista de audio por RTSP y mide pico y RMS cada ~50 ms ----
SIL_DB = -60.0
meters = {}
AF = ("asetnsamples=n=2400:p=0,astats=metadata=1:reset=1:measure_perchannel=Peak_level+RMS_level:"
      "measure_overall=none,ametadata=mode=print:direct=1:file=-")


def db_val(x):
    try:
        return max(float(x), -90.0)       # -inf (silencio) -> -90
    except ValueError:
        return -90.0


def silent_for(m):
    return round(time.time() - m["quiet_since"], 1) if m and m.get("quiet_since") else 0


def publish_levels(m, peak, rms):
    now, ks = time.time(), sorted(peak)
    m["peak"], m["rms"], m["t"] = [peak[k] for k in ks], [rms.get(k, -90.0) for k in ks], now
    if max(m["peak"], default=-90.0) > SIL_DB:
        m["quiet_since"] = None
    elif m.get("quiet_since") is None:
        m["quiet_since"] = now


async def run_meter(name):
    m = meters[name]
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-allowed_media_types", "audio",
           "-i", f"{RTSP}/{name}", "-vn", "-af", AF, "-f", "null", "-"]
    while True:
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            m["pid"] = proc.pid
            peak, rms = {}, {}
            async for raw in proc.stdout:
                line = raw.decode(errors="ignore").strip()
                if line.startswith("frame:"):
                    if peak:
                        publish_levels(m, peak, rms)
                    peak, rms = {}, {}
                elif line.startswith("lavfi.astats."):
                    k, _, v = line.partition("=")
                    _, _, ch, metric = k.split(".")
                    (peak if metric == "Peak_level" else rms)[int(ch)] = db_val(v)
            await proc.wait()
        finally:
            if proc and proc.returncode is None:
                proc.kill()
        m.update(peak=[], rms=[], quiet_since=None)
        await asyncio.sleep(2)


def ensure_meter(name):
    if name not in meters:
        meters[name] = {"peak": [], "rms": [], "t": 0, "quiet_since": None}
        meters[name]["task"] = asyncio.create_task(run_meter(name))


def stop_meter(name):
    m = meters.pop(name, None)
    if m:
        m["task"].cancel()



def utc(): return datetime.now(timezone.utc)
_ev_lock = threading.Lock()


def event(ch, typ, msg):
    with _ev_lock:
        _event(ch, typ, msg)


def _event(ch, typ, msg):
    db.execute("insert into events values(?,?,?,?)", (utc().isoformat(timespec="seconds"), ch, typ, msg))
    db.commit()


def split(name):
    ch, _, role = name.rpartition("/")
    return (ch, role) if ch and role in ("main", "backup", "program") else (name, "main")


def tracks(item):
    video = audio = None
    for t in item.get("tracks2") or []:
        p = t.get("codecProps") or {}
        if "width" in p and not video:
            video = {"codec": t["codec"], "width": p["width"], "height": p["height"],
                     "profile": p.get("profile"), "level": p.get("level")}
        elif "sampleRate" in p and not audio:
            audio = {"codec": {"MPEG-4 Audio": "AAC"}.get(t["codec"], t["codec"]), "sampleRate": p["sampleRate"], "channels": p.get("channelCount")}
    return video, audio


def health(r, silent=0):
    hist = list(r["hist"])
    if len(hist) < 3:
        return "ok", "señal correcta"
    prev = hist[-31:-1]
    med = statistics.median(prev) if len(prev) >= 5 else None
    if hist[-1] <= 0.001 or (med and hist[-1] < 0.15 * med):
        return "bad", "bitrate bajo"
    loss = (r.get("srt") or {}).get("loss_pct", 0)
    if loss > 2:
        return "warn", f"pérdida {loss:.1f} %".replace(".", ",")
    if silent >= 5:
        return "warn", "audio en silencio"
    return "ok", "señal correcta"


_cpu_prev = None


def sys_sample():
    """CPU y memoria leídas de /proc (en Docker reflejan el equipo anfitrión o su máquina virtual)."""
    global _cpu_prev
    out = {}
    try:
        v = list(map(int, open("/proc/stat").readline().split()[1:]))
        idle, total = v[3] + v[4], sum(v)
        if _cpu_prev and total > _cpu_prev[1]:
            out["cpu"] = round(100 * (1 - (idle - _cpu_prev[0]) / (total - _cpu_prev[1])), 1)
        _cpu_prev = (idle, total)
        mem = {l.split(":")[0]: int(l.split()[1]) * 1024 for l in open("/proc/meminfo")}
        out.update(mem_total=mem["MemTotal"], mem_used=mem["MemTotal"] - mem["MemAvailable"], load=round(os.getloadavg()[0], 2))
    except (OSError, KeyError, ValueError):
        pass
    return out


def build_alerts(chans, disk):
    """Condiciones que merecen atención del operador (no incluye canales simplemente sin usar)."""
    al = []
    for c in chans:
        n, pr = c["name"], c.get("program") or {}
        if pr.get("active") and not any((pr.get("alive") or {}).values()):
            al.append({"level": "bad", "channel": n, "text": "Sin señal en ninguna entrada"})
        elif pr.get("active") == "backup" and pr.get("mode") == "auto":
            al.append({"level": "warn", "channel": n, "text": "Emitiendo desde backup: main no está sana"})
        if any((i.get("online") for i in c["inputs"].values())) and pr.get("online") is False and not pr.get("pending"):
            al.append({"level": "bad", "channel": n, "text": "Hay señal pero el programa no se publica"})
        for role, i in c["inputs"].items():
            if i.get("online") and i.get("health") in ("warn", "bad"):
                al.append({"level": "bad" if i["health"] == "bad" else "warn", "channel": n, "text": f"Entrada {role}: {i['reason']}"})
        for o in c.get("outputs", []):
            st = o["status"]
            if o["kind"] == "push" and o["enabled"] and st.get("state") == "retry":
                al.append({"level": "bad", "channel": n, "text": f"Salida «{o['name']}»: reintentando ({st.get('attempts', 0)}) · {st.get('error', '')[:80]}"})
        rec = c.get("recording") or {}
        if (rec.get("on") or rec.get("auto")) and rec.get("state") == "waiting" and pr.get("online"):
            al.append({"level": "warn", "channel": n, "text": "La grabación no arranca: " + (rec.get("error") or "esperando")})
    free = disk["free"] / disk["total"] if disk.get("total") else 1
    if free < 0.10:
        al.append({"level": "bad" if free < 0.05 else "warn", "channel": "", "text": f"Disco casi lleno: libre {free * 100:.0f} %"})
    return sorted(al, key=lambda a: a["level"] != "bad")


def input_hints(video, ph):
    """Ajustes del encoder que suelen dar problemas con el preview o con los cambios de fuente."""
    out = []
    if video and str(video.get("codec", "")).upper() in ("H265", "HEVC"):
        out.append("Códec H265: el navegador no puede mostrarlo por WebRTC. La señal, las salidas y la grabación funcionan; para ver el preview emite en H264.")
    gop = ph.get("gop")
    if gop and gop > 4.5:
        out.append(f"Keyframes cada {gop:.0f} s: el programa y el preview tardan hasta ese tiempo en aparecer y los cambios de fuente se notan más. Usa 2 s.")
    if ph.get("bframes"):
        out.append("El encoder usa fotogramas B: WebRTC no los maneja bien y el preview puede entrecortarse. En OBS pon B-frames a 0.")
    return out


def prog_view(ch):
    r = rt.get(f"{ch}/program")
    p = programs.get(ch)
    online = bool(r and r["online"])
    return {"online": online, "path": f"{ch}/program", "mbps": (r["hist"][-1] if online and r["hist"] else 0),
            "hist": list(r["hist"]) if r else [], "video": r.get("video") if r else None,
            "audio": r.get("audio") if r else None, "readers": r.get("readers", 0) if r else 0,
            **(p.status() if p else {})}


def output_rows(ch=None):
    q = "select id, channel, name, kind, protocol, url, key, enabled from outputs" + (" where channel=?" if ch else "") + " order by id"
    cols = ("id", "channel", "name", "kind", "protocol", "url", "key", "enabled")
    return [{**dict(zip(cols, x)), "enabled": bool(x[7])} for x in db.execute(q, (ch,) if ch else ())]


def sync_programs(names):
    modes = {n: (m, l) for n, m, l in db.execute("select name, mode, locked from channels")}
    for ch in names:
        if ch not in programs:
            programs[ch] = Program(ch, RTMP, INTERNAL_KEY, on_event=event)
            programs[ch].start()
        programs[ch].set_mode(*(modes.get(ch) or ("auto", 0)))
    for ch in list(programs):
        if ch not in names:
            programs.pop(ch).stop()


async def sample(c):
    now = time.time()
    items = (await c.get(f"{API}/v3/paths/list")).json().get("items", [])
    srt = (await c.get(f"{API}/v3/srtconns/list")).json().get("items", [])
    srt_pub = {x["path"]: x for x in srt if x.get("state") == "publish"}
    seen, add = set(), {}
    names = {x[0] for x in db.execute("select name from channels")}
    sync_programs(names)

    for it in items:
        name = it["name"]
        ch, role = split(name)
        if ch not in names or not it.get("ready"):
            continue
        seen.add(name)
        known.setdefault(ch, {})[role] = name
        r = rt.get(name)
        if r is None:
            r = rt[name] = {"t": None, "hist": deque(maxlen=HIST), "loss": deque(maxlen=15), "online": False}
        if not r["online"]:
            r.update(online=True, t=None, since=it.get("readyTime"))
            r["hist"].clear()
            if role != "program":
                event(ch, "input_up", f"Entrada {role} conectada")
        b_in, b_out = it.get("inboundBytes", 0), it.get("outboundBytes", 0)
        if r["t"] is not None:
            dt = max(now - r["t"], 0.001)
            d_in = b_in - r["in"] if b_in >= r["in"] else b_in      # contador reiniciado
            d_out = b_out - r["out"] if b_out >= r["out"] else b_out
            r["hist"].append(round(d_in * 8 / dt / 1e6, 3))
            if role != "program":
                add[(ch, "in")] = add.get((ch, "in"), 0) + d_in
                add[(ch, "out")] = add.get((ch, "out"), 0) + d_out
        r["t"], r["in"], r["out"] = now, b_in, b_out
        r["protocol"] = PROTO.get((it.get("source") or {}).get("type"), (it.get("source") or {}).get("type") or "—")
        r["video"], r["audio"] = tracks(it)
        if r["audio"] and role != "program":
            ensure_meter(name)
        else:
            stop_meter(name)
        r["readers"] = len([x for x in it.get("readers") or [] if x.get("type") != "rtspSession"])   # sin contar los vúmetros
        r["errors"] = it.get("inboundFramesInError", 0)
        s = srt_pub.get(name)
        if s:
            r["loss"].append((s["packetsReceived"], s["packetsReceivedLoss"]))
            (p0, l0), (p1, l1) = r["loss"][0], r["loss"][-1]
            dp, dl = p1 - p0, l1 - l0
            r["srt"] = {"rtt": round(s["msRTT"], 1), "loss_pct": round(100 * dl / (dp + dl), 2) if dp + dl > 0 else 0.0,
                        "loss_total": s["packetsReceivedLoss"], "retrans": s["packetsReceivedRetrans"],
                        "link_mbps": round(s["mbpsLinkCapacity"], 1), "remote": s["remoteAddr"]}
        else:
            r["srt"] = None
            r["loss"].clear()

    for name, r in rt.items():
        if r["online"] and name not in seen:
            r["online"] = False
            r["hist"].append(0.0)
            stop_meter(name)
            if split(name)[1] != "program":
                event(split(name)[0], "input_down", f"Entrada {split(name)[1]} perdida")

    for (ch, d), v in add.items():
        db.execute("insert into usage values(?,?,?,?) on conflict(day,channel,direction) "
                   "do update set bytes = bytes + excluded.bytes", (utc().strftime("%Y-%m-%d"), ch, d, v))
    db.commit()

    chans, prev_rec = [], {c["name"]: c.get("recommended") for c in view.get("channels", [])}
    keys = {}
    for c_, r_, k_ in db.execute("select channel, role, key from inputs"):
        keys.setdefault(c_, {})[r_] = k_
    for ch in sorted(names):
        inputs = {}
        for role in ("main", "backup"):
            name = f"{ch}/{role}"
            r = rt.get(name)
            if r and r["online"]:
                silent = silent_for(meters.get(name)) if r["audio"] else 0
                if (silent >= 5) != r.get("sil", False):
                    r["sil"] = silent >= 5
                    event(ch, "audio", f"Entrada {role}: audio en silencio" if r["sil"] else f"Entrada {role}: audio recuperado")
                h, why = health(r, silent)
                ph = ((programs[ch].status().get("health") or {}).get(role) or {}) if ch in programs else {}
                if ph.get("sev") == 2 and ph.get("reasons"):        # el análisis de vídeo manda: congelada = fallo
                    h, why = "bad", ph["reasons"][0]
                elif ph.get("sev") == 1 and ph.get("reasons") and h == "ok":
                    h, why = "warn", ph["reasons"][0]
                inputs[role] = {"role": role, "path": name, "configured": True, "online": True, "protocol": r["protocol"],
                                "since": r["since"], "mbps": r["hist"][-1] if r["hist"] else 0, "hist": list(r["hist"]),
                                "video": r["video"], "audio": r["audio"], "readers": r["readers"], "errors": r["errors"],
                                "srt": r["srt"], "health": h, "reason": why, "fps": ph.get("fps"), "gop": ph.get("gop"),
                                "freeze_s": ph.get("freeze_s", 0), "black_s": ph.get("black_s", 0),
                                "hints": input_hints(r["video"], ph)}
            else:
                inputs[role] = {"role": role, "path": name, "configured": True, "online": False,
                                "hist": list(r["hist"]) if r else [], "health": "down", "reason": "sin señal"}
        # Decisión simulada (la Fase 0 aún no tiene conmutador): main si está sana, si no backup.
        rec = next((i["role"] for i in inputs.values() if i["online"] and i["health"] == "ok"), None) \
            or next((i["role"] for i in inputs.values() if i["online"] and i["health"] == "warn"), None)
        any_on = any(i["online"] for i in inputs.values())
        if any_on and ch not in sess:
            sess[ch] = {"start": now, "in": 0, "out": 0}
        if not any_on:
            sess.pop(ch, None)
        if ch in sess:
            sess[ch]["in"] += add.get((ch, "in"), 0)
            sess[ch]["out"] += add.get((ch, "out"), 0)
        chans.append({"name": ch, "inputs": inputs, "recommended": rec, "session": sess.get(ch), "keys": keys.get(ch, {}), "program": prog_view(ch)})
    view.update(ok=True, error=None, channels=chans, now=now)


def usage():
    month = utc().strftime("%Y-%m")
    rows = db.execute("select channel, direction, sum(bytes) from usage where day like ? group by 1,2", (month + "%",)).fetchall()
    out = {"month_in": 0, "month_out": 0, "by_channel": {}}
    for ch, d, b in rows:
        out["month_" + d] += b
        out["by_channel"].setdefault(ch, {"in": 0, "out": 0})[d] = b
    return out


def read_url(ch):
    return f"{RTMP}/{ch}/program?user=verneta&pass={INTERNAL_KEY}"


_last = {"scan": 0.0, "clean": 0.0}


async def rec_tick():
    flags = {n: (bool(o), bool(a)) for n, o, a in db.execute("select name, rec_on, rec_auto from channels")}
    desired = {}
    for c in view["channels"]:
        on, auto = flags.get(c["name"], (False, False))
        desired[c["name"]] = on or (auto and c["program"]["online"])
    recordings.reconcile(desired, read_url)
    now = time.time()
    if now - _last["scan"] > 5:
        _last["scan"] = now
        await recordings.scan()
    if now - _last["clean"] > 3600:
        _last["clean"] = now
        recordings.cleanup()


def res_tick():
    """Reparte la CPU y la memoria por componente (ver resources.py)."""
    g = {"inputs": {}, "outputs": {}, "record": {}, "convert": {}}
    for r in outputs.runners.values():
        if r["st"].get("pid"):
            g["outputs"].setdefault(r.get("ch", "?"), []).append(r["st"]["pid"])
    for ch, r in recordings.rec.items():
        if r["st"].get("pid"):
            g["record"].setdefault(ch, []).append(r["st"]["pid"])
    for pid, ch in list(recordings.conv_pids.items()):
        g["convert"].setdefault(ch, []).append(pid)
    for name, m in meters.items():
        if m.get("pid"):
            g["inputs"].setdefault(name.split("/")[0], []).append(m["pid"])
    view["resources"] = resources.sample(time.time(), g, {ch: p.cpu_seconds() for ch, p in programs.items()}, view.get("system", {}))


async def loop():
    async with httpx.AsyncClient(timeout=3) as c:
        while True:
            try:
                await sample(c)
                outputs.reconcile(output_rows(), read_url)
                await rec_tick()
                view["system"] = sys_sample()
                res_tick()
            except Exception as e:
                view.update(ok=False, error=type(e).__name__)
            await asyncio.sleep(INTERVAL)


@asynccontextmanager
async def lifespan(_):
    task = asyncio.create_task(loop())
    yield
    task.cancel()
    outputs.stop_all()
    recordings.stop_all()
    for p in programs.values():
        p.stop()
    for p in programs.values():
        p.wait_stopped(2.0)


VERSION = "0.5.0"
app = FastAPI(lifespan=lifespan)


RANK = {"viewer": 1, "operator": 2, "admin": 3}
PUBLIC = {"/api/auth", "/api/login", "/api/setup", "/api/session"}      # /api/auth lo llama MediaMTX
OP_POST = re.compile(r"^/api/channels/[^/]+/(mode|record)$|^/api/recordings/\d+/exports$")
OP_DEL = re.compile(r"^/api/exports/[^/]+$")
OP_PATCH = re.compile(r"^/api/outputs/\d+$")                            # el operador solo puede encender/apagar (se comprueba en el endpoint)


def need_role(method, path):
    if path in ("/api/logout", "/api/me/password"):
        return "viewer"
    if method == "GET":
        return "admin" if path.startswith(("/api/users", "/api/audit")) else "viewer"
    if (method == "POST" and OP_POST.match(path)) or (method == "DELETE" and OP_DEL.match(path)) or (method == "PATCH" and OP_PATCH.match(path)):
        return "operator"
    return "admin"


@app.middleware("http")
async def guard(request: Request, call_next):
    """Exige sesión y rol en toda la API (salvo login/configuración y el callback de MediaMTX); audita las acciones;
    y el panel (HTML/JS) nunca se guarda en caché."""
    path = request.url.path
    if path.startswith("/api/") and path not in PUBLIC:
        user = security.user_from_request(request)
        if not user:
            return JSONResponse({"detail": "No autenticado"}, status_code=401)
        if RANK[user["role"]] < RANK[need_role(request.method, path)]:
            return JSONResponse({"detail": "No tienes permiso para esta acción"}, status_code=403)
        request.state.user = user
        resp = await call_next(request)
        if request.method != "GET" and path != "/api/logout":
            security.audit(user["username"], f"{request.method} {path} → {resp.status_code}")
        return resp
    resp = await call_next(request)
    if not path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/api/state")
def state(request: Request):
    ev = db.execute("select ts, channel, type, message from events order by rowid desc limit 40").fetchall()
    outs = {}
    for o in output_rows():
        st = outputs.status(o["id"]) if o["kind"] == "push" else {"state": "available" if o["enabled"] else "off"}
        outs.setdefault(o["channel"], []).append({**o, "status": st})
    flags = {n: (bool(o), bool(a)) for n, o, a in db.execute("select name, rec_on, rec_auto from channels")}

    def rec_view(name):
        on, auto = flags.get(name, (False, False))
        cur = next((s for s in recordings.sessions(name) if s["live"]), None) if recordings.status(name)["state"] != "off" else None
        return {"on": on, "auto": auto, **recordings.status(name),
                "current": {"start": cur["start"], "duration": cur["duration"], "size": cur["size"]} if cur else None}
    chans = [{**c, "program": {**c["program"], **(programs[c["name"]].status() if c["name"] in programs else {})},   # estado del motor al instante
              "outputs": outs.get(c["name"], []), "recording": rec_view(c["name"])} for c in view["channels"]]
    me = request.state.user
    if me["role"] != "admin":                   # los secretos solo los ve quien debe: claves de salida solo el admin, de entrada también el operador
        for c in chans:
            if me["role"] == "viewer":
                c["keys"] = {}
            for o in c["outputs"]:
                o["key"] = ""
                if me["role"] == "viewer":
                    o["url"] = re.sub(r"(://[^/]+).*", r"\1/…", o["url"])
    disk = recordings.disk()
    totals = {"in_mbps": round(sum(i.get("mbps", 0) for c in chans for i in c["inputs"].values() if i.get("online")), 2),
              "out_mbps": round(sum(o["status"].get("bitrate_kbps", 0) for c in chans for o in c["outputs"] if o["kind"] == "push") / 1000, 2),
              "viewers": sum((c.get("program") or {}).get("readers", 0) for c in chans)}
    return {**view, "me": me, "version": VERSION, "disk": disk, "alerts": build_alerts(chans, disk), "totals": totals, "channels": chans, "usage": usage(), "public": PORTS,
            "events": [{"ts": a, "channel": b, "type": c, "message": d} for a, b, c, d in ev]}


@app.get("/api/meters")
async def meters_stream():
    """Niveles de audio en tiempo real (~10 Hz) por Server-Sent Events."""
    async def gen():
        while True:
            now = time.time()
            data = {n: {"peak": m["peak"], "rms": m["rms"], "age": round(now - m["t"], 2), "silent_s": silent_for(m)}
                    for n, m in meters.items() if m["peak"]}
            yield f"data: {json.dumps(data)}\n\n"
            await asyncio.sleep(0.1)
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/auth")
async def auth(req: Request):
    """MediaMTX consulta aquí cada conexión (authMethod: http). Publicar exige la clave del canal/entrada."""
    b = await req.json()
    action, path, proto = b.get("action"), b.get("path") or "", b.get("protocol") or ""
    pw = str(b.get("password") or "")
    tok = b.get("token") or (parse_qs(b.get("query") or "").get("pass") or [""])[0]   # WebRTC: token Bearer o ?pass=
    ch, _, role = path.rpartition("/")
    row = db.execute("select key from inputs where channel=? and role=?", (ch, role)).fetchone()
    exists = bool(db.execute("select 1 from channels where name=?", (ch,)).fetchone())
    if action == "publish":
        ok = (exists and hmac.compare_digest(pw, INTERNAL_KEY)) if role == "program" else (bool(row) and hmac.compare_digest(pw, row[0]))
    elif action in ("read", "playback"):
        if exists and hmac.compare_digest(pw, INTERNAL_KEY):   # servicios internos (conmutador, salidas)
            ok = True
        elif role == "program" and exists:   # program: panel y servicios internos siempre; SRT/RTMP externos solo con una salida pull activa
            ok = proto == "rtsp" or (proto == "webrtc" and security.check_preview_token(tok, path)) or bool(db.execute(
                "select 1 from outputs where channel=? and kind='pull' and protocol=? and enabled=1", (ch, proto)).fetchone())
        else:
            ok = bool(row) and (proto == "rtsp" or (proto == "webrtc" and security.check_preview_token(tok, path)))   # preview de main/backup con token
    else:
        ok = False
    return Response(status_code=200 if ok else 401)


@app.post("/api/channels")
async def create_channel(req: Request):
    name = str((await req.json()).get("name", "")).strip().lower()
    if not NAME.match(name):
        raise HTTPException(400, "Nombre no válido: minúsculas, números, - y _ (máx. 40).")
    if db.execute("select 1 from channels where name=?", (name,)).fetchone():
        raise HTTPException(409, "Ya existe un canal con ese nombre.")
    db.execute("insert into channels(name, created) values(?,?)", (name, utc().isoformat(timespec="seconds")))
    for role in ("main", "backup"):
        db.execute("insert into inputs values(?,?,?)", (name, role, new_key()))
    db.commit()
    event(name, "channel", "Canal creado")
    return {"name": name}


@app.post("/api/channels/{name}/inputs/{role}/rotate-key")
def rotate_key(name: str, role: str):
    if not db.execute("select 1 from inputs where channel=? and role=?", (name, role)).fetchone():
        raise HTTPException(404, "Entrada no encontrada")
    db.execute("update inputs set key=? where channel=? and role=?", (new_key(), name, role))
    db.commit()
    event(name, "key", f"Clave de {role} regenerada")
    return {"ok": True}


@app.delete("/api/channels/{name}")
def delete_channel(name: str):
    db.execute("delete from inputs where channel=?", (name,))
    db.execute("delete from outputs where channel=?", (name,))
    p = programs.pop(name, None)
    if p:
        p.stop()
    db.execute("delete from channels where name=?", (name,))
    db.commit()
    for role in ("main", "backup"):
        rt.pop(f"{name}/{role}", None)
        stop_meter(f"{name}/{role}")
    sess.pop(name, None)
    return {"ok": True}


PUSH = {"rtmp": "rtmp://", "rtmps": "rtmps://", "srt": "srt://"}


def exists_channel(name):
    return bool(db.execute("select 1 from channels where name=?", (name,)).fetchone())


def check_output(o):
    if o["kind"] == "push":
        if o["protocol"] not in PUSH or not o["url"].startswith(PUSH[o["protocol"]]):
            raise HTTPException(400, "La URL debe empezar por " + PUSH.get(o["protocol"], "rtmp:// / rtmps:// / srt://"))
    elif o["kind"] == "pull":
        if o["protocol"] not in ("srt", "rtmp"):
            raise HTTPException(400, "Pull: protocolo SRT o RTMP")
        o["url"] = o["key"] = ""
    else:
        raise HTTPException(400, "Tipo de salida no válido")
    if not o["name"]:
        raise HTTPException(400, "Falta el nombre de la salida")


@app.post("/api/channels/{name}/mode")
async def set_mode(name: str, req: Request):
    b = await req.json()
    mode, locked = b.get("mode", "auto"), 1 if b.get("locked") else 0
    if mode not in ("auto", "main", "backup"):
        raise HTTPException(400, "Modo no válido")
    if not exists_channel(name):
        raise HTTPException(404, "Canal no encontrado")
    db.execute("update channels set mode=?, locked=? where name=?", (mode, locked, name))
    db.commit()
    if name in programs:
        programs[name].set_mode(mode, locked)
    event(name, "mode", f"Conmutación: {mode}" + (" + lock" if locked else ""))
    return {"ok": True}


@app.post("/api/channels/{name}/outputs")
async def add_output(name: str, req: Request):
    if not exists_channel(name):
        raise HTTPException(404, "Canal no encontrado")
    b = await req.json()
    o = {"kind": str(b.get("kind", "")), "protocol": str(b.get("protocol", "")), "name": str(b.get("name", "")).strip()[:60],
         "url": str(b.get("url", "")).strip(), "key": str(b.get("key", "")).strip()}
    check_output(o)
    cur = db.execute("insert into outputs(channel, name, kind, protocol, url, key, enabled) values(?,?,?,?,?,?,1)",
                     (name, o["name"], o["kind"], o["protocol"], o["url"], o["key"]))
    db.commit()
    event(name, "output", f"Salida «{o['name']}» creada")
    return {"id": cur.lastrowid}


@app.patch("/api/outputs/{oid}")
async def edit_output(oid: int, req: Request):
    cur = next((o for o in output_rows() if o["id"] == oid), None)
    if not cur:
        raise HTTPException(404, "Salida no encontrada")
    b = await req.json()
    if req.state.user["role"] != "admin" and set(b) - {"enabled"}:
        raise HTTPException(403, "Un operador solo puede encender o apagar salidas")
    new = {**cur, **{k: (str(v).strip() if k != "enabled" else bool(v)) for k, v in b.items() if k in ("name", "protocol", "url", "key", "enabled")}}
    check_output(new)
    db.execute("update outputs set name=?, protocol=?, url=?, key=?, enabled=? where id=?",
               (new["name"], new["protocol"], new["url"], new["key"], int(new["enabled"]), oid))
    db.commit()
    if new["enabled"] != cur["enabled"]:
        event(cur["channel"], "output", f"Salida «{new['name']}» {'activada' if new['enabled'] else 'apagada'}")
    return {"ok": True}


@app.delete("/api/outputs/{oid}")
def delete_output(oid: int):
    cur = next((o for o in output_rows() if o["id"] == oid), None)
    db.execute("delete from outputs where id=?", (oid,))
    db.commit()
    if cur:
        event(cur["channel"], "output", f"Salida «{cur['name']}» eliminada")
    return {"ok": True}


@app.post("/api/channels/{name}/record")
async def set_record(name: str, req: Request):
    b = await req.json()
    cur = db.execute("select rec_on, rec_auto from channels where name=?", (name,)).fetchone()
    if not cur:
        raise HTTPException(404, "Canal no encontrado")
    on = bool(b["on"]) if "on" in b else bool(cur[0])
    auto = bool(b["auto"]) if "auto" in b else bool(cur[1])
    db.execute("update channels set rec_on=?, rec_auto=? where name=?", (int(on), int(auto), name))
    db.commit()
    if on != bool(cur[0]):
        event(name, "record", "Grabación iniciada" if on else "Grabación detenida")
    if auto != bool(cur[1]):
        event(name, "record", "Grabación automática " + ("activada" if auto else "desactivada"))
    await rec_tick()          # aplica el cambio ya, sin esperar al siguiente ciclo
    return {"ok": True}


@app.get("/api/recordings")
def list_recordings(channel: str = ""):
    ss = [{**{k: s[k] for k in ("id", "channel", "start", "duration", "playable", "size", "live")}, "segments": len(s["segments"])}
          for s in recordings.sessions(channel or None)[:300]]
    return {"sessions": ss, "exports": recordings.list_exports(), "disk": recordings.disk()}


@app.get("/api/recordings/{sid}/play")
async def play_recording(sid: int):   # async: el remux se lanza como tarea en segundo plano
    s = recordings.get_session(sid)
    if not s:
        raise HTTPException(404, "Grabación no encontrada")
    st, name = recordings.prepare(s)
    return {"state": st, "url": f"/api/media/play/{name}" if st == "ready" else None, "duration": s["playable"], "live": s["live"]}


@app.get("/api/media/play/{name}")
def media_play(name: str, download: int = 0):
    path = os.path.join(recordings.CACHE_DIR, name)
    if not re.fullmatch(r"[0-9]+-[0-9]+-[0-9]+\.mp4", name) or not os.path.exists(path):
        raise HTTPException(404, "Archivo no disponible")
    return FileResponse(path, media_type="video/mp4", filename=("grabacion-" + name) if download else None)


@app.post("/api/recordings/{sid}/exports")
async def create_export(sid: int, req: Request):
    s = recordings.get_session(sid)
    if not s or not s["files"]:
        raise HTTPException(404, "Grabación no disponible")
    b = await req.json()
    try:
        a, e = float(b.get("start")), float(b.get("end"))
    except (TypeError, ValueError):
        raise HTTPException(400, "Tiempos no válidos")
    mode = b.get("mode", "fast")
    if mode not in ("fast", "precise") or not (0 <= a < e <= s["playable"] + 0.5) or e - a > 4 * 3600:
        raise HTTPException(400, "Rango de recorte no válido")
    return {"id": recordings.start_export(s, a, min(e, s["playable"]), mode)}


@app.get("/api/exports/{eid}/download")
def download_export(eid: str):
    r = db.execute("select file from exports where id=? and state='done'", (eid,)).fetchone()
    path = os.path.join(recordings.EXPORT_DIR, r[0]) if r else ""
    if not r or not os.path.exists(path):
        raise HTTPException(404, "Exportación no disponible")
    return FileResponse(path, media_type="video/mp4", filename=r[0])


@app.delete("/api/recordings/{sid}")
def delete_recording(sid: int):
    s = recordings.get_session(sid)
    if not s:
        raise HTTPException(404, "Grabación no encontrada")
    if s["live"]:
        raise HTTPException(409, "La grabación está en curso")
    recordings.delete_session(s)
    return {"ok": True}


@app.delete("/api/exports/{eid}")
def delete_export(eid: str):
    recordings.delete_export(eid)
    return {"ok": True}


def set_cookie(resp, request, token):
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    resp.set_cookie("vn_session", token, max_age=security.SESSION_SECONDS, httponly=True, samesite="lax", secure=secure, path="/")
    return resp


def start_session(request, user, status=200):
    token = security.new_session(user["id"])
    return set_cookie(JSONResponse({"user": user}, status_code=status), request, token)


@app.get("/api/session")
def session_info(request: Request):
    user = security.user_from_request(request)
    if user:
        return {"user": user}
    return JSONResponse({"setup_needed": security.count_users() == 0}, status_code=401)


@app.post("/api/setup")
async def setup(request: Request):
    if security.count_users() > 0:
        raise HTTPException(409, "Ya hay usuarios creados")
    b = await request.json()
    try:
        uid = security.create_user(str(b.get("username", "")).strip(), str(b.get("password", "")), "admin")
    except ValueError as e:
        raise HTTPException(400, str(e))
    security.audit(b["username"], "Administrador inicial creado")
    return start_session(request, {"id": uid, "username": b["username"].strip(), "role": "admin", "disabled": False})


@app.post("/api/login")
async def login(request: Request):
    b = await request.json()
    name, pw = str(b.get("username", "")).strip(), str(b.get("password", ""))
    key = f"{request.client.host if request.client else '?'}|{name.lower()}"
    if security.rate_limited(key):
        raise HTTPException(429, "Demasiados intentos. Espera unos minutos.")
    user = security.authenticate(name, pw)
    if not user:
        security.record_fail(key)
        security.audit(name or "?", "Inicio de sesión fallido")
        raise HTTPException(401, "Usuario o contraseña incorrectos")
    security.clear_fails(key)
    security.audit(user["username"], "Inicio de sesión")
    return start_session(request, user)


@app.post("/api/logout")
def logout(request: Request):
    tok = request.cookies.get("vn_session")
    if tok:
        security.end_session(tok)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("vn_session", path="/")
    return resp


@app.post("/api/me/password")
async def my_password(request: Request):
    b = await request.json()
    try:
        security.change_own_password(request.state.user["id"], str(b.get("current", "")), str(b.get("new", "")), request.cookies.get("vn_session", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    security.audit(request.state.user["username"], "Contraseña cambiada")
    return {"ok": True}


@app.get("/api/preview-token")
def preview_token(path: str, request: Request):
    ch, _, role = path.rpartition("/")
    if role not in ("main", "backup", "program") or not exists_channel(ch):
        raise HTTPException(404, "Ruta no válida")
    return {"token": security.preview_token(path)}


@app.get("/api/users")
def users_list():
    return {"users": security.list_users(), "audit": security.list_audit()}


@app.post("/api/users")
async def users_create(request: Request):
    b = await request.json()
    try:
        uid = security.create_user(str(b.get("username", "")).strip(), str(b.get("password", "")), str(b.get("role", "viewer")))
    except ValueError as e:
        raise HTTPException(400, str(e))
    security.audit(request.state.user["username"], f"Usuario creado: {b['username'].strip()} ({b.get('role')})")
    return {"id": uid}


@app.patch("/api/users/{uid}")
async def users_update(uid: int, request: Request):
    b = await request.json()
    try:
        name = security.update_user(uid, role=b.get("role"), disabled=b.get("disabled"), password=b.get("password"))
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    what = ", ".join(k for k in ("role", "disabled", "password") if k in b)
    security.audit(request.state.user["username"], f"Usuario modificado: {name} ({what})")
    return {"ok": True}


@app.delete("/api/users/{uid}")
def users_delete(uid: int, request: Request):
    if uid == request.state.user["id"]:
        raise HTTPException(400, "No puedes eliminar tu propio usuario")
    try:
        name = security.delete_user(uid)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    security.audit(request.state.user["username"], f"Usuario eliminado: {name}")
    return {"ok": True}


app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")

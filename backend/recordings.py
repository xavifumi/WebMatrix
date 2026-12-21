"""Grabación de `program` (ffmpeg -c copy a fMP4 segmentado), índice, reproducción remuxada y exportaciones."""
import asyncio, logging, os, re, shutil, subprocess, time, uuid
from datetime import datetime, timezone

log = logging.getLogger("recordings")
REC_DIR = os.getenv("RECORDINGS_DIR", "/recordings")
CACHE_DIR = os.getenv("CACHE_DIR", "/data/cache")
EXPORT_DIR = os.getenv("EXPORT_DIR", "/data/exports")
SEG_SECONDS = int(os.getenv("RECORD_SEGMENT_SECONDS", 1800))   # un archivo cada 30 min
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", 14))          # 0 = no borrar nunca
GAP = 5.0                                                      # s máx. entre segmentos para considerarlos una sola grabación
db = None
rec = {}       # canal -> {"task", "st"}
jobs = {}      # sesión -> {"state", "error"}
tasks = set()
conv_pids = {}  # pid de ffmpeg de conversión (remux y exportaciones) -> canal, para el reparto de recursos


def init(conn):
    global db
    db = conn
    db.executescript("""
create table if not exists recordings(id integer primary key autoincrement, channel text, file text unique,
  start real, duration real, size integer, done integer default 0);
create table if not exists exports(id text primary key, channel text, mode text, state text, progress real default 0,
  file text, created real, error text, t0 real, a real, b real);
""")
    for d in (REC_DIR, CACHE_DIR, EXPORT_DIR):
        os.makedirs(d, exist_ok=True)
    db.execute("update exports set state='error', error='Interrumpida al reiniciar' where state='running'")
    db.commit()


# ---------------- grabador ----------------
def rec_cmd(ch, read_url):
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1", "-i", read_url, "-c", "copy",
            "-f", "segment", "-segment_time", str(SEG_SECONDS), "-strftime", "1", "-reset_timestamps", "1",
            "-segment_format", "mp4", "-segment_format_options", "movflags=frag_keyframe+empty_moov+default_base_moof",
            f"{REC_DIR}/{ch}/%Y%m%d-%H%M%S.mp4"]


async def _record(ch, read_url, st):
    os.makedirs(f"{REC_DIR}/{ch}", exist_ok=True)
    attempts = 0
    while True:
        st.update(state="waiting")
        proc, err, live_since = None, "", None
        try:
            proc = await asyncio.create_subprocess_exec(*rec_cmd(ch, read_url), stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE, env={**os.environ, "TZ": "UTC"})
            st["pid"] = proc.pid

            async def read_err():
                nonlocal err
                async for raw in proc.stderr:
                    line = raw.decode(errors="ignore").strip()
                    if line:
                        err = line[-200:]

            et = asyncio.create_task(read_err())
            async for raw in proc.stdout:
                k, _, _ = raw.decode(errors="ignore").strip().partition("=")
                if k == "progress" and st["state"] != "recording":
                    st.update(state="recording", since=time.time(), error=""); live_since = time.time()
            await proc.wait(); et.cancel()
        finally:
            if proc and proc.returncode is None:
                proc.terminate()                      # SIGTERM: ffmpeg cierra el segmento limpiamente
                try: await asyncio.wait_for(proc.wait(), 5)
                except Exception: proc.kill()
        attempts = 0 if live_since and time.time() - live_since > 20 else attempts + 1
        st.update(state="waiting", error=err or "conexión cerrada", since=None)
        await asyncio.sleep(min(15, 2 ** min(attempts, 4)))


def reconcile(desired, read_url_fn):
    """desired: {canal: bool}. Arranca o detiene el grabador de cada canal."""
    for ch in list(rec):
        if not desired.get(ch):
            rec.pop(ch)["task"].cancel()
    for ch, want in desired.items():
        if want and ch not in rec:
            st = {"state": "waiting", "since": None, "error": ""}
            rec[ch] = {"st": st, "task": asyncio.create_task(_record(ch, read_url_fn(ch), st))}


def status(ch):
    r = rec.get(ch)
    return dict(r["st"]) if r else {"state": "off"}


def stop_all():
    for ch in list(rec):
        rec.pop(ch)["task"].cancel()


# ---------------- índice ----------------
def probe(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out)
    except Exception:
        return None


def _gather(done):
    """Mira el disco (y sondea con ffprobe los archivos ya cerrados). No toca la base de datos: se puede ejecutar en un hilo."""
    now, facts = time.time(), []
    for ch in sorted(os.listdir(REC_DIR)) if os.path.isdir(REC_DIR) else []:
        d = f"{REC_DIR}/{ch}"
        if not os.path.isdir(d):
            continue
        for f in sorted(os.listdir(d)):
            m = re.fullmatch(r"(\d{8})-(\d{6})\.mp4", f)
            if not m:
                continue
            rel = f"{ch}/{f}"
            start = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp()
            stt = os.stat(f"{d}/{f}")
            closed = now - stt.st_mtime > 20 and rel not in done      # nadie escribe ya en él y aún no estaba cerrado
            facts.append((rel, ch, start, stt.st_mtime, stt.st_size, probe(f"{d}/{f}") if closed else None, closed))
    return facts


def _apply(facts):
    seen = set()
    for rel, ch, start, mtime, size, dur, closed in facts:
        seen.add(rel)
        row = db.execute("select id, done from recordings where file=?", (rel,)).fetchone()
        live_dur = max(mtime - start, 0)
        if not row:
            db.execute("insert into recordings(channel, file, start, duration, size, done) values(?,?,?,?,?,0)", (ch, rel, start, live_dur, size))
            row = db.execute("select id, done from recordings where file=?", (rel,)).fetchone()
        if row[1]:
            continue
        if closed:
            db.execute("update recordings set duration=?, size=?, done=1 where id=?", (dur or live_dur, size, row[0]))
        else:
            db.execute("update recordings set duration=?, size=? where id=?", (live_dur, size, row[0]))
    for rid, f in db.execute("select id, file from recordings").fetchall():
        if f not in seen:
            db.execute("delete from recordings where id=?", (rid,))
    db.commit()


async def scan():
    done = {f for (f,) in db.execute("select file from recordings where done=1")}
    _apply(await asyncio.to_thread(_gather, done))


def cleanup():
    now = time.time()
    if RETENTION_DAYS > 0:
        for rid, f in db.execute("select id, file from recordings where done=1 and start < ?", (now - RETENTION_DAYS * 86400,)).fetchall():
            try: os.remove(f"{REC_DIR}/{f}")
            except OSError: pass
            db.execute("delete from recordings where id=?", (rid,))
    for d, days in ((CACHE_DIR, 2), (EXPORT_DIR, 14)):
        for f in os.listdir(d):
            p = f"{d}/{f}"
            if os.path.isfile(p) and now - os.stat(p).st_mtime > days * 86400:
                os.remove(p)
    db.commit()


def sessions(channel=None):
    q = "select id, channel, file, start, duration, size, done from recordings" + (" where channel=?" if channel else "") + " order by channel, start"
    out, cur = [], None
    for rid, ch, f, start, dur, size, done in db.execute(q, (channel,) if channel else ()):
        seg = {"id": rid, "file": f, "start": start, "duration": dur, "size": size, "done": bool(done)}
        if cur and cur["channel"] == ch and abs(cur["end"] - start) <= GAP:
            cur["segments"].append(seg)
        else:
            cur = {"id": rid, "channel": ch, "segments": [seg]}
            out.append(cur)
        cur["end"] = start + dur
    for s in out:
        segs = s["segments"]
        s.update(start=segs[0]["start"], duration=sum(x["duration"] for x in segs), size=sum(x["size"] for x in segs),
                 live=any(not x["done"] for x in segs), files=[x["file"] for x in segs if x["done"]],
                 playable=sum(x["duration"] for x in segs if x["done"]))
        del s["end"]
    return sorted(out, key=lambda s: -s["start"])


def get_session(sid):
    return next((s for s in sessions() if s["id"] == sid), None)


def disk():
    u = shutil.disk_usage(REC_DIR)
    used = db.execute("select coalesce(sum(size),0) from recordings").fetchone()[0]
    return {"total": u.total, "free": u.free, "recordings": used, "retention_days": RETENTION_DAYS, "segment_seconds": SEG_SECONDS}


# ---------------- reproducción (remux a MP4 con índice) ----------------
def play_name(s):
    return f"{s['id']}-{len(s['files'])}-{sum(os.path.getsize(f'{REC_DIR}/{f}') for f in s['files'] if os.path.exists(f'{REC_DIR}/{f}'))}.mp4"


async def _remux(s):
    name = play_name(s); path = f"{CACHE_DIR}/{name}"; tmp = path + ".part.mp4"; lst = f"{CACHE_DIR}/{s['id']}.txt"
    jobs[s["id"]] = {"state": "preparing"}
    with open(lst, "w") as fh:
        fh.write("".join(f"file '{REC_DIR}/{f}'\n" for f in s["files"]))
    proc = await asyncio.create_subprocess_exec("ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst,
                                                "-c", "copy", "-movflags", "+faststart", "-f", "mp4", tmp, stderr=asyncio.subprocess.PIPE)
    conv_pids[proc.pid] = s["channel"]
    _, err = await proc.communicate()
    conv_pids.pop(proc.pid, None)
    if proc.returncode == 0:
        os.replace(tmp, path); jobs[s["id"]] = {"state": "ready"}
    else:
        jobs[s["id"]] = {"state": "error", "error": err.decode(errors="ignore")[-200:]}


def prepare(s):
    """Devuelve (estado, nombre). Lanza el remux en segundo plano si hace falta."""
    if not s["files"]:
        return "empty", None
    name = play_name(s)
    if os.path.exists(f"{CACHE_DIR}/{name}"):
        return "ready", name
    if jobs.get(s["id"], {}).get("state") != "preparing":
        t = asyncio.create_task(_remux(s)); tasks.add(t); t.add_done_callback(tasks.discard)
    return jobs.get(s["id"], {}).get("state", "preparing"), name


# ---------------- exportaciones (recorte) ----------------
def export_row(r):
    k = ("id", "channel", "mode", "state", "progress", "file", "created", "error", "t0", "a", "b")
    return dict(zip(k, r))


def list_exports():
    return [export_row(r) for r in db.execute("select id, channel, mode, state, progress, file, created, error, t0, a, b from exports order by created desc limit 30")]


async def _export(eid, s, a, b, mode):
    try:
        while True:
            st, name = prepare(s)
            if st == "ready": break
            if st in ("error", "empty"): raise RuntimeError("No se pudo preparar la grabación")
            await asyncio.sleep(0.5)
        src, dur = f"{CACHE_DIR}/{name}", b - a
        out = f"{s['channel']}_{datetime.fromtimestamp(s['start'] + a, timezone.utc):%Y%m%d-%H%M%S}_{mode}_{eid}.mp4"
        cut = (["-ss", f"{a:.3f}", "-i", src, "-t", f"{dur:.3f}", "-c", "copy"] if mode == "fast"
               else ["-i", src, "-ss", f"{a:.3f}", "-t", f"{dur:.3f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac"])
        proc = await asyncio.create_subprocess_exec("ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-nostats", "-progress", "pipe:1",
                                                    *cut, "-movflags", "+faststart", f"{EXPORT_DIR}/{out}",
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        conv_pids[proc.pid] = s["channel"]

        async def errs():
            return (await proc.stderr.read()).decode(errors="ignore")[-200:]

        et = asyncio.create_task(errs())
        async for raw in proc.stdout:
            k, _, v = raw.decode(errors="ignore").strip().partition("=")
            if k == "out_time_us" and v.lstrip("-").isdigit():
                db.execute("update exports set progress=? where id=?", (min(0.99, max(0, int(v) / 1e6 / dur)), eid)); db.commit()
        await proc.wait()
        conv_pids.pop(proc.pid, None)
        if proc.returncode != 0:
            raise RuntimeError(await et)
        db.execute("update exports set state='done', progress=1, file=? where id=?", (out, eid))
    except Exception as e:
        db.execute("update exports set state='error', error=? where id=?", (str(e)[:200], eid))
    db.commit()


def start_export(s, a, b, mode):
    eid = uuid.uuid4().hex[:8]
    db.execute("insert into exports(id, channel, mode, state, progress, created, t0, a, b) values(?,?,?,?,?,?,?,?,?)",
               (eid, s["channel"], mode, "running", 0, time.time(), s["start"], a, b))
    db.commit()
    t = asyncio.create_task(_export(eid, s, a, b, mode)); tasks.add(t); t.add_done_callback(tasks.discard)
    return eid


def delete_session(s):
    for seg in s["segments"]:
        try: os.remove(f"{REC_DIR}/{seg['file']}")
        except OSError: pass
        db.execute("delete from recordings where id=?", (seg["id"],))
    db.commit()


def delete_export(eid):
    r = db.execute("select file from exports where id=?", (eid,)).fetchone()
    if r and r[0]:
        try: os.remove(f"{EXPORT_DIR}/{r[0]}")
        except OSError: pass
    db.execute("delete from exports where id=?", (eid,)); db.commit()

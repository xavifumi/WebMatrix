#!/usr/bin/env python3
"""Pruebas de fallos inyectados contra MediaMTX real + backend + ffmpeg.

Uso: python3 tests/faults.py CASO [duración_s]
Casos: sano | congelar | negro | caida | ambas_congeladas | sinvideo | sinaudio | cortes | pausa
(cortes = paradas breves repetidas de main; pausa = una parada larga; duración con STALL=segundos)
Mide cuándo cambia el programa y cuánto tiempo ve la imagen congelada un espectador conectado a `program`.
Requiere: mediamtx, ffmpeg y la librería av. Variables: MEDIAMTX_BIN, MEDIAMTX_CFG, BACKEND_DIR.
"""
import http.cookiejar, json, os, signal, subprocess, sys, threading, time, urllib.request

CASE = sys.argv[1] if len(sys.argv) > 1 else "sano"
DUR = float(sys.argv[2]) if len(sys.argv) > 2 else 45
FAULT_AT = float(os.getenv("FAULT_AT", 14))           # s tras arrancar los emisores (con keyframes de 8 s hay que dar más margen)
HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.getenv("BACKEND_DIR", os.path.join(HERE, "..", "backend"))
MTX, MTX_CFG = os.getenv("MEDIAMTX_BIN", "./mediamtx"), os.getenv("MEDIAMTX_CFG", "t4.yml")
procs, T0 = [], time.time()
sys.path.insert(0, BACKEND)


def run(cmd, log=None, **kw):
    out = open(log, "w") if log else subprocess.DEVNULL
    p = subprocess.Popen(cmd, start_new_session=True, stdout=out, stderr=out, **kw); procs.append(p); return p


def cleanup():
    for p in procs:
        try: os.killpg(p.pid, signal.SIGKILL)
        except Exception: pass


jar = http.cookiejar.CookieJar(); op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def api(path, body=None):
    req = urllib.request.Request("http://127.0.0.1:8080" + path, data=json.dumps(body).encode() if body is not None else None, headers={"Content-Type": "application/json"})
    return json.load(op.open(req, timeout=5))


def video_args(fault_t, kind):
    """Argumentos de ffmpeg para un emisor sano o con un fallo a los fault_t segundos."""
    src = ["-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25" if kind == "main" else "testsrc=size=1280x720:rate=25"]
    aud = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
    if fault_t is None or CASE in ("sano", "caida", "pausa", "cortes", "sinaudio", "sinvideo"):
        return src + aud, []
    f = int(fault_t * 25)
    if CASE in ("congelar", "ambas_congeladas"):
        return src + aud, ["-filter_complex", f"[0:v]split=2[a][b];[a][b]freezeframes=first={f}:last=999999:replace={f - 1}[v]", "-map", "[v]", "-map", "1:a"]
    if CASE == "negro":
        return src + ["-f", "lavfi", "-i", "color=c=black:s=1280x720:r=25"] + aud, ["-filter_complex", f"[0:v][1:v]overlay=enable='gte(t,{fault_t})'[v]", "-map", "[v]", "-map", "2:a"]


def encoder(url_fmt, kind, fault_t, secs):
    ins, filt = video_args(fault_t, kind)
    enc = ["-c:v", "libx264", "-preset", "veryfast", "-b:v", "1500k", "-g", "50", "-pix_fmt", "yuv420p", "-ac", "2", "-ar", "48000", "-c:a", "aac", "-b:a", "96k"]
    if os.getenv("OBSLIKE"):    # ajustes típicos de OBS: bitrate constante (CBR), keyframes cada ~8 s, fotogramas B y perfil High
        enc = ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-b:v", "3000k", "-minrate", "3000k", "-maxrate", "3000k", "-bufsize", "6000k",
               "-x264-params", "nal-hrd=cbr:force-cfr=1", "-g", "250", "-keyint_min", "250", "-bf", "2", "-r", "30", "-pix_fmt", "yuv420p",
               "-ac", "2", "-ar", "48000", "-c:a", "aac", "-b:a", "160k"]
    return ["ffmpeg", "-loglevel", "error", "-re"] + ins + filt + enc + ["-t", str(secs)] + url_fmt


try:
    run([MTX, MTX_CFG], log="/tmp/f_mtx.log"); time.sleep(2)
    env = {**os.environ, "ADMIN_USER": "admin", "ADMIN_PASSWORD": "clave-admin-1", "INTERNAL_KEY": "testkey123", "RECORDINGS_DIR": "/tmp/f_rec", "CACHE_DIR": "/tmp/f_cache",
           "EXPORT_DIR": "/tmp/f_exp", "MEDIAMTX_API": "http://127.0.0.1:9997", "MEDIAMTX_RTSP": "rtsp://127.0.0.1:8554", "MEDIAMTX_RTMP": "rtmp://127.0.0.1:1935",
           "DB_PATH": f"/tmp/f_{CASE}.db", "STATIC_DIR": os.path.join(BACKEND, "static")}
    if os.path.exists(env["DB_PATH"]): os.remove(env["DB_PATH"])
    run(["python3", "-m", "uvicorn", "main:app", "--port", "8080"], log="/tmp/f_backend.log", cwd=BACKEND, env=env)
    for _ in range(60):
        try: api("/api/session"); break
        except Exception as e:
            if getattr(e, "code", None) == 401: break
            time.sleep(0.5)
    api("/api/login", {"username": "admin", "password": "clave-admin-1"}); api("/api/channels", {"name": "evento"}); time.sleep(4)
    keys = api("/api/state")["channels"][0]["keys"]
    secs = DUR + 5
    if CASE in ("sinaudio", "sinvideo"):     # emisor sano -> relé que deja de enviar solo el audio (o solo el vídeo)
        enc_p = subprocess.Popen(encoder(["-f", "mpegts", "pipe:1"], "main", None, secs), start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL); procs.append(enc_p)
        main = run(["python3", os.path.join(HERE, "relay.py"), f"rtmp://127.0.0.1:1935/evento/main?user=verneta&pass={keys['main']}", "audio" if CASE == "sinaudio" else "video", str(FAULT_AT)], stdin=enc_p.stdout)
    else:
        main = run(encoder([f"-f", "mpegts", f"srt://127.0.0.1:8890?streamid=publish:evento/main:verneta:{keys['main']}&pkt_size=1316"], "main", FAULT_AT, secs))
    run(encoder(["-f", "flv", f"rtmp://127.0.0.1:1935/evento/backup?user=verneta&pass={keys['backup']}"], "backup", FAULT_AT if CASE == "ambas_congeladas" else None, secs))
    start = time.time()

    stall = float(os.getenv("STALL") or ("0.3" if CASE == "cortes" else "3"))

    def staller():                                       # simula una red que se atasca: congela el emisor sin cerrar la conexión
        time.sleep(max(0, FAULT_AT - (time.time() - start)))
        while time.time() - start < DUR - 4:
            os.killpg(main.pid, signal.SIGSTOP); time.sleep(stall); os.killpg(main.pid, signal.SIGCONT)
            if CASE == "pausa": break
            time.sleep(4)
    if CASE in ("pausa", "cortes"): threading.Thread(target=staller, daemon=True).start()

    # ----- espectador: lee `program` y mide cuánto tiempo se queda la imagen sin cambiar -----
    import av
    from health import thumb, diff
    view = {"frames": [], "err": None}

    def viewer():
        try:
            for _ in range(60):
                try: c = av.open("rtmp://127.0.0.1:1935/evento/program?user=verneta&pass=testkey123", timeout=(5, 5)); break
                except Exception: time.sleep(0.5)
            ref = None
            for fr in c.decode(video=0):
                th = thumb(fr); now = time.time()
                if ref is None or diff(ref, th) > 2.0:        # se compara con la última imagen contada: el movimiento lento se acumula
                    view["frames"].append(now); ref = th
                if now - start > DUR: break
        except Exception as e: view["err"] = str(e)
    if not os.getenv("NOVIEWER"): threading.Thread(target=viewer, daemon=True).start()      # NOVIEWER=1: sin espectador (menos CPU)

    be = procs[1].pid                                   # proceso del backend (uvicorn)
    def cpu_ticks():
        f = open(f"/proc/{be}/stat").read().rsplit(")", 1)[1].split(); return int(f[11]) + int(f[12])
    cpu_marks = {}
    states, killed, last_inputs = [], None, {}
    while time.time() - start < DUR:
        el = time.time() - start
        for mark in (8, 12, FAULT_AT + 1, DUR - 1):
            if el >= mark and mark not in cpu_marks: cpu_marks[mark] = (cpu_ticks(), time.time())
        if CASE == "caida" and killed is None and time.time() - start >= FAULT_AT:
            os.killpg(main.pid, signal.SIGKILL); killed = time.time()
        try:
            st = api("/api/state"); c = st["channels"][0]; pr = c["program"]; last_inputs = c["inputs"]
            states.append((time.time(), pr.get("active"), c["inputs"]["main"].get("reason"), c["inputs"]["main"].get("health"), c["inputs"]["backup"].get("reason"), [a["text"] for a in st["alerts"] if a["channel"] == "evento"], st["events"]))
        except Exception: pass
        time.sleep(0.25)

    # ----- resultados -----
    rel = lambda t: round(t - start, 1)
    ch = [(rel(t), a) for (t, a, *_), prev in zip(states[1:], states) if a != prev[1]]
    print(f"== caso: {CASE}  ({DUR:.0f} s)")
    print("  cambios de fuente activa (t desde el inicio, nueva fuente):", [x for x in ch if x[1]] or "ninguno")
    fz = view["frames"]
    gaps = sorted(((b - a, a) for a, b in zip(fz, fz[1:])), reverse=True)[:1]
    if gaps: print(f"  espectador de program: mayor tramo con la imagen sin cambiar = {gaps[0][0]:.1f} s (desde t={rel(gaps[0][1])} s)")
    print("  espectador: fotogramas distintos vistos =", len(fz), "| error:", view["err"])
    tk = os.sysconf("SC_CLK_TCK")
    pct = lambda a, b: 100 * (cpu_marks[b][0] - cpu_marks[a][0]) / tk / (cpu_marks[b][1] - cpu_marks[a][1])
    try:
        print(f"  CPU del backend (2 fuentes 720p + analizador): antes del fallo {pct(8, FAULT_AT + 1 - 1 if (FAULT_AT + 1 - 1) in cpu_marks else 12):.0f} % de un núcleo | tras el fallo {pct(FAULT_AT + 1, DUR - 1):.0f} %")
    except Exception as e: print("  CPU: n/d", e)
    first = next(((rel(t), r) for t, a, r, h, br, al, ev in states if h in ("warn", "bad") and r and "sin paquetes" not in r), None)
    if first: print("  primer aviso de la entrada main:", first)
    if os.getenv("TIMELINE"):          # evolución del estado de las dos entradas (solo cuando cambia)
        prev = None
        for t, a, mr, mh, br, al, ev in states:
            cur = (a, mr, br)
            if cur != prev: print(f"    t={rel(t):5} activa={a} | main: {mr} | backup: {br}"); prev = cur
    last = states[-1]
    try: print("  avisos del backend:", [l.strip()[:110] for l in open("/tmp/f_backend.log") if "WARNING" in l][:4] or "ninguno")
    except Exception: pass
    print("  consejos para el encoder (main):", (last_inputs.get("main") or {}).get("hints") or "ninguno", "| fps/GOP:", (last_inputs.get("main") or {}).get("fps"), (last_inputs.get("main") or {}).get("gop"))
    print("  estado final: activa =", last[1], "| main:", last[2], "| backup:", last[4], "| alertas:", last[5])
    print("  eventos:", [e["message"] for e in last[6] if e["channel"] == "evento"][:8])
    if killed: print(f"  (main cortada en t={rel(killed)} s)")
    if CASE != "caida" and main.poll() is not None: print(f"  AVISO: el emisor main terminó solo con código {main.returncode}: la prueba no es válida")
finally:
    cleanup()

"""Reparto de CPU y memoria por componente, para saber qué parte del servidor consume cada cosa.

La CPU se expresa como % de la máquina entera (la misma escala que la CPU total del sistema), así que los trozos suman la CPU usada.
Fuentes: /proc de los procesos hijos (ffmpeg de vúmetros, salidas, grabación y conversión), contadores de CPU por hilo del propio
conmutador (entradas y programa) y, si el contenedor comparte el espacio de procesos con MediaMTX, su proceso (ver docker-compose).
"""
import os, shutil, subprocess, time

TICK = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
NCPU = os.cpu_count() or 1
CATS = [("inputs", "Entradas (lectura, análisis y vúmetros)", "#60a5fa"),
        ("program", "Programa (conmutador)", "#2dd4bf"),
        ("outputs", "Salidas", "#fb923c"),
        ("record", "Grabación", "#f87171"),
        ("convert", "Conversión y exportaciones", "#c084fc"),
        ("mediamtx", "MediaMTX (recepción y WebRTC)", "#94a3b8"),
        ("api", "Panel y API", "#facc15"),
        ("other", "Resto del sistema", "#475569")]
_prev, _mtx, _gpu = {}, {"t": 0, "pids": []}, {"t": 0, "v": None}


def _ticks(pid):
    try:
        f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
        return (int(f[11]) + int(f[12])) / TICK          # segundos de CPU
    except (OSError, IndexError, ValueError):
        return None


def _rss(pid):
    try:
        return int(open(f"/proc/{pid}/statm").read().split()[1]) * PAGE
    except (OSError, IndexError, ValueError):
        return 0


def _pct(key, secs, now):
    """% de la máquina consumido desde la muestra anterior (0 en la primera)."""
    p = _prev.get(key)
    _prev[key] = (secs, now)
    if not p or now <= p[1] or secs < p[0]:
        return 0.0
    return (secs - p[0]) / (now - p[1]) / NCPU * 100


def mediamtx_pids():
    """Procesos de MediaMTX visibles desde aquí (solo si el contenedor comparte el espacio de procesos con él)."""
    if time.time() - _mtx["t"] > 10:
        _mtx["t"], _mtx["pids"] = time.time(), []
        try:
            for d in os.listdir("/proc"):
                if d.isdigit() and open(f"/proc/{d}/comm").read().strip() == "mediamtx":
                    _mtx["pids"].append(int(d))
        except OSError:
            pass
    return _mtx["pids"]


def gpu():
    """Uso de la GPU NVIDIA si hay nvidia-smi dentro del contenedor (por defecto no la hay, y este servidor no usa la GPU)."""
    if time.time() - _gpu["t"] < 5:
        return _gpu["v"]
    _gpu["t"], _gpu["v"] = time.time(), None
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=2).stdout.splitlines()[0].split(",")
            _gpu["v"] = {"util": float(out[0]), "mem_used": float(out[1]) * 2**20, "mem_total": float(out[2]) * 2**20}
        except Exception:
            pass
    return _gpu["v"]


def sample(now, groups, threads, system):
    """groups: {categoría: {canal: [pids]}}; threads: {canal: (segundos_cpu_entradas, segundos_cpu_programa)}; system: CPU y RAM del equipo."""
    cats = {k: {} for k, _, _ in CATS}                       # categoría -> {canal: %}

    def add(cat, ch, v):
        if v:
            cats[cat][ch] = cats[cat].get(ch, 0.0) + v

    ffmpeg_rss = 0
    for cat in ("inputs", "outputs", "record", "convert"):
        for ch, pids in groups.get(cat, {}).items():
            for pid in pids:
                s = _ticks(pid)
                if s is not None:
                    add(cat, ch, _pct(("pid", pid), s, now)); ffmpeg_rss += _rss(pid)
    th = 0.0
    for ch, (s_in, s_prog) in threads.items():
        a, b = _pct(("in", ch), s_in, now), _pct(("prog", ch), s_prog, now)
        add("inputs", ch, a); add("program", ch, b); th += a + b
    me = _ticks(os.getpid())
    self_pct = _pct(("self",), me, now) if me is not None else 0.0
    add("api", "", max(0.0, self_pct - th))
    mtx_rss = 0
    for pid in mediamtx_pids():
        s = _ticks(pid)
        if s is not None:
            add("mediamtx", "", _pct(("pid", pid), s, now)); mtx_rss += _rss(pid)
    total = float(system.get("cpu") or 0.0)
    known = sum(sum(v.values()) for k, v in cats.items() if k != "other")
    cats["other"][""] = max(0.0, total - known)
    out = {"ncpu": NCPU, "mediamtx_visible": bool(mediamtx_pids()),
           "cpu": {"total": round(max(total, known), 1),
                   "cats": [{"key": k, "label": lbl, "color": col, "pct": round(sum(cats[k].values()), 2),
                             "by_channel": {c: round(v, 2) for c, v in cats[k].items() if c}} for k, lbl, col in CATS]}}
    mt, mu = system.get("mem_total"), system.get("mem_used")
    if mt:
        be = _rss(os.getpid())
        out["ram"] = {"total": mt, "used": mu, "parts": [("Servidor (backend)", be), ("ffmpeg (salidas, grabación, vúmetros)", ffmpeg_rss),
                                                          ("MediaMTX", mtx_rss), ("Resto del sistema", max(0, mu - be - ffmpeg_rss - mtx_rss))]}
        out["ram"]["parts"] = [{"label": a, "bytes": b} for a, b in out["ram"]["parts"]]
    out["gpu"] = gpu()
    return out

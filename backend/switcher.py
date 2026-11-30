"""Conmutador main/backup -> program (modo copy, sin reencodar).

Cada canal tiene dos lectores (main y backup, siempre activos: hot standby) y un único publicador `canal/program`.
El cambio de fuente reescribe los timestamps para que la línea de tiempo de `program` sea continua: `program` nunca se
desconecta, así que salidas, preview y grabación no ven cortes de conexión.

Salud: cada fuente se analiza en tiempo real (ver health.py). Una fuente «fallida» es la que no envía paquetes o tiene la
imagen congelada; se cambia a la otra solo si esta no está fallida. Imagen negra, fps bajos, GOP irregular, bitrate bajo o
falta de audio dejan la fuente «degradada»: solo avisan.

Cambio rápido: de cada fuente se guarda una copia del GOP en curso (desde el último keyframe). Al cambiar se reproduce
ese GOP de inmediato, sin esperar al siguiente keyframe, de modo que el congelado visible queda limitado al tiempo que
se tarda en detectar el fallo. Limitaciones: main y backup deben tener los mismos parámetros de codec y resolución.
"""
import logging, os, threading, time
from collections import deque
from fractions import Fraction

import av

from health import Health

log = logging.getLogger("switcher")
logging.basicConfig(level=logging.INFO)
US = Fraction(1, 1_000_000)


def _env(name, default):
    return float(os.getenv(name, default))


DEFAULTS = {"dead_after": _env("DEAD_AFTER", 2.0),        # s sin paquetes -> fuente caída
            "freeze_after": _env("FREEZE_AFTER", 3.0),    # s con la imagen congelada -> fuente fallida
            "black_after": _env("BLACK_AFTER", 2.0),      # s en negro -> aviso
            "return_stable": _env("RETURN_STABLE", 10.0), # s de main sana antes de volver a ella
            "min_gap": _env("MIN_GAP", 10.0),             # s mínimos entre cambios voluntarios
            "max_per_min": int(_env("MAX_PER_MIN", 3))}   # cambios voluntarios por minuto


class Source(threading.Thread):
    def __init__(self, prog, role):
        super().__init__(daemon=True, name=f"src-{prog.channel}-{role}")
        self.prog, self.role = prog, role
        self.url = f"{prog.rtmp}/{prog.channel}/{role}?user=verneta&pass={prog.key}"
        self.last_pkt = 0.0
        self.alive_since = 0.0
        self.streams = {}
        self.bl, self.buf = threading.Lock(), []       # GOP en curso: (tipo, bytes, pts, dts, time_base, es_keyframe)
        self.health = Health(prog.cfg)
        self.stop_ev = threading.Event()

    def alive(self, now=None):
        return ((now or time.time()) - self.last_pkt) < self.prog.cfg["dead_after"]

    def buffer(self, pkt, kind):
        key = kind == "video" and pkt.is_keyframe
        item = (kind, bytes(pkt), pkt.pts, pkt.dts, pkt.time_base, key)
        with self.bl:
            if key:
                self.buf = [item]
            elif self.buf and len(self.buf) < 3000:
                self.buf.append(item)

    def run(self):
        while not self.stop_ev.is_set():
            c = None
            try:
                c = av.open(self.url, timeout=(5.0, 5.0))
                self.streams = {s.type: s for s in c.streams if s.type in ("video", "audio")}
                with self.bl:
                    self.buf = []
                self.health = Health(self.prog.cfg)
                if "video" in self.streams:
                    self.streams["video"].codec_context.skip_frame = "NONKEY"
                for pkt in c.demux(*self.streams.values()):
                    if self.stop_ev.is_set():
                        break
                    if pkt.dts is None:
                        continue
                    self.prog.on_packet(self, pkt)
            except Exception as e:
                log.debug("%s: %s", self.url, e)
            finally:
                if c:
                    try: c.close()
                    except Exception: pass
            self.alive_since = 0.0
            self.stop_ev.wait(2.0)


class Program:
    def __init__(self, channel, rtmp, key, on_event=None):
        self.channel, self.rtmp, self.key = channel, rtmp, key
        self.pub_url = f"{rtmp}/{channel}/program?user=verneta&pass={key}"
        self.on_event = on_event or (lambda *a: None)
        self.cfg = dict(DEFAULTS)
        self.lock = threading.RLock()
        self.sources = {r: Source(self, r) for r in ("main", "backup")}
        self.mode, self.locked = "auto", False
        self.active = self.pending = None
        self.out = None
        self.out_streams = {}
        self.off, self.last_dts, self.dur, self.need_base, self.skip_until = {}, {}, {}, {}, {}
        self.switches = deque(maxlen=20)        # (t, voluntario)
        self.last_switch = 0.0
        self.out_ok = False
        self._hs_prev = {}
        self._snap = {"active": None, "pending": None, "mode": "auto", "locked": False, "alive": {}, "publishing": False, "health": {}, "cfg": dict(self.cfg)}
        self.ok_since = {"main": None, "backup": None}
        self.stop_ev = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True, name=f"prog-{channel}")

    def start(self):
        for s in self.sources.values(): s.start()
        self.thread.start()

    def stop(self):
        # No bloquea: el hilo del conmutador cierra la salida al terminar (ver _loop).
        self.stop_ev.set()
        for s in self.sources.values(): s.stop_ev.set()

    def set_mode(self, mode, locked):
        # Sin cerrojo: lo llama el hilo principal de la API, que nunca debe esperar al motor (ver nota en status()).
        self.mode, self.locked = mode, bool(locked)

    # ---------- salida ----------
    def _close_out(self):
        if self.out:
            try: self.out.close()
            except Exception: pass
        self.out, self.out_streams, self.out_ok = None, {}, False
        self.last_dts, self.dur = {}, {}

    def _open_out(self, src):
        if not src.streams.get("video"):
            return
        out = av.open(self.pub_url, "w", format="flv")
        self.out_streams = {k: out.add_stream_from_template(s) for k, s in src.streams.items()}
        self.out, self.out_ok = out, True

    # ---------- paquetes ----------
    def on_packet(self, src, pkt):
        now = time.time()
        kind = pkt.stream.type
        if not src.alive(now) or src.alive_since == 0.0:
            src.alive_since = now
        src.last_pkt = now
        src.buffer(pkt, kind)                              # copia del GOP (antes de que el reenvío consuma el paquete)
        try:
            src.health.feed(pkt, kind, src, now)           # análisis de salud, fuera del bloqueo del motor
        except Exception as e:
            log.debug("salud %s: %s", src.role, e)
        with self.lock:
            if self.pending == src.role and kind == "video" and pkt.is_keyframe:
                if self.out is None:
                    try: self._open_out(src)
                    except Exception as e:
                        log.warning("%s: no puedo publicar program: %s", self.channel, e); return
                if self.out is not None:
                    self._commit(src.role)
            if self.active == src.role and self.out is not None and kind in self.out_streams:
                lim = self.skip_until.get(kind)
                if lim is not None:
                    if pkt.dts <= lim:
                        return                             # ya reproducido con el GOP guardado
                    self.skip_until[kind] = None
                self._forward(pkt, kind)

    def _commit(self, role):
        prev = self.active
        self.active, self.pending = role, None
        self.need_base, self.skip_until = {"video": True, "audio": True}, {}
        self.on_event(self.channel, "switch" if prev else "program_up",
                      f"Programa: {role}" if not prev else f"Programa: cambio de {prev} a {role}")

    def _replay(self, src, snap):
        """Reenvía el GOP guardado de la fuente de destino para cambiar sin esperar al siguiente keyframe."""
        for kind, data, pts, dts, tb, _k in snap:
            if kind not in self.out_streams or self.out is None:
                continue
            p = av.Packet(data); p.pts, p.dts, p.time_base = pts, dts, tb
            self._forward(p, kind)
            self.skip_until[kind] = dts

    def _forward(self, pkt, kind):
        tb = pkt.time_base
        dts = int(pkt.dts * tb / US)
        pts = int(pkt.pts * tb / US) if pkt.pts is not None else dts
        if self.need_base.get(kind):
            self.off[kind] = (self.last_dts[kind] + self.dur.get(kind, 20_000) - dts) if kind in self.last_dts else -dts
            self.need_base[kind] = False
        o_dts, o_pts = dts + self.off[kind], pts + self.off[kind]
        last = self.last_dts.get(kind)
        if last is not None:
            if o_dts <= last:
                o_pts += last + 1 - o_dts; o_dts = last + 1
            self.dur[kind] = min(max(o_dts - last, 5_000), 200_000) if o_dts - last < 500_000 else self.dur.get(kind, 20_000)
        self.last_dts[kind] = o_dts
        pkt.stream = self.out_streams[kind]
        pkt.time_base = US
        pkt.dts, pkt.pts = o_dts, max(o_pts, o_dts)
        try:
            self.out.mux(pkt)
        except Exception as e:
            log.warning("%s: fallo escribiendo program: %s", self.channel, e)
            self._close_out(); self.active = None; self.need_base = {}

    # ---------- decisión ----------
    def _loop(self):
        while not self.stop_ev.is_set():
            time.sleep(0.1)
            try:
                with self.lock: self._decide(time.time())
            except Exception as e:
                log.exception("decisión: %s", e)
        with self.lock:
            self._close_out()

    def _health(self, role, now):
        s = self.sources[role]
        h = s.health.status(now)
        if not s.alive(now):
            return {**h, "sev": 2, "reasons": ["sin paquetes"]}
        return h

    def _decide(self, now):
        cfg, s = self.cfg, self.sources
        hs = {r: self._health(r, now) for r in s}
        alive = {r: s[r].alive(now) for r in s}
        for r, h in hs.items():                                    # eventos al cambiar el estado de salud (la caída ya la registra el backend)
            if not alive[r]:
                self._hs_prev[r] = None
                continue
            key = (h["sev"], tuple(x.split(" (")[0] for x in h["reasons"]))
            if key != self._hs_prev.get(r) and (self._hs_prev.get(r) is not None or h["sev"] > 0):
                self.on_event(self.channel, "health", f"Entrada {r}: " + (", ".join(h["reasons"]) if h["reasons"] else "recuperada"))
            self._hs_prev[r] = key
        for r in s:                                                # desde cuándo lleva cada fuente sin ningún problema
            self.ok_since[r] = (self.ok_since[r] or now) if (alive[r] and hs[r]["sev"] == 0) else None
        sev = {r: hs[r]["sev"] for r in s}
        cur = self.active
        if self.mode in ("main", "backup"):
            want = self.mode
        elif self.locked and cur:
            want = cur
        elif cur is None:
            want = next((r for r in ("main", "backup") if alive[r] and sev[r] < 2), None) or next((r for r in ("main", "backup") if alive[r]), None)
        else:
            other = "backup" if cur == "main" else "main"
            want = cur
            recent = [t for t, vol in self.switches if vol and now - t < 60]
            if sev[cur] == 2 and alive[other] and sev[other] < 2:
                want = other                                       # fallo (sin señal o congelada) y la otra no está fallida
            elif (cur == "backup" and self.ok_since["main"] is not None and now - self.ok_since["main"] >= cfg["return_stable"]
                  and now - self.last_switch >= cfg["min_gap"] and len(recent) < cfg["max_per_min"]):
                want = "main"                                      # retorno automático
        if want and want != cur and want != self.pending and alive.get(want):
            vol = cur is not None and alive.get(cur, False)
            self.switches.append((now, vol)); self.last_switch = now
            self._start_switch(want)
        if self.pending and not alive.get(self.pending):
            self.pending = None
        self._snap = {"active": self.active, "pending": self.pending, "mode": self.mode, "locked": self.locked, "alive": alive,
                      "publishing": self.out_ok, "health": hs, "cfg": dict(cfg)}

    def _start_switch(self, want):
        src = self.sources[want]
        with src.bl:
            snap = list(src.buf)
        if snap and snap[0][0] == "video" and snap[0][5]:          # hay un GOP completo guardado: cambio inmediato
            if self.out is None:
                try: self._open_out(src)
                except Exception as e:
                    log.warning("%s: no puedo publicar program: %s", self.channel, e); self.pending = want; return
            if self.out is not None:
                self._commit(want)
                self._replay(src, snap)
                return
        self.pending = want                                        # si no, se espera al siguiente keyframe

    def status(self):
        """Última instantánea del motor (se renueva cada 0,1 s). Es deliberadamente SIN cerrojo: el motor mantiene su
        cerrojo mientras abre o escribe la conexión de `program`, y MediaMTX necesita que el hilo principal le conteste
        la autenticación durante ese tiempo; si el hilo principal esperase al cerrojo, ambos quedarían bloqueados."""
        return dict(self._snap)

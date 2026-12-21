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
import logging, os, queue, threading, time
from collections import deque
from fractions import Fraction

import av

from health import Health

log = logging.getLogger("switcher")
logging.basicConfig(level=logging.INFO)
if os.getenv("AV_LOG"):                       # AV_LOG=info|verbose|debug: registro interno de la librería de vídeo (diagnóstico)
    av.logging.set_level(getattr(av.logging, os.environ["AV_LOG"].upper(), av.logging.INFO))
US = Fraction(1, 1_000_000)


def _env(name, default):
    return float(os.getenv(name, default))


DEFAULTS = {"dead_after": _env("DEAD_AFTER", 2.0),        # techo (s) del hueco sin paquetes mientras no se conoce la cadencia
            "freeze_mode": os.getenv("FREEZE_MODE", "always"),   # always: decodifica todo el vídeo (fiable con cualquier encoder) | smart: solo si hay indicios | off
            "gap_floor": _env("GAP_FLOOR", 0.5),          # hueco mínimo (s) para dar el flujo por interrumpido una vez conocida la cadencia
            "audio_lost_after": _env("AUDIO_LOST_AFTER", 1.5),   # s sin paquetes de audio (con el vídeo llegando) -> audio interrumpido
            "audio_lost_action": os.getenv("AUDIO_LOST_ACTION", "switch"),   # switch | alert
            "freeze_after": _env("FREEZE_AFTER", 2.0),    # s con la imagen congelada -> fuente fallida
            "black_after": _env("BLACK_AFTER", 2.0),      # s en negro -> aviso
            "return_stable": _env("RETURN_STABLE", 10.0), # s de main sana antes de volver a ella
            "min_gap": _env("MIN_GAP", 10.0),             # s mínimos entre cambios voluntarios
            "max_per_min": int(_env("MAX_PER_MIN", 3))}   # cambios voluntarios por minuto


def _missing_params(streams):
    """Texto con lo que falta si las pistas aún no tienen los parámetros necesarios para publicarlas; vacío si están completas."""
    v, a = streams.get("video"), streams.get("audio")
    if v is not None and not (v.codec_context.width and v.codec_context.height):
        return "vídeo (resolución)"
    if a is not None and not a.codec_context.sample_rate:
        return "audio (frecuencia)"
    return ""


class Source(threading.Thread):
    """Lector de una entrada. Un hilo lee y anota la hora de llegada de cada paquete sin esperar a nadie; otro hilo los
    procesa (copia del GOP, análisis, reenvío). Así un bloqueo al escribir `program` no se confunde con una entrada caída."""

    def __init__(self, prog, role):
        super().__init__(daemon=True, name=f"src-{prog.channel}-{role}")
        self.prog, self.role = prog, role
        self.url = f"{prog.rtmp}/{prog.channel}/{role}?user=verneta&pass={prog.key}"
        self.streams = {}
        self.bl, self.buf = threading.Lock(), []       # GOP en curso: (tipo, bytes, pts, dts, time_base, es_keyframe)
        self.health = Health(prog.cfg)
        self.q = queue.SimpleQueue()
        self.cpu_rd = self.cpu_an = 0.0        # CPU (s): hilo lector y análisis de salud, para el reparto de recursos
        self._c_after = 0.0
        self.stop_ev = threading.Event()
        self.worker = threading.Thread(target=self._work, daemon=True, name=f"srcw-{prog.channel}-{role}")
        self.reset_flow()

    def reset_flow(self):
        self.closed = True                             # hasta que llegue el primer paquete (o si el emisor cierra)
        self.last_pkt = self.last_v = self.last_a = self.first_pkt = 0.0
        self.iv_any, self.iv_v, self.iv_a = deque(maxlen=200), deque(maxlen=200), deque(maxlen=200)
        self.has_v = self.has_a = False

    def _stamp(self, pkt, now):
        if not self.first_pkt:
            self.first_pkt = now
        if self.last_pkt:
            self.iv_any.append(now - self.last_pkt)
        self.last_pkt = now
        if pkt.stream.type == "video":
            if self.last_v:
                self.iv_v.append(now - self.last_v)
            self.last_v = now
        else:
            if self.last_a:
                self.iv_a.append(now - self.last_a)
            self.last_a = now
        self.closed = False

    def _thr(self, iv, floor, k=4.0):
        """Hueco máximo tolerado: k veces el jitter habitual (p99) o 10 veces la cadencia, nunca menos de `floor`."""
        ceil = self.prog.cfg["dead_after"]
        if len(iv) < 30:
            return ceil                                # aún no se conoce la cadencia: se usa el techo
        v = sorted(iv)
        return min(ceil, max(floor, k * v[max(0, int(len(v) * 0.99) - 1)], 10 * v[len(v) // 2]))

    def alive(self, now=None):
        now = now or time.time()
        return (not self.closed) and (now - self.last_pkt) < self._thr(self.iv_any, self.prog.cfg["gap_floor"])

    def flow(self, now):
        """(viva, motivos, gravedad): interrupciones de vídeo o de audio por separado, mirando su propia cadencia."""
        if not self.alive(now):
            return False, ["sin paquetes"], 2
        cfg, reasons, sev = self.prog.cfg, [], 0
        a_fresh = self.has_a and self.last_a and now - self.last_a < 0.3       # el audio sigue llegando: la red está bien
        if self.has_v and now - (self.last_v or self.first_pkt) > self._thr(self.iv_v, cfg["gap_floor"], 2.5 if a_fresh else 4.0):
            reasons.append("vídeo interrumpido"); sev = 2                       # llega el audio pero no el vídeo
        if self.has_a and now - (self.last_a or self.first_pkt) > max(self._thr(self.iv_a, cfg["gap_floor"]), cfg["audio_lost_after"]):
            reasons.append("audio interrumpido"); sev = max(sev, 2 if cfg["audio_lost_action"] == "switch" else 1)
        return True, reasons, sev

    def buffer(self, pkt, kind):
        key = kind == "video" and pkt.is_keyframe
        item = (kind, bytes(pkt), pkt.pts, pkt.dts, pkt.time_base, key)
        with self.bl:
            if key:
                self.buf = [item]
            elif self.buf and len(self.buf) < 3000:
                self.buf.append(item)

    def _work(self):
        while not self.stop_ev.is_set():
            try:
                pkt = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            self.prog.on_packet(self, pkt)

    def run(self):
        self.worker.start()
        self._tc = time.thread_time()
        while not self.stop_ev.is_set():
            c = None
            try:
                # Sondeo largo: con keyframes espaciados (OBS manda uno cada ~8 s) la resolución del vídeo no se conoce hasta que llega
                # el siguiente; así la conexión espera a ese keyframe en lugar de rendirse antes.
                c = av.open(self.url, options={"probesize": "32000000", "analyzeduration": "20000000"}, timeout=(25.0, 8.0))
                self.streams = {s.type: s for s in c.streams if s.type in ("video", "audio")}
                missing = _missing_params(self.streams)
                if missing:     # p. ej. OBS con keyframes cada 8 s: hasta el siguiente keyframe no se conoce la resolución del vídeo
                    raise RuntimeError("aún sin parámetros de " + missing)
                with self.bl:
                    self.buf = []
                self.health = Health(self.prog.cfg)
                self.reset_flow()
                self.has_v, self.has_a = "video" in self.streams, "audio" in self.streams
                if self.has_v:
                    self.streams["video"].codec_context.skip_frame = "NONKEY"
                for pkt in c.demux(*self.streams.values()):
                    if self.stop_ev.is_set():
                        break
                    if pkt.dts is None:
                        continue
                    self._stamp(pkt, time.time())
                    self.q.put(pkt)
                    c = time.thread_time(); self.cpu_rd += c - self._tc; self._tc = c
            except Exception as e:
                log.debug("%s: %s", self.url, e)
            finally:
                if c:
                    try: c.close()
                    except Exception: pass
            self.closed = True                         # el emisor cerró o la ruta desapareció: caída al instante
            self.stop_ev.wait(1.0)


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
        self.cpu_prog = 0.0                    # CPU (s) del conmutador: reenvío a program y decisiones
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

    def cpu_seconds(self):
        """(CPU de entradas, CPU del programa) acumulada en segundos."""
        return sum(s.cpu_rd + s.cpu_an for s in self.sources.values()), self.cpu_prog

    def wait_stopped(self, timeout=2.0):
        """Espera (con tope) a que terminen los hilos tras stop(): evita cerrar el proceso con la librería de vídeo en uso."""
        end = time.time() + timeout
        for t in [self.thread] + [x for s in self.sources.values() for x in (s, s.worker)]:
            t.join(max(0.0, end - time.time()))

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
        missing = _missing_params(src.streams)
        if missing:
            raise RuntimeError("la entrada aún no tiene parámetros de " + missing)
        # max_interleave_delta acotado: si una fuente deja de enviar audio (o vídeo), el multiplexor no retiene la otra pista esperándola
        out = av.open(self.pub_url, "w", format="flv", container_options={"max_interleave_delta": "200000"})
        self.out_streams = {k: out.add_stream_from_template(s) for k, s in src.streams.items()}
        self.out, self.out_ok = out, True

    # ---------- paquetes ----------
    def on_packet(self, src, pkt):
        c0 = time.thread_time(); src._c_after = c0
        try:
            self._on_packet(src, pkt)
        finally:
            end = time.thread_time()
            src.cpu_an += src._c_after - c0
            self.cpu_prog += end - src._c_after

    def _on_packet(self, src, pkt):
        now = time.time()
        kind = pkt.stream.type
        src.buffer(pkt, kind)                              # copia del GOP (antes de que el reenvío consuma el paquete)
        try:
            src.health.feed(pkt, kind, src, now)           # análisis de salud, fuera del bloqueo del motor
        except Exception as e:
            log.debug("salud %s: %s", src.role, e)
        src._c_after = time.thread_time()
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
            log.warning("%s: fallo escribiendo program (%s dts=%s pts=%s antes=%s key=%s): %s", self.channel, kind, o_dts, max(o_pts, o_dts), last,
                        getattr(pkt, "is_keyframe", None), e)
            self._close_out(); self.active = None; self.need_base = {}

    # ---------- decisión ----------
    def _loop(self):
        while not self.stop_ev.is_set():
            time.sleep(0.05)
            try:
                c = time.thread_time()
                with self.lock: self._decide(time.time())
                self.cpu_prog += time.thread_time() - c
            except Exception as e:
                log.exception("decisión: %s", e)
        with self.lock:
            self._close_out()

    def _health(self, role, now):
        s = self.sources[role]
        h = s.health.status(now)
        alive, reasons, sev = s.flow(now)
        if not alive:
            return {**h, "sev": 2, "reasons": ["sin paquetes"]}
        if reasons:
            return {**h, "sev": max(h["sev"], sev), "reasons": reasons + h["reasons"]}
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

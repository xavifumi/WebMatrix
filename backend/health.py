"""Salud de una fuente de vídeo en tiempo real y sin referencia: bitrate, fps, GOP, imagen congelada y negra.

Detección de congelación en dos etapas, para costar casi nada en funcionamiento normal:
  1. Vigilancia barata: se decodifican solo los keyframes (~0,5 % de un núcleo). Dos keyframes consecutivos iguales,
     o fotogramas P diminutos durante 1 s, activan la etapa 2.
  2. Modo «observación»: se vuelve a decodificar desde el último keyframe (hay una copia del GOP) y se comparan todos
     los fotogramas, para medir cuánto lleva realmente la imagen sin cambiar. Se sale al volver el movimiento.
"""
import statistics, threading
from collections import deque

import av

W, H = 64, 36
SAME_DIFF = 0.6       # diferencia media (escala 0-255) bajo la cual dos imágenes se consideran la misma
BLACK_LUMA = 16       # luma media por debajo de la cual la imagen se considera negra
BUCKET = 0.5          # s por cubo de estadísticas


def thumb(frame):
    f = frame.reformat(width=W, height=H, format="gray")
    pl = f.planes[0]; ls = pl.line_size; mv = memoryview(pl)
    return b"".join(mv[r * ls: r * ls + W] for r in range(H))


def diff(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


class Health:
    def __init__(self, cfg):
        self.cfg, self.l = cfg, threading.Lock()
        self.b_start = None; self.b_bytes = self.b_frames = self.b_psum = self.b_pn = 0
        self.br, self.fp, self.ps = deque(maxlen=60), deque(maxlen=60), deque(maxlen=60)    # 30 s de historia
        self.gops = deque(maxlen=8); self.last_key_t = None
        self.reorder = deque(maxlen=90)      # ¿el pts va por delante del dts? (síntoma de fotogramas B)
        self.last_audio = None; self.had_audio = False
        self.watching = False; self.prev_th = None; self.calm_since_t = None
        self.permanent = False; self.nframe = 0     # permanent: modo «observación» continuo (freeze_mode=always)
        self.kf_prev = None; self.kf_prev_t = None; self.tiny_since_t = None; self.tiny_n = 0
        self.last_change_t = None; self.latest_t = None; self.black_t = None
        self.freeze_s = self.black_s = 0.0

    # ---------- entrada de paquetes ----------
    def feed(self, pkt, kind, src, now):
        if self.b_start is None:
            self.b_start = now
        self.b_bytes += pkt.size
        if kind == "video":
            self.b_frames += 1
            t = float(pkt.dts * pkt.time_base)
            if pkt.pts is not None:
                self.reorder.append(float((pkt.pts - pkt.dts) * pkt.time_base) > 0.02)
            if pkt.is_keyframe:
                if self.last_key_t is not None and 0.1 < t - self.last_key_t < 30:
                    self.gops.append(t - self.last_key_t)
                self.last_key_t = t
            else:
                self.b_psum += pkt.size; self.b_pn += 1
            self._video(pkt, t, src)
        else:
            self.last_audio, self.had_audio = now, True
        if now - self.b_start >= BUCKET:
            self._bucket(now, src, float(pkt.dts * pkt.time_base) if kind == "video" else self.latest_t)

    # ---------- vídeo ----------
    def _video(self, pkt, t, src):
        mode = self.cfg.get("freeze_mode", "always")
        if mode == "off":
            return
        ctx = src.streams["video"].codec_context
        if mode == "always" and not self.watching and pkt.is_keyframe:
            try: ctx.skip_loop_filter = "ALL"          # decodificación más barata: para comparar miniaturas no hace falta el filtro de bloques
            except Exception: pass
            self.permanent = True
            self._enter_watch(src, None)               # a partir del primer keyframe se decodifican todos los fotogramas
            return                                     # el keyframe actual ya se ha decodificado al reproducir el GOP guardado
        if self.watching:
            self._decode(ctx, pkt)
        elif pkt.is_keyframe:
            frames = self._decode(ctx, pkt, collect=True)
            if frames:
                th, ft = frames[-1]
                self.latest_t = ft
                if sum(th) / len(th) < BLACK_LUMA:
                    self.black_t = self.black_t if self.black_t is not None else ft
                else:
                    self.black_t = None
                same = self.kf_prev is not None and diff(self.kf_prev, th) <= SAME_DIFF
                if same:
                    self._enter_watch(src, self.kf_prev_t)
                self.kf_prev, self.kf_prev_t = th, ft

    def _decode(self, ctx, pkt, collect=False):
        out = []
        try:
            for fr in ctx.decode(pkt):
                self.nframe += 1
                if self.permanent and not collect and self.nframe % 2:     # se decodifican todos, pero se comparan solo la mitad (ahorra CPU)
                    continue
                th, ft = thumb(fr), fr.time if fr.time is not None else (self.latest_t or 0.0)
                if collect:
                    out.append((th, ft))
                else:
                    self._on_thumb(th, ft)
        except Exception:
            pass
        return out

    def _on_thumb(self, th, ft):
        self.latest_t = ft
        if self.prev_th is None or diff(self.prev_th, th) > SAME_DIFF:
            self.last_change_t = ft
        self.prev_th = th
        if sum(th) / len(th) < BLACK_LUMA:
            self.black_t = self.black_t if self.black_t is not None else ft
        else:
            self.black_t = None
        self.black_s = max(0.0, ft - self.black_t) if self.black_t is not None else 0.0
        # el negro es una imagen estática, pero se trata aparte (solo avisa): no cuenta como congelación
        self.freeze_s = 0.0 if self.black_t is not None else (max(0.0, ft - self.last_change_t) if self.last_change_t is not None else 0.0)
        if self.freeze_s < 0.5:                      # imagen en movimiento: ¿se sostiene 2 s? -> salir del modo observación
            self.calm_since_t = self.calm_since_t if self.calm_since_t is not None else ft
            if ft - self.calm_since_t >= 2.0 and not self.permanent:
                self.watching = False
        else:
            self.calm_since_t = None

    def _enter_watch(self, src, hint_t):
        ctx = src.streams["video"].codec_context
        try:
            ctx.flush_buffers(); ctx.skip_frame = "DEFAULT"
        except Exception:
            return
        self.watching, self.prev_th, self.calm_since_t = True, None, None
        self.last_change_t = hint_t                  # la imagen ya llevaba sin cambiar desde aquí
        with src.bl:
            snap = [x for x in src.buf if x[0] == "video"]
        for _, data, pts, dts, tb, _k in snap:
            p = av.Packet(data); p.pts, p.dts, p.time_base = pts, dts, tb
            self._decode(ctx, p)
        if not self.watching:                        # la reproducción vio movimiento: volver a la vigilancia barata
            self._leave_watch(ctx)

    def _leave_watch(self, ctx):
        try:
            ctx.flush_buffers(); ctx.skip_frame = "NONKEY"
        except Exception:
            pass
        self.kf_prev = None; self.freeze_s = 0.0

    # ---------- estadísticas por cubos ----------
    def _bucket(self, now, src, t):
        with self.l:
            span = max(now - self.b_start, 0.001)
            self.br.append(self.b_bytes / span); self.fp.append(self.b_frames / span)
            avg_p = self.b_psum / self.b_pn if self.b_pn else None
            self.ps.append(avg_p)
            self.b_start = now; self.b_bytes = self.b_frames = self.b_psum = self.b_pn = 0
            base = [x for x in list(self.ps)[:-3] if x]
            tiny = avg_p is not None and len(base) >= 10 and statistics.median(base) >= 300 and avg_p < 0.15 * statistics.median(base)
        if tiny:
            self.tiny_n += 1; self.tiny_since_t = self.tiny_since_t if self.tiny_since_t is not None else t
            if self.tiny_n >= 2 and not self.watching and t is not None:       # fotogramas P diminutos durante ~1 s
                self._enter_watch(src, self.tiny_since_t)
        else:
            self.tiny_n, self.tiny_since_t = 0, None
        if not self.watching:
            self.freeze_s = 0.0

    # ---------- resumen ----------
    def status(self, now):
        with self.l:
            br, fp = list(self.br), list(self.fp)
            gops = list(self.gops)
        cfg, reasons, sev = self.cfg, [], 0
        mbps = (sum(br[-4:]) / max(1, len(br[-4:]))) * 8 / 1e6 if br else 0.0
        fps = sum(fp[-4:]) / max(1, len(fp[-4:])) if fp else 0.0
        gop = round(statistics.median(gops), 2) if gops else None
        if self.freeze_s >= cfg["freeze_after"]:
            reasons.append(f"imagen congelada ({self.freeze_s:.0f} s)"); sev = 2
        if self.black_s >= cfg["black_after"]:
            reasons.append(f"imagen negra ({self.black_s:.0f} s)"); sev = max(sev, 1)
        if len(br) >= 20:
            base = statistics.median(br[:-6])
            if base > 0 and sum(br[-6:]) / 6 < 0.15 * base and self.freeze_s < cfg["freeze_after"] and self.black_s == 0:
                reasons.append("bitrate bajo"); sev = max(sev, 1)
        if len(fp) >= 20:
            base = statistics.median(fp[:-6])
            if base >= 5 and sum(fp[-6:]) / 6 < 0.7 * base:
                reasons.append(f"fps bajos ({sum(fp[-6:]) / 6:.0f})"); sev = max(sev, 1)
        if len(gops) >= 5 and statistics.median(gops[:-1]) > 0 and abs(gops[-1] - statistics.median(gops[:-1])) / statistics.median(gops[:-1]) > 0.5:
            reasons.append("GOP irregular"); sev = max(sev, 1)
        return {"sev": sev, "reasons": reasons, "fps": round(fps, 1), "gop": gop, "mbps": round(mbps, 2),
                "freeze_s": round(self.freeze_s, 1), "black_s": round(self.black_s, 1), "watching": self.watching,
                "bframes": sum(self.reorder) >= 3}

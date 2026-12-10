#!/usr/bin/env python3
"""Relé de pruebas: lee MPEG-TS por la entrada estándar y lo publica por RTMP, descartando los paquetes de un tipo
(audio o vídeo) a partir de cierto instante, para simular una interrupción de solo audio o de solo vídeo.
Uso: ffmpeg ... -f mpegts pipe:1 | python3 relay.py URL_RTMP audio|video SEGUNDOS"""
import sys, time
import av

url, drop, after = sys.argv[1], sys.argv[2], float(sys.argv[3])
inp = av.open(sys.stdin.buffer, format="mpegts")
out = av.open(url, "w", format="flv", container_options={"max_interleave_delta": "200000"})   # no retener el vídeo si el audio se para
smap = {s.index: out.add_stream_from_template(s) for s in inp.streams if s.type in ("video", "audio")}
t0 = None
for pkt in inp.demux():
    if pkt.dts is None or pkt.stream.index not in smap:
        continue
    t0 = t0 or time.time()
    if pkt.stream.type == drop and time.time() - t0 >= after:
        continue                                         # este tipo de paquetes deja de llegar
    pkt.stream = smap[pkt.stream.index]
    out.mux(pkt)

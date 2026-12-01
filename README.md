# WebMatrix (VerNetA)

Panel web de control para MediaMTX: recibe señales por SRT y RTMP, muestra preview, códec, calidad y audio,
conmuta entre una entrada **main** y una **backup** publicando un `program` estable, y reenvía ese `program` a CDNs
o a reproductores locales. La visión completa está en [`docs/Projecte_VerNetA_v0.2.md`](docs/Projecte_VerNetA_v0.2.md).

## Arranque

```bash
docker compose up -d --build
```

Panel: http://localhost:8080

## Uso rápido

0. En el primer acceso el panel pide **crear el administrador** (o define `ADMIN_USER` y `ADMIN_PASSWORD` en `.env`).
   La página **Resumen** muestra todos los canales, el estado del sistema y las alertas.
1. **Nuevo canal**: se crea con una clave para main y otra para backup.
2. **Datos de entrada**: copia servidor y clave (o la URL completa) en tu encoder. Pulsa un campo para copiarlo.
3. Cuando llega señal aparece el **preview del programa**, los datos de la señal y los **vúmetros** de cada entrada.
4. **Salidas**: añade un *push* (RTMP, RTMPS o SRT) a un CDN, o un *pull* (SRT, RTMP) para reproductores locales.
   Cada salida tiene interruptor de encendido y botón de edición.

Sin encoder real: `./scripts/test-sources.sh localhost NOMBRE_DEL_CANAL` simula main (SRT) y backup (RTMP); pide usuario y contraseña
(o usa `VN_USER` y `VN_PASS`).

Publicar en un canal: SRT `srt://IP:8890?streamid=publish:CANAL/main:verneta:CLAVE`, RTMP `rtmp://IP:1935/CANAL/main?user=verneta&pass=CLAVE`.

## Conmutación main/backup

Cada canal publica `canal/program`. El conmutador funciona **sin reencodar**: cambia de fuente reescribiendo los tiempos para que
`program` nunca se desconecte; así las salidas, el preview y las grabaciones no pierden la conexión.

- **Auto:** vigila las dos entradas todo el tiempo. Una entrada está **fallida** si su flujo se interrumpe (de las dos pistas, o solo
  del vídeo, o solo del audio) o si su imagen lleva congelada 2 s; en ese caso se cambia a la otra **solo si la otra no está fallida**.
  Si las dos fallan, no se cambia. Vuelve a main tras 10 s sin ningún problema, con un mínimo de 10 s entre cambios voluntarios y un
  máximo de 3 por minuto.
- **Forzar main / Forzar backup / Lock:** control manual desde la cabecera del canal.
- **Cambio inmediato:** de cada entrada se guarda el último GOP; al cambiar se reproduce al instante, sin esperar al siguiente keyframe.

### Detección de problemas y tiempo de reacción

El análisis es en tiempo real y sin referencia, dentro del propio conmutador (sin procesos extra). Los huecos del flujo no se miden con un
temporizador fijo: se aprende la cadencia y el jitter de cada pista (fotogramas de vídeo, paquetes de audio) y se da por interrumpida
cuando el hueco supera varias veces ese jitter, con un mínimo de 0,5 s (`GAP_FLOOR`). Un cierre limpio de la conexión es una caída inmediata.

| Problema | Qué hace | Tiempo medido que ve un espectador de `program` |
|---|---|---|
| Entrada sin paquetes (caída, red atascada) | Fallida: cambia | ~0,6 s (antes 2,1 s) |
| Solo vídeo interrumpido (el audio sigue) | Fallida: cambia | ~1,0 s |
| Solo audio interrumpido (el vídeo sigue) | Fallida: cambia a los 1,5 s (`AUDIO_LOST_AFTER`; `AUDIO_LOST_ACTION=alert` para que solo avise) | sin parón de imagen |
| Imagen congelada (`FREEZE_AFTER`, 2 s) | Fallida: cambia | ~2,1 s (antes 3,1 s; con 1,5 s: 1,6 s) |
| Imagen negra (2 s) | Degradada: solo avisa | — |
| Bitrate bajo, fps bajos, GOP irregular, silencio | Degradada: solo avisa | — |
| Microcortes de 0,3 s repetidos | No cambia | — |

La imagen congelada se detecta en dos etapas para no gastar CPU: en funcionamiento normal solo se miran los keyframes (con dos iguales
seguidos, o fotogramas P diminutos durante 1 s, se pasa a mirar todos los fotogramas). Medido: un 5 % de un núcleo con dos fuentes de 720p
y un 9 % mientras hay una congelación. El panel muestra fps y GOP de la señal activa y el motivo de cada aviso.

Límites: una escena legítimamente estática (una diapositiva fija) se interpreta como congelación; por eso solo se cambia si la otra entrada
está sana. Bajar `GAP_FLOOR` o `FREEZE_AFTER` acelera la reacción a costa de más falsos cambios con redes con jitter. Probado con señales
sintéticas de ffmpeg, no con encoders reales. Main y backup deben tener los mismos parámetros de codec y resolución.

### Pruebas de fallos

`tests/faults.py` arranca MediaMTX, el backend y emisores de ffmpeg, inyecta un fallo en main y mide cuándo cambia el programa y cuánto
tiempo ve la imagen congelada un espectador: `python3 tests/faults.py sano|congelar|negro|caida|ambas_congeladas|sinvideo|sinaudio|cortes|pausa [segundos]`
(requiere `mediamtx`, `ffmpeg` y `pip install av fastapi uvicorn httpx`; ver variables al inicio del archivo).

## Grabación

En cada canal, la franja bajo el preview graba `program`: botón **Grabar / Detener** y un interruptor **Automática** que graba
siempre que haya programa. Se guarda sin reencodar en archivos fMP4 (de 30 min por defecto) dentro de `./recordings`.
Como `program` no se corta al conmutar, una grabación continúa aunque falle main.

La página **Grabaciones** (menú lateral) permite filtrar por canal y fecha, reproducir en el navegador antes de descargar,
ver la línea de tiempo del día (pulsa para saltar, arrastra para elegir un fragmento), descargar la grabación completa y
**recortar**: modo *Rápido* (sin reencodar; el corte se ajusta al keyframe, hasta 2 s) o *Preciso* (reencoda, al fotograma).
Los fragmentos aparecen en «Exportaciones». Las grabaciones se borran a los 14 días (`RETENTION_DAYS`, 0 = nunca).
La reproducción de una grabación en curso solo incluye lo ya guardado.

## Audio

Un vúmetro por entrada, medido en el servidor con ffmpeg (funciona con AAC). El estado «Correcto», «Muy bajo» o
«Saturando» solo aparece si el problema se mantiene unos segundos; un pico puntual no avisa. Tras 5 s de silencio la
entrada pasa a «degradada» y se registra un evento.

## Qué falta

pantalla de reserva (slate) cuando fallan las dos entradas, aviso de parámetros incompatibles entre main y backup, reglas de conmutación editables por canal, HTTPS integrado, avisos externos (Telegram, correo, webhooks), conmutación con reencode (sin ningún congelado),
consumo desglosado por salida y grabación de cada entrada por separado. Ver las fases del documento de visión.

## Usuarios y seguridad

Todo el panel exige inicio de sesión (sesión de 7 días en una cookie HttpOnly; contraseñas con scrypt; 5 intentos fallidos bloquean
ese usuario desde esa IP durante 5 min). Hay tres roles:

| Rol | Puede |
|---|---|
| **Administrador** | Todo: canales, claves, salidas, grabaciones, usuarios |
| **Operador** | Conmutar, grabar, encender/apagar salidas, recortar. Ve las claves de entrada, no las de salida |
| **Solo lectura** | Ver el panel, el preview y las grabaciones, sin claves |

El administrador gestiona las cuentas en **Usuarios** (siempre queda al menos un administrador activo) y ve el registro de actividad.
El preview WebRTC solo se abre con un token de 2 minutos que genera el panel; publicar exige la clave de la entrada, y leer `program`
por SRT/RTMP exige una salida pull activa (esas direcciones no llevan contraseña: úsalas solo en red de confianza).
Sirve el panel tras HTTPS (proxy inverso) si sale de tu red local. No publiques los puertos 9997 ni 9998 de MediaMTX.

## Emitir desde otro ordenador

1. Crea un archivo `.env` junto al `docker-compose.yml` (hay un ejemplo en `.env.example`) con `PUBLIC_HOST=` y la IP del servidor, y ejecuta `docker compose up -d`.
   Con eso las URLs del panel usan esa IP y el preview funciona desde otros equipos.
2. Sin `.env`, abre el panel con la IP (`http://IP:8080`) en vez de `localhost`, o escribe la IP en el campo «Dirección del servidor» de **Datos de entrada**.
3. Abre en el cortafuegos del servidor los puertos **1935/TCP** (RTMP), **8890/UDP** (SRT), **8889/TCP** y **8189/UDP** (preview).
4. Si no llega nada, mira `docker compose logs -f mediamtx app`: sin líneas de conexión es la red o el cortafuegos; con errores de
   autenticación es la clave.

## Problemas frecuentes

- **La interfaz no refleja los cambios tras actualizar:** reconstruye la imagen (`docker compose up -d --build`; el panel va
  dentro de la imagen) y recarga con Ctrl+F5. La versión del panel aparece en la barra superior; si no coincide con la del
  servidor, el navegador tiene una copia antigua y lo avisa.
- **`pip` no encuentra `av` al construir la imagen («from versions: none»):** suele ser un tiempo de espera de red. El
  `Dockerfile` ya lo amplía; si persiste, repite `docker compose build --no-cache app`. Comprueba tu plataforma con
  `docker run --rm python:3.12-slim uname -m` (hay paquetes precompilados para x86_64 y arm64).

## Flujo de trabajo

`main` siempre estable. Cada cambio va en una rama `feature/...` y se integra con pull request. Las versiones se marcan
con etiquetas `vX.Y.Z` tras aprobar la PR.

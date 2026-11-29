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

Cada canal publica `canal/program`. El conmutador funciona **sin reencodar**: cambia de fuente en un keyframe y reescribe
los tiempos para que `program` nunca se desconecte; así las salidas, el preview y las grabaciones futuras no pierden la conexión.

- **Auto:** pasa a backup si la activa no envía paquetes durante 2 s. Vuelve a main tras 10 s estable, con un mínimo de
  10 s entre cambios voluntarios y un máximo de 3 por minuto.
- **Forzar main / Forzar backup / Lock:** control manual desde la cabecera del canal.
- Medido en pruebas: un lector conectado a `program` no perdió la conexión al cortar main; el congelado de vídeo fue de
  unos 2 s (detección + espera al siguiente keyframe), con tiempos continuos.
- Limitación: main y backup deben tener los mismos parámetros de codec y resolución. La conmutación sin ningún
  congelado requeriría reencodar (modo A del documento de visión).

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

fps/GOP (ffprobe), HTTPS integrado, avisos externos (Telegram, correo, webhooks), conmutación con reencode (sin ningún congelado),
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

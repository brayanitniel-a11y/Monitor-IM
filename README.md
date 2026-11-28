# Monitor de Investigaciones de Mercado (IM)

Revisa **ISSSTE** e **IMSS** a las **7:00 y 18:45** (hora de México), detecta IM nuevas, baja sus archivos y los manda a Telegram. Una IM ya detectada **no se vuelve a enviar**.

IMSS-Bienestar ya no se monitorea: el portal dejó de publicar procedimientos por ese medio.

| Fuente | Qué baja de cada IM nueva |
|---|---|
| ISSSTE | Solo **anexo técnico** y **FOCON / FO CON** de la subpágina de la IM |
| IMSS | El zip/rar de la IM (el enlace del listado) |

## Instalación en el servidor (Linux)

```bash
git clone https://github.com/brayanitniel-a11y/Monitor-IM.git /opt/monitor-im   # o copia la carpeta
cd /opt/monitor-im
bash deploy/instalar.sh        # 1.ª vez: crea .env y se detiene
nano .env                      # TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID (puede ser el mismo bot/grupo de los otros monitores)
bash deploy/instalar.sh        # 2.ª vez: prueba real + programación
sudo systemctl start monitor-im.service   # línea base (ver abajo)
```

El instalador crea el entorno virtual, corre las pruebas, hace una **prueba real** (baja la IM más reciente de cada fuente y la manda al grupo marcada como "🧪 PRUEBA"), instala el timer de systemd y lo activa. No necesita navegador ni dependencias del sistema: solo `python3` y `pip`.

## Primera corrida = línea base

La primera vez que corre cada fuente registra todo lo ya publicado **sin mandar archivos** y avisa por Telegram que quedó lista. Desde ahí solo llegan las IM nuevas. Lánzala a mano (`sudo systemctl start monitor-im.service`) antes de que llegue la primera hora programada, para que el primer aviso no sea una avalancha.

## Avisos

- **IM nueva:** llegan los archivos con el nombre de la IM.
- **Sin IM nuevas:** `SIN NOVEDAD EN IM ISSSTE, IMSS` (solo las fuentes que corresponden) y `Revisión: dd/mm/aaaa hh:mm` en hora de México (`TZ_NAME` en `.env` para cambiarla). Una fuente que falló no se reporta como "sin novedad": sale como `⚠️ No se pudo revisar`.
- **Archivo que pesa más de lo que permite Telegram (50 MB):** no se descarga al servidor; llega el aviso con el **enlace de descarga**.
- **No se pudo descargar una IM:** aviso con el error (la 1.ª vez y a la 6.ª) y reintento en cada revisión.
- **ISSSTE falla (listado o descarga):** avisa una vez ("reintento en 10 min") y vuelve a intentar a los **10 minutos, hasta 3 veces** (`ISSSTE_REINTENTOS`, `ISSSTE_REINTENTO_MIN`). Un reintento repite solo lo pendiente; lo ya enviado no se manda otra vez. Si se agotan, queda como `⚠️ No se pudo revisar: ISSSTE` y se vuelve a intentar en la siguiente hora programada. Mientras reintenta, IMSS ya se revisó y reportó, y la corrida puede durar hasta ~35 min.
- **Una fuente falla 3 revisiones seguidas** (ya agotados los reintentos): aviso una sola vez.

## Limpieza de archivos

Los archivos de una IM se conservan en `descargas/` solo hasta la **siguiente revisión**: al arrancar, el monitor borra todo lo descargado antes (ya fue reportado). Si una descarga falla, se borra y se reintenta desde cero.

## Para no interferir con los otros monitores

- Prioridad baja (`nice`, `ionice idle`, tope de 40 % de CPU y 512 MB de memoria en systemd).
- Candado de ejecución: si ya hay una corrida, la segunda sale sin hacer nada.
- Espera aleatoria al arrancar, pausas de 1.5–3.5 s entre peticiones y una sola petición a la vez.
- 7:00 y 18:45 quedan fuera de las horas del monitor de ComprasMX (8:00, 13:00, 18:00, 21:00).

## Operación

```bash
systemctl list-timers monitor-im.timer              # próximas corridas
sudo systemctl start monitor-im.service             # correr ahora
journalctl -u monitor-im.service -n 50              # últimos logs
tail -f logs/monitor_im.log
.venv/bin/python monitor_im.py --descubrir issste   # diagnóstico: vuelca HTML y lista lo detectado (también: imss)
.venv/bin/python monitor_im.py --probar-descarga --enviar   # prueba real a Telegram
```

Variables opcionales en `.env`: `ISSSTE_PAGES` (páginas del listado por corrida), `ISSSTE_BASELINE_PAGES`, `JITTER_SECONDS`, `TZ_NAME`, `ISSSTE_TLS_FALLBACK=0` (desactiva el reintento sin verificar certificado, solo para `issste.gob.mx`).

Si prefieres cron en lugar de systemd: `deploy/crontab.example`.

## Prueba en GitHub Actions (opcional)

El workflow **Probar monitor IM** es manual y no marca nada como visto. Ojo: los servidores de GitHub están en EE. UU. y `issste.gob.mx` puede rechazar o ignorar esas conexiones (en la prueba dio `ConnectTimeout`), así que un fallo ahí no implica que falle en tu servidor en México.

## Pruebas

```bash
python3 tests/test_parsers.py
```

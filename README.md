# Monitor de Investigaciones de Mercado (IM)

Revisa ISSSTE, IMSS e IMSS-Bienestar a las **7:00 y 18:45**, detecta IM nuevas, baja sus archivos y los manda a Telegram. Una IM ya detectada **no se vuelve a enviar**.

| Fuente | Qué baja de cada IM nueva |
|---|---|
| ISSSTE | Solo **anexo técnico** y **FOCON / FO CON** de la subpágina |
| IMSS | El zip/rar de la IM (el enlace del listado) |
| IMSS-Bienestar | El zip del enlace DESCARGAR (directo); el aviso incluye fecha de envío, límite de recepción y límite de dudas |

## Instalación (servidor Linux)

```bash
sudo mkdir -p /opt/monitor-im && sudo chown $USER /opt/monitor-im
cp -r . /opt/monitor-im && cd /opt/monitor-im
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/playwright install --with-deps chromium   # necesario: IMSS-Bienestar arma su tabla en el navegador
cp .env.example .env && nano .env            # token y chat de Telegram
```

## Validar antes de programar (importante)

Corre esto una vez en el servidor y revisa la salida (cada sitio se comporta distinto según desde dónde se acceda):

```bash
.venv/bin/python monitor_im.py --descubrir imss
.venv/bin/python monitor_im.py --descubrir issste
.venv/bin/python monitor_im.py --descubrir bienestar
```

- `issste`: debe listar IM y, de la primera subpágina, un anexo técnico y un FOCON. Si no, mándame `state/descubrir/issste/*.html`.
- `bienestar`: debe listar las IM del día (hoy unas 30) con sus fechas y su enlace .zip. Dice si bastó el HTML simple o si tuvo que usar navegador; si no encuentra nada, mándame `state/descubrir/bienestar/*.html`.

Prueba de descarga real y de Telegram: baja la IM **más reciente** de cada fuente y la manda al grupo marcada como "🧪 PRUEBA". No toca el estado, así que no cambia qué IM se consideran nuevas:

```bash
.venv/bin/python monitor_im.py --probar-descarga --enviar
```

Sin `--enviar` solo descarga a `descargas/_prueba/`. En producción (sin banderas) solo se mandan las IM **nuevas**.

Luego una prueba sin enviar ni marcar nada:

```bash
.venv/bin/python monitor_im.py --dry-run --sin-espera
```

## Primera corrida real

La primera vez que corre cada fuente registra todo lo ya publicado como **línea base** (no manda archivos) y avisa por Telegram. Desde ahí solo llegan las nuevas.

## Programación

systemd (recomendado):

```bash
sudo cp deploy/monitor-im.service deploy/monitor-im.timer /etc/systemd/system/
sudo nano /etc/systemd/system/monitor-im.service   # usuario y ruta
sudo systemctl daemon-reload && sudo systemctl enable --now monitor-im.timer
systemctl list-timers monitor-im.timer
```

O cron: `deploy/crontab.example`.

## Para no interferir con los otros monitores

- Prioridad baja (`nice`, `ionice idle`, tope de CPU/memoria en systemd).
- Candado de ejecución: si ya hay una corrida, la segunda sale sin hacer nada.
- Espera aleatoria al arrancar, pausas de 1.5–3.5 s entre peticiones y una sola petición a la vez.
- 18:45 queda fuera de la ventana de las 18:00 y 21:00 del monitor de ComprasMX.

## Avisos

- **IM nuevas:** llegan los archivos con el nombre de la IM (y, en IMSS-Bienestar, las fechas de envío, recepción y dudas).
- **Sin IM nuevas:** `SIN NOVEDAD EN IM ISSSTE, IMSS, IMSS-BIENESTAR` (solo las fuentes que corresponden) y `Revisión: dd/mm/aaaa hh:mm` en hora de México (`TZ_NAME` en `.env` para cambiarla). Una fuente que falló no se reporta como "sin novedad": sale como `⚠️ No se pudo revisar`.
- **Archivo que pesa más de lo que permite Telegram (50 MB):** no se descarga al servidor; llega el aviso con el **enlace de descarga**.

## Limpieza de archivos

Los archivos de una IM se conservan en `descargas/` solo hasta la **siguiente revisión**: al arrancar, el monitor borra todo lo descargado antes (ya fue reportado). Si una descarga falla, se borra y se reintenta desde cero.

## Comportamiento ante fallos

- Una IM solo se marca como vista **después** de bajarla y enviarla; si algo falla, se reintenta en la siguiente revisión.
- Si una fuente falla 3 veces seguidas, avisa una sola vez por Telegram.
- Si no se puede descargar una IM, avisa por Telegram (1.ª vez y a la 6.ª) con el error, y la reintenta en cada revisión.
- Si un listado sale vacío cuando ya tenía registros, se trata como falla (no como "no hay nada").
- Si en el ISSSTE no aparece anexo técnico ni FOCON, avisa con el enlace de la subpágina.

## Pruebas

```bash
python3 tests/test_parsers.py
```

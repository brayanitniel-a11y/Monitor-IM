# Monitor de Investigaciones de Mercado (IM)

Revisa **ISSSTE** e **IMSS**, detecta IM nuevas, baja sus archivos y los manda a Telegram. Una IM ya detectada **no se vuelve a enviar**.

| Cuándo revisa (hora de México) | |
|---|---|
| Lunes a viernes | **8:00, 13:00, 18:00 y 23:00** |
| Sábado y domingo | **7:00 y 18:45** |
| A pedido | Escribir **`IM`** o **`revisar IM`** en el grupo de Telegram |

Los días festivos no se distinguen: cuentan como el día de la semana que sean.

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
nano .env                      # TELEGRAM_BOT_TOKEN (bot propio de IM) y TELEGRAM_CHAT_ID (el grupo)
bash deploy/instalar.sh        # 2.ª vez: prueba real + programación + comandos de Telegram
sudo systemctl start monitor-im.service   # línea base (ver abajo)
```

El instalador crea el entorno virtual, corre las pruebas, hace una **prueba real** (baja la IM más reciente de cada fuente y la manda al grupo marcada como "🧪 PRUEBA"), instala el timer de systemd y el servicio que atiende los comandos de Telegram, y los activa. No necesita navegador ni dependencias del sistema: solo `python3` y `pip`.

## Comandos de Telegram

El servicio `monitor-im-bot` escucha el grupo. Estos mensajes lanzan una revisión al momento (igual a la programada):

- `IM`, `revisar IM`, `revisión IM` (el mensaje completo, en mayúsculas o minúsculas)
- `/im`, `/revisar` (funcionan siempre, aunque el bot no lea los mensajes normales del grupo)

Responde "🔎 Revisando IM…" y, al terminar, llega el resultado de siempre (IM nuevas o `SIN NOVEDAD …`). Si ya hay una revisión corriendo, avisa "⏳ Ya hay una revisión en curso" y no lanza otra. Solo atiende al grupo de `TELEGRAM_CHAT_ID`; ignora otros chats y mensajes de más de 2 minutos.

**Configuración del bot en Telegram (una vez):**
1. Crea un bot propio para IM con **@BotFather** (`/newbot`), pon su token en `.env` y agrégalo al grupo.
2. Para que lea `IM` y `revisar IM` escritos a secas, en @BotFather usa `/setprivacy` → *Disable* (después saca al bot del grupo y vuélvelo a meter), o hazlo **administrador** del grupo. Si no, solo responderá a `/im`.
3. **No compartas el token con otro bot que también lea mensajes**: dos procesos con el mismo token se quitan los mensajes entre sí. Si el servicio detecta ese conflicto, avisa en el grupo y se detiene (código 78) para no afectar al otro bot.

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

Los archivos que se mandan a Telegram se guardan en `descargas/` y **se conservan 4 días como máximo** (`RETENCION_DIAS`). En cada revisión el monitor borra los archivos con más de 4 días y las carpetas que queden vacías, para no saturar el disco. Lo descargado de una IM no se vuelve a bajar ni a mandar. El log (`logs/`) se rota solo: 4 archivos de 1 MB como máximo.

## Para no interferir con los otros monitores

- Prioridad baja (`nice`, `ionice idle`, tope de 40 % de CPU y 512 MB de memoria en systemd).
- Candado de ejecución: si ya hay una corrida, la segunda sale sin hacer nada.
- Espera aleatoria al arrancar, pausas de 1.5–3.5 s entre peticiones y una sola petición a la vez.
- Los horarios entre semana (8:00, 13:00, 18:00) coinciden con los del monitor de ComprasMX: no se estorban porque cada uno tiene su propio candado, el IM corre con prioridad baja y cada corrida arranca con una espera aleatoria de hasta ~2.5 min. Si notas lentitud, se puede desfasar el IM unos minutos (`OnCalendar` en `deploy/monitor-im.timer`).

## Operación

```bash
systemctl list-timers monitor-im.timer              # próximas corridas
sudo systemctl start monitor-im.service             # correr ahora (o escribir "IM" en el grupo)
journalctl -u monitor-im.service -n 50              # últimos logs de las revisiones
journalctl -u monitor-im-bot.service -n 50          # logs de los comandos de Telegram
sudo systemctl restart monitor-im-bot.service       # reiniciar la escucha de comandos
tail -f logs/monitor_im.log
.venv/bin/python monitor_im.py --descubrir issste   # diagnóstico: vuelca HTML y lista lo detectado (también: imss)
.venv/bin/python monitor_im.py --probar-descarga --enviar   # prueba real a Telegram
```

Variables opcionales en `.env`: `RETENCION_DIAS`, `ISSSTE_PAGES` (páginas del listado por corrida), `ISSSTE_BASELINE_PAGES`, `JITTER_SECONDS`, `TZ_NAME`, `ISSSTE_TLS_FALLBACK=0` (desactiva el reintento sin verificar certificado, solo para `issste.gob.mx`).

Si prefieres cron en lugar de systemd: `deploy/crontab.example`.

## Prueba en GitHub Actions (opcional)

El workflow **Probar monitor IM** es manual y no marca nada como visto. Ojo: los servidores de GitHub están en EE. UU. y `issste.gob.mx` puede rechazar o ignorar esas conexiones (en la prueba dio `ConnectTimeout`), así que un fallo ahí no implica que falle en tu servidor en México.

## Pruebas

```bash
python3 tests/test_parsers.py
```

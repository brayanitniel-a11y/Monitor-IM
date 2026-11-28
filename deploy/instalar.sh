#!/usr/bin/env bash
# Instala el monitor de IM en este servidor Linux: revisiones programadas (L-V 8, 13, 18 y 23 h; fines 7:00 y 18:45,
# hora de México) y el servicio que atiende los comandos de Telegram ("IM", "revisar IM").
# Uso, desde la carpeta del proyecto:   bash deploy/instalar.sh
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME="${SUDO_USER:-$(id -un)}"
cd "$DIR"

echo "==> Proyecto: $DIR  | usuario: $USER_NAME"
command -v python3 >/dev/null || { echo "Falta python3"; exit 1; }

echo "==> Entorno virtual y dependencias"
python3 -m venv .venv
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -r requirements.txt

echo "==> Pruebas"
.venv/bin/python tests/test_parsers.py >/dev/null && echo "pruebas OK"

if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  echo "==> Se creó .env: llena TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID y vuelve a correr este script."
  exit 0
fi
if ! grep -Eq '^TELEGRAM_BOT_TOKEN=.+' .env || ! grep -Eq '^TELEGRAM_CHAT_ID=.+' .env; then
  echo "Falta TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID en $DIR/.env"; exit 1
fi
chmod 600 .env

echo "==> Prueba real contra los sitios (baja la IM más reciente de cada fuente y la manda a Telegram como PRUEBA)"
.venv/bin/python monitor_im.py --probar-descarga --enviar

echo "==> Programación (systemd)"
for f in monitor-im.service monitor-im.timer monitor-im-bot.service; do
  sed -e "s|__DIR__|$DIR|g" -e "s|__USER__|$USER_NAME|g" "deploy/$f" | sudo tee "/etc/systemd/system/$f" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable --now monitor-im.timer
sudo systemctl enable --now monitor-im-bot.service
systemctl list-timers monitor-im.timer --no-pager

cat <<MSG

Listo. Siguiente:
  1) Línea base (registra lo ya publicado SIN mandar archivos):
       sudo systemctl start monitor-im.service
  2) Revisiones: L-V 8:00, 13:00, 18:00 y 23:00; sábado y domingo 7:00 y 18:45.
     En el grupo de Telegram, escribir "IM" o "revisar IM" lanza una revisión al momento.
  Logs:  journalctl -u monitor-im.service -n 50   |   tail -f $DIR/logs/monitor_im.log
         journalctl -u monitor-im-bot.service -n 50   (comandos de Telegram)

Comandos de Telegram: si el bot no responde a "IM" escrito a secas, en @BotFather usa /setprivacy -> Disable
(y saca y vuelve a meter el bot al grupo), o hazlo administrador del grupo. "/im" funciona siempre.
Usa un bot PROPIO para IM: si otro proceso usa el mismo bot con getUpdates, se estorban.
MSG

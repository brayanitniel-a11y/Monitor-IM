#!/usr/bin/env bash
# Instala el monitor de IM en este servidor Linux y lo programa a las 7:00 y 18:45 (hora de México).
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
for f in monitor-im.service monitor-im.timer; do
  sed -e "s|__DIR__|$DIR|g" -e "s|__USER__|$USER_NAME|g" "deploy/$f" | sudo tee "/etc/systemd/system/$f" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable --now monitor-im.timer
systemctl list-timers monitor-im.timer --no-pager

cat <<MSG

Listo. Siguiente:
  1) Línea base (registra lo ya publicado SIN mandar archivos):
       sudo systemctl start monitor-im.service
  2) Desde ahí, a las 7:00 y 18:45 solo llegan IM nuevas o "SIN NOVEDAD".
  Logs:  journalctl -u monitor-im.service -n 50   |   tail -f $DIR/logs/monitor_im.log
MSG

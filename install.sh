#!/usr/bin/env bash
# Installe le serveur "Mails IMAP" sur un VPS Ubuntu/Debian.
# Usage : sudo bash install.sh mail-mcp.mondomaine.ch
# Peut etre relance sans risque : la cle et les comptes existants sont conserves.
set -euo pipefail

DOMAIN="${1:-}"
[ -n "$DOMAIN" ] || { echo "Usage : sudo bash install.sh <sous-domaine pointant vers ce serveur>"; exit 1; }
[ "$(id -u)" = "0" ] || { echo "A lancer avec sudo."; exit 1; }

SRC="$(cd "$(dirname "$0")" && pwd)"
APP=/opt/mail-mcp
ENVF=/etc/mail-mcp.env
PORT=8765

echo "== 1/5 Paquets"
apt-get update -qq
apt-get install -y -qq python3-venv >/dev/null

echo "== 2/5 Utilisateur et fichiers"
id mailmcp >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/mailmcp --shell /usr/sbin/nologin mailmcp
install -d -o root -g root -m 755 "$APP"
install -o root -g root -m 644 "$SRC/mail.py" "$SRC/server.py" "$APP/"
[ -x "$APP/venv/bin/python" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q "mcp>=1.20,<2" uvicorn

echo "== 3/5 Cle d'acces"
if [ ! -f "$ENVF" ]; then
  umask 077
  printf 'MAIL_MCP_TOKEN=%s\nMAIL_MCP_PORT=%s\n' "$(python3 -c 'import secrets;print(secrets.token_urlsafe(48))')" "$PORT" > "$ENVF"
fi
chown root:mailmcp "$ENVF"; chmod 640 "$ENVF"

echo "== 4/5 Service"
cat > /etc/systemd/system/mail-mcp.service <<EOF
[Unit]
Description=Serveur MCP Mails IMAP (lecture seule)
After=network-online.target
Wants=network-online.target

[Service]
User=mailmcp
Group=mailmcp
EnvironmentFile=$ENVF
ExecStart=$APP/venv/bin/python $APP/server.py
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=/var/lib/mailmcp

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q mail-mcp
systemctl restart mail-mcp

echo "== 5/5 HTTPS"
if command -v caddy >/dev/null 2>&1 || ! ss -ltn 2>/dev/null | grep -qE ':(80|443)\s'; then
  command -v caddy >/dev/null 2>&1 || apt-get install -y -qq caddy >/dev/null
  if ! grep -q "^$DOMAIN" /etc/caddy/Caddyfile 2>/dev/null; then
    printf '\n%s {\n\treverse_proxy 127.0.0.1:%s\n}\n' "$DOMAIN" "$PORT" >> /etc/caddy/Caddyfile
  fi
  systemctl enable -q caddy
  systemctl reload caddy 2>/dev/null || systemctl restart caddy
  HTTPS_OK=1
else
  HTTPS_OK=0
fi

sleep 2
systemctl is-active -q mail-mcp && echo "Service : actif" || { echo "Service : en echec -> journalctl -u mail-mcp -n 30"; exit 1; }

cat <<EOF

------------------------------------------------------------
INSTALLE.

1) Ajouter les boites (le mot de passe est demande au clavier) :
   sudo -u mailmcp -H python3 $APP/mail.py add --name dts --provider infomaniak --user ADRESSE
   sudo -u mailmcp -H python3 $APP/mail.py add --name cinetic --provider gmail --user ADRESSE

2) Dans Claude : Parametres > Connecteurs > Ajouter un connecteur personnalise
   URL              : https://$DOMAIN/mcp
   Methode          : Cle API
   Cle              : sudo grep TOKEN $ENVF | cut -d= -f2
   (la coller dans Claude uniquement, jamais dans une conversation)
------------------------------------------------------------
EOF
if [ "$HTTPS_OK" = "0" ]; then
  echo "ATTENTION : un autre serveur web occupe deja les ports 80/443."
  echo "Ajouter dans sa config un reverse proxy de https://$DOMAIN vers http://127.0.0.1:$PORT"
fi

#!/usr/bin/env bash
# Installe le connecteur "Cerveau perso" (coffre de notes Markdown) sur le VPS.
# Usage : sudo bash install.sh mail-mcp.mondomaine.ch
# Reutilise le domaine et le serveur web du connecteur mail. Peut etre relance sans risque :
# la cle et les notes existantes sont conservees.
set -euo pipefail

DOMAIN="${1:-}"
[ -n "$DOMAIN" ] || { echo "Usage : sudo bash install.sh <domaine deja utilise par le connecteur mail>"; exit 1; }
[ "$(id -u)" = "0" ] || { echo "A lancer avec sudo."; exit 1; }

SRC="$(cd "$(dirname "$0")" && pwd)"
APP=/opt/vault-mcp
DATA=/var/lib/vault
VAULT=$DATA/cerveau
ENVF=/etc/vault-mcp.env
PORT=8766
CADDY=/etc/caddy/Caddyfile

echo "== 1/5 Paquets"
apt-get update -qq
apt-get install -y -qq python3-venv git >/dev/null

echo "== 2/5 Utilisateur et programme"
id vaultmcp >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin vaultmcp
install -d -o vaultmcp -g vaultmcp -m 700 "$DATA"
install -d -o root -g root -m 755 "$APP"
install -o root -g root -m 644 "$SRC/server.py" "$APP/"
[ -x "$APP/venv/bin/python" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q "mcp>=1.20,<2" uvicorn

echo "== 3/5 Coffre"
if [ ! -d "$VAULT" ]; then
  install -d -o vaultmcp -g vaultmcp -m 700 "$VAULT"
  cp -r "$SRC/depart/." "$VAULT/"
  for d in Maison Projets Administratif Famille Loisirs Personnes "Références" Journal; do
    mkdir -p "$VAULT/$d"; touch "$VAULT/$d/.gitkeep"
  done
  chown -R vaultmcp:vaultmcp "$VAULT"
  sudo -u vaultmcp -H git -C "$VAULT" init -q
  sudo -u vaultmcp -H git -C "$VAULT" config user.name "Cerveau perso"
  sudo -u vaultmcp -H git -C "$VAULT" config user.email "cerveau@localhost"
  sudo -u vaultmcp -H git -C "$VAULT" add -A
  sudo -u vaultmcp -H git -C "$VAULT" commit -q -m "Structure de depart"
  echo "   coffre cree avec la structure de depart"
else
  echo "   coffre existant conserve"
fi

echo "== 4/5 Cle d'acces et service"
if [ ! -f "$ENVF" ]; then
  umask 077
  printf 'VAULT_MCP_TOKEN=%s\nVAULT_MCP_PORT=%s\nVAULT_DIR=%s\n' \
    "$(python3 -c 'import secrets;print(secrets.token_urlsafe(48))')" "$PORT" "$VAULT" > "$ENVF"
fi
chown root:vaultmcp "$ENVF"; chmod 640 "$ENVF"
cat > /etc/systemd/system/vault-mcp.service <<UNIT
[Unit]
Description=Serveur MCP Cerveau perso (coffre de notes)
After=network-online.target
Wants=network-online.target

[Service]
User=vaultmcp
Group=vaultmcp
EnvironmentFile=$ENVF
ExecStart=$APP/venv/bin/python $APP/server.py
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$DATA

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable -q vault-mcp
systemctl restart vault-mcp

echo "== 5/5 HTTPS"
if [ ! -f "$CADDY" ] || ! grep -q "^$DOMAIN" "$CADDY"; then
  echo "ERREUR : le domaine $DOMAIN n'est pas dans $CADDY. Installer d'abord le connecteur mail avec ce domaine."
  exit 1
fi
if ! grep -q "127.0.0.1:$PORT" "$CADDY"; then
  cp "$CADDY" "$CADDY.avant-cerveau"
  python3 - "$CADDY" "$DOMAIN" "$PORT" <<'PY'
import sys
path, domain, port = sys.argv[1:4]
lines = open(path).read().split("\n")
out, inside, done = [], False, False
for line in lines:
    out.append(line)
    if line.startswith(domain) and line.rstrip().endswith("{"):
        inside = True
    elif inside and not done and "reverse_proxy" in line:
        out.append(f"\treverse_proxy /cerveau/* 127.0.0.1:{port}")
        done = True
    elif inside and line.strip() == "}":
        inside = False
open(path, "w").write("\n".join(out))
sys.exit(0 if done else 1)
PY
  if ! caddy validate --config "$CADDY" --adapter caddyfile >/dev/null 2>&1; then
    cp "$CADDY.avant-cerveau" "$CADDY"
    echo "ERREUR : configuration du serveur web invalide, l'ancienne a ete restauree."
    exit 1
  fi
  systemctl reload caddy
fi

sleep 3
systemctl is-active -q vault-mcp && echo "Service : actif" || { echo "Service : en echec -> journalctl -u vault-mcp -n 30"; exit 1; }
CODE=$(curl -s -o /dev/null -w "%{http_code}" -X POST "https://$DOMAIN/cerveau/mcp" || true)
MAIL=$(curl -s -o /dev/null -w "%{http_code}" -X POST "https://$DOMAIN/mcp" || true)
echo "Test HTTPS cerveau : $CODE (attendu 401) | connecteur mail : $MAIL (attendu 401)"

cat <<FIN

------------------------------------------------------------
INSTALLE.

Dans Claude : Parametres > Connecteurs > Ajouter un connecteur personnalise
   Nom     : Cerveau perso
   URL     : https://$DOMAIN/cerveau/mcp
   Methode : Cle API
   Cle     : sudo grep TOKEN $ENVF | cut -d= -f2
   (la coller dans Claude uniquement, jamais dans une conversation)

Les notes sont dans $VAULT (fichiers Markdown, historique git).
------------------------------------------------------------
FIN

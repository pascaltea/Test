#!/usr/bin/env bash
# Sauvegarde quotidienne du coffre "Cerveau perso" vers un depot Git prive (GitHub ou autre).
# Usage : sudo bash sauvegarde.sh git@github.com:moncompte/cerveau-perso.git
# Peut etre relance sans risque : la cle existante est conservee.
#
# Ce que fait le script :
#   1. cree une cle SSH reservee a cette sauvegarde (hors du coffre) ;
#   2. affiche la cle publique a coller dans le depot prive (cle de deploiement, en ecriture) ;
#   3. installe une tache quotidienne qui pousse tout l'historique du coffre vers ce depot.
set -euo pipefail

REMOTE="${1:-}"
[ -n "$REMOTE" ] || { echo "Usage : sudo bash sauvegarde.sh git@github.com:moncompte/cerveau-perso.git"; exit 1; }
[ "$(id -u)" = "0" ] || { echo "A lancer avec sudo."; exit 1; }
case "$REMOTE" in
  git@*:*/*.git) ;;
  *) echo "Adresse attendue au format SSH : git@github.com:moncompte/cerveau-perso.git"; exit 1 ;;
esac

DATA=/var/lib/vault
VAULT=$DATA/cerveau
SSHDIR=$DATA/.ssh
KEY=$SSHDIR/sauvegarde
RUN=/usr/local/bin/vault-sauvegarde

[ -d "$VAULT/.git" ] || { echo "Coffre introuvable dans $VAULT. Installer d'abord le connecteur Cerveau perso."; exit 1; }

echo "== 1/3 Cle de sauvegarde"
install -d -o vaultmcp -g vaultmcp -m 700 "$SSHDIR"
if [ ! -f "$KEY" ]; then
  sudo -u vaultmcp ssh-keygen -q -t ed25519 -N "" -C "sauvegarde-cerveau-perso" -f "$KEY"
  echo "   cle creee"
else
  echo "   cle existante conservee"
fi

echo "== 2/3 Tache quotidienne"
cat > "$RUN" <<SCRIPT
#!/usr/bin/env bash
# Pousse l'historique du coffre vers le depot de sauvegarde. Lance par vault-sauvegarde.timer.
set -euo pipefail
export GIT_SSH_COMMAND="ssh -i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=$SSHDIR/known_hosts"
cd "$VAULT"
git push -q "$REMOTE" HEAD:refs/heads/main
date -Is > "$DATA/derniere-sauvegarde.txt"
SCRIPT
chmod 755 "$RUN"

cat > /etc/systemd/system/vault-sauvegarde.service <<UNIT
[Unit]
Description=Sauvegarde du coffre Cerveau perso vers un depot Git prive
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=vaultmcp
Group=vaultmcp
ExecStart=$RUN
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$DATA
UNIT

cat > /etc/systemd/system/vault-sauvegarde.timer <<UNIT
[Unit]
Description=Sauvegarde quotidienne du coffre Cerveau perso

[Timer]
OnCalendar=*-*-* 05:40:00
RandomizedDelaySec=600
Persistent=true

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable -q --now vault-sauvegarde.timer

echo "== 3/3 Premier envoi"
if systemctl start vault-sauvegarde.service 2>/dev/null; then
  echo
  echo "Sauvegarde reussie. Elle se refera chaque nuit vers 5h40."
  echo "Derniere sauvegarde : $(cat "$DATA/derniere-sauvegarde.txt")"
else
  echo
  echo "Le depot n'accepte pas encore cette cle. Il reste une etape, une seule fois :"
  echo
  echo "  1. Ouvrir le depot prive sur GitHub : Settings > Deploy keys > Add deploy key"
  echo "  2. Titre : VPS cerveau perso. Cocher \"Allow write access\"."
  echo "  3. Coller cette cle :"
  echo
  cat "$KEY.pub"
  echo
  echo "  4. Relancer la meme commande."
fi

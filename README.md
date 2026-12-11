# Mails IMAP pour Claude, sans ordinateur allumé

Un petit serveur à poser sur un VPS. Il lit tes boîtes mail en IMAP (Infomaniak, Gmail, autres) et les expose à Claude sous forme de connecteur personnalisé. Lecture seule : il ne marque rien comme lu, ne déplace rien, ne supprime rien et ne peut pas envoyer de mail.

## Contenu

- `mail.py` : le client IMAP (le même que dans le skill mail-imap)
- `server.py` : le connecteur (4 outils : comptes, dossiers, recherche, lecture)
- `install.sh` : l'installation complète sur Ubuntu ou Debian

## Avant de commencer

1. Un VPS Ubuntu ou Debian avec accès sudo.
2. Un sous-domaine qui pointe vers l'adresse IP du VPS, par exemple `mail-mcp.tondomaine.ch` (enregistrement DNS de type A). Il sert au certificat HTTPS, obligatoire pour un connecteur.
3. Les ports 80 et 443 ouverts dans le pare-feu du VPS.
4. Un mot de passe dédié par boîte : mot de passe spécifique côté Infomaniak, « mot de passe d'application » côté Gmail.

## Installation

Copier ce dossier sur le VPS, puis :

```bash
sudo bash install.sh mail-mcp.tondomaine.ch
```

Le script affiche ensuite les deux étapes restantes : ajouter les boîtes, puis brancher le connecteur dans Claude avec l'URL et la clé.

Avec Claude Code sur le VPS, tu peux simplement lui dire :
« Installe le dossier mail-mcp-vps avec install.sh sur le sous-domaine X, vérifie que le service tourne et que https://X/mcp répond 401 sans clé. Ne lance pas la commande add à ma place, je saisis les mots de passe moi-même. »

## Vérifier

```bash
systemctl status mail-mcp
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://mail-mcp.tondomaine.ch/mcp   # doit répondre 401
sudo -u mailmcp -H python3 /opt/mail-mcp/mail.py search --limit 3                       # doit lister 3 mails
```

## Sécurité, en clair

- Le serveur n'écoute qu'en local. Seul le proxy HTTPS (Caddy) est exposé.
- Sans la clé, toute requête est refusée. La clé est dans `/etc/mail-mcp.env`.
- Qui a la clé peut lire tes mails. Ne la colle que dans les réglages du connecteur Claude.
- Pour changer la clé : supprimer `/etc/mail-mcp.env`, relancer `install.sh`, mettre à jour le connecteur.
- Les mots de passe mail sont dans `/var/lib/mailmcp/.config/claude-mail/accounts.json`, lisible uniquement par l'utilisateur système `mailmcp`.
- Pour tout couper : `sudo systemctl disable --now mail-mcp`, puis révoquer les mots de passe dédiés chez Infomaniak et Google.

## Limites de cette version

- Les pièces jointes sont listées (nom, type, taille) mais leur contenu n'est pas transmis.
- Outlook.com et Microsoft 365 refusent souvent l'IMAP par mot de passe.

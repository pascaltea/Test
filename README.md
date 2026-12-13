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
- Outlook.com n'accepte plus les mots de passe : utiliser `add-outlook` (voir ci-dessous).

## Ajouter une boîte Outlook.com / Hotmail

Microsoft impose une connexion par code (OAuth). Il faut une inscription d'application Microsoft Entra, faite une fois :

1. entra.microsoft.com > Inscriptions d'applications > Nouvelle inscription. Types de comptes : comptes personnels Microsoft (ou « tout annuaire et comptes personnels »). Pas d'URI de redirection.
2. Authentification > Paramètres avancés > Autoriser les flux clients publics : Oui.
3. Autorisations d'API > Ajouter > API utilisées par mon organisation > Office 365 Exchange Online > Autorisations déléguées > IMAP.AccessAsUser.All. Ajouter aussi Microsoft Graph > offline_access.
4. Copier l'« ID d'application (client) ». Ce n'est pas un secret.
5. Dans Outlook.com : Paramètres > Courrier > Transfert et IMAP > autoriser l'IMAP.

Puis sur le serveur :

```bash
sudo -u mailmcp -H python3 /opt/mail-mcp/mail.py add-outlook --name outlook --user ADRESSE --client-id ID_APPLICATION
```

La commande affiche un code à saisir sur microsoft.com/devicelogin. Aucun mot de passe n'est stocké, seulement un jeton révocable depuis account.microsoft.com (Confidentialité > Applications et services).

## Sauvegarder le coffre Cerveau perso hors du serveur

Le coffre garde tout son historique, mais sur le même disque. Pour en avoir une copie ailleurs chaque nuit :

1. Créer un dépôt **privé** vide sur GitHub, par exemple `cerveau-perso`.
2. Sur le serveur : `sudo bash ~/mail-mcp-vps/cerveau/sauvegarde.sh git@github.com:COMPTE/cerveau-perso.git`
3. Le script affiche une clé : la coller dans le dépôt (Settings > Deploy keys, avec « Allow write access »), puis relancer la même commande.

La sauvegarde part ensuite chaque nuit vers 5h40. La clé ne donne accès qu'à ce dépôt.

## Brouillons (dépôt uniquement, jamais d'envoi)

L'outil `mail_draft` dépose un brouillon dans le dossier Brouillons d'un compte. Il passe par IMAP, qui ne sait pas envoyer de mail : l'envoi reste toujours manuel, depuis la boîte.

Par défaut, seul le compte `dts` est autorisé. Pour changer la liste, ajouter dans `/etc/mail-mcp.env` une ligne `MAIL_DRAFT_ACCOUNTS=dts,autre` puis `sudo systemctl restart mail-mcp`.

Pour une réponse, le brouillon reprend le destinataire, l'objet « Re: », le fil de discussion et la citation du message d'origine. Le nom d'expéditeur est repris du dernier mail envoyé.

La police et la signature sont recopiées à l'identique depuis le dernier mail envoyé en HTML qui porte la signature complète (les 40 derniers mails envoyés sont examinés). Si aucun n'est trouvé, le brouillon est en texte simple.

Si la signature diffère d'un appareil à l'autre, ajouter dans `/etc/mail-mcp.env` la ligne `MAIL_DRAFT_SIGNATURE=caps` pour toujours reprendre celle où le nom est en capitales (`mixed` pour l'autre, `recent` par défaut pour la plus récente), puis `sudo systemctl restart mail-mcp`.

## Journal des accès

Chaque appel au connecteur mail est noté dans le journal du service : l'heure, l'adresse d'où vient la requête, l'outil utilisé et le compte visé. Les tentatives sans la bonne clé y figurent aussi. Aucune clé ni contenu de mail n'y est écrit.

- Les accès du jour : `sudo journalctl -u mail-mcp --since today | grep acces`
- Les tentatives refusées : `sudo journalctl -u mail-mcp | grep REFUS`

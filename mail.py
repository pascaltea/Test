#!/usr/bin/env python3
"""Acces IMAP en lecture seule a plusieurs boites mail (Infomaniak, Gmail, autres).

Aucune dependance : Python 3.8+ standard uniquement.
Les boites sont toujours ouvertes en lecture seule (EXAMINE) : rien n'est
marque comme lu, deplace ou supprime.

Config : ~/.config/claude-mail/accounts.json (droits 600)
Mots de passe : trousseau macOS (service "claude-mail") si disponible,
sinon champ "password" du fichier de config.
"""
import argparse
import base64
import datetime as dt
import email
import email.policy
import getpass
import html
import imaplib
import json
import os
import re
import subprocess
import sys
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime

CONFIG_DIR = os.path.expanduser(os.environ.get("CLAUDE_MAIL_DIR", "~/.config/claude-mail"))
CONFIG = os.path.join(CONFIG_DIR, "accounts.json")
KEYCHAIN_SERVICE = "claude-mail"
PRESETS = {
    "infomaniak": ("mail.infomaniak.com", 993),
    "gmail": ("imap.gmail.com", 993),
    "outlook": ("outlook.office365.com", 993),
    "fastmail": ("imap.fastmail.com", 993),
    "icloud": ("imap.mail.me.com", 993),
}
SKIP_FLAGS = ("\\noselect", "\\trash", "\\junk", "\\drafts", "\\all")
SKIP_NAMES = ("trash", "junk", "spam", "corbeille", "drafts", "brouillons", "indésirables")


def die(msg, code=1):
    print(json.dumps({"error": msg}, ensure_ascii=False))
    sys.exit(code)


# ---------- config et mots de passe ----------

def load_config():
    if not os.path.exists(CONFIG):
        return {}
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg):
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    tmp = CONFIG + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG)


def has_keychain():
    return sys.platform == "darwin" and os.path.exists("/usr/bin/security")


def keychain_set(user, password):
    subprocess.run(
        ["/usr/bin/security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", user, "-w", password],
        check=True, capture_output=True,
    )


def keychain_get(user):
    r = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", user, "-w"],
        capture_output=True, text=True,
    )
    return r.stdout.rstrip("\n") if r.returncode == 0 else None


def get_password(acc):
    env = os.environ.get("CLAUDE_MAIL_PW_" + re.sub(r"\W", "_", acc["name"]).upper())
    if env:
        return env
    if acc.get("password"):
        return acc["password"]
    if has_keychain():
        pw = keychain_get(acc["user"])
        if pw:
            return pw
    die(f"Mot de passe introuvable pour le compte '{acc['name']}'. Relancer : mail.py add --name {acc['name']} ...")


def pick_accounts(cfg, name):
    if not cfg:
        die("Aucun compte configure. Voir la section Installation du SKILL.md (commande 'add').")
    if name in (None, "all"):
        return [dict(v, name=k) for k, v in cfg.items()]
    if name not in cfg:
        die(f"Compte inconnu : {name}. Comptes disponibles : {', '.join(cfg)}")
    return [dict(cfg[name], name=name)]


# ---------- IMAP ----------

def connect(acc):
    try:
        m = imaplib.IMAP4_SSL(acc["host"], int(acc.get("port", 993)), timeout=30)
        m.login(acc["user"], get_password(acc))
        return m
    except imaplib.IMAP4.error as e:
        die(f"[{acc['name']}] Connexion refusee par le serveur : {e}")
    except OSError as e:
        die(
            f"[{acc['name']}] Serveur {acc['host']} injoignable ({e}). "
            "Si ce shell est un environnement cloud, le port IMAP y est bloque : "
            "lancer le script sur l'ordinateur de l'utilisateur."
        )


def utf7_decode(s):
    def rep(mo):
        b64 = mo.group(1)
        if not b64:
            return "&"
        b64 = b64.replace(",", "/")
        return base64.b64decode(b64 + "=" * (-len(b64) % 4)).decode("utf-16-be")
    return re.sub(r"&([^-]*)-", rep, s)


def utf7_encode(s):
    out, buf = [], []

    def flush():
        if buf:
            b = base64.b64encode("".join(buf).encode("utf-16-be")).decode().rstrip("=").replace("/", ",")
            out.append("&" + b + "-")
            buf.clear()
    for ch in s:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def quote(folder):
    return '"' + utf7_encode(folder).replace("\\", "\\\\").replace('"', '\\"') + '"'


LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?:"(?P<sep>[^"]*)"|NIL)\s+(?P<name>.+)')


def list_folders(m):
    typ, data = m.list()
    res = []
    for line in data or []:
        if isinstance(line, tuple):  # nom en litteral
            head, name = line[0], line[1]
            mo = re.match(rb"\((?P<flags>[^)]*)\)", head)
            flags = mo.group("flags").decode() if mo else ""
            raw = name.decode("utf-8", "replace")
        elif isinstance(line, bytes):
            mo = LIST_RE.match(line)
            if not mo:
                continue
            flags = mo.group("flags").decode()
            raw = mo.group("name").decode("utf-8", "replace").strip()
            if raw.startswith('"') and raw.endswith('"'):
                raw = raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        else:
            continue
        res.append({"folder": utf7_decode(raw), "flags": flags})
    return res


def searchable(folders):
    keep = []
    for f in folders:
        fl = f["flags"].lower()
        if any(x in fl for x in SKIP_FLAGS):
            continue
        if f["folder"].split("/")[-1].split(".")[-1].lower() in SKIP_NAMES:
            continue
        keep.append(f["folder"])
    return keep


def imap_date(s):
    return dt.date.fromisoformat(s).strftime("%d-%b-%Y")


def build_criteria(a):
    """Renvoie (args, literal). Les valeurs ASCII sont entre guillemets ; une valeur
    accentuee part en litteral IMAP (place en dernier), seule forme sure partout."""
    flags, plain, accented = [], [], []
    for key, val in (("TEXT", a.text), ("FROM", a.sender), ("TO", a.to), ("SUBJECT", a.subject)):
        if not val:
            continue
        (plain if val.isascii() else accented).append((key, val))
    if a.since:
        flags.extend(["SINCE", imap_date(a.since)])
    if a.before:
        flags.extend(["BEFORE", imap_date(a.before)])
    if a.unseen:
        flags.append("UNSEEN")

    def q(val):
        return '"' + val.replace("\\", "\\\\").replace('"', '\\"') + '"'
    args = list(flags)
    for key, val in plain:
        args.extend([key, q(val)])
    literal = None
    for key, val in accented[:-1]:  # repli : guillemets en UTF-8, accepte par la plupart des serveurs
        args.extend([key, q(val).encode("utf-8")])
    if accented:
        key, val = accented[-1]
        args.append(key)
        literal = val.encode("utf-8")
        args = ["CHARSET", "UTF-8"] + args
    return (args or ["ALL"]), literal


def hdr(v):
    if not v:
        return ""
    try:
        return str(make_header(decode_header(v))).replace("\r", "").replace("\n", " ").strip()
    except Exception:
        return str(v)


def iso(v):
    try:
        return parsedate_to_datetime(v).isoformat()
    except Exception:
        return v or ""


def fetch_headers(m, uids):
    out = []
    for i in range(0, len(uids), 200):
        chunk = b",".join(uids[i:i + 200]).decode()
        typ, data = m.uid("FETCH", chunk, "(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS (DATE FROM TO CC SUBJECT MESSAGE-ID)])")
        for part in data or []:
            if not isinstance(part, tuple):
                continue
            meta = part[0].decode("utf-8", "replace")
            uid = re.search(r"UID (\d+)", meta)
            msg = email.message_from_bytes(part[1])
            out.append({
                "uid": uid.group(1) if uid else None,
                "date": iso(msg.get("Date")),
                "from": hdr(msg.get("From")),
                "to": hdr(msg.get("To")),
                "subject": hdr(msg.get("Subject")),
                "unread": "\\Seen" not in meta,
                "message_id": (msg.get("Message-ID") or "").strip(),
            })
    return out


def html_to_text(s):
    s = re.sub(r"(?is)<(script|style|head).*?</\1>", "", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h\d>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", s).strip()


def body_and_attachments(msg):
    plain, htm, atts = [], [], []
    for part in msg.walk():
        if part.is_multipart():
            continue
        fn = part.get_filename()
        disp = (part.get_content_disposition() or "")
        ctype = part.get_content_type()
        if fn or disp == "attachment":
            payload = part.get_payload(decode=True) or b""
            atts.append({"filename": hdr(fn) or "sans-nom", "type": ctype, "size": len(payload), "_data": payload})
            continue
        if ctype in ("text/plain", "text/html"):
            try:
                txt = part.get_content()
            except Exception:
                txt = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
            (plain if ctype == "text/plain" else htm).append(txt)
    body = "\n".join(plain).strip() or html_to_text("\n".join(htm))
    return body, atts


# ---------- commandes ----------

def cmd_add(a):
    cfg = load_config()
    host, port = a.host, a.port
    if a.provider:
        host, port = PRESETS[a.provider]
    if not host:
        die("Indiquer --provider (infomaniak, gmail, ...) ou --host.")
    pw = getpass.getpass(f"Mot de passe (ou mot de passe d'application) pour {a.user} : ")
    acc = {"host": host, "port": port, "user": a.user, "name": a.name, "password": pw}
    m = connect(acc)
    m.logout()
    entry = {"host": host, "port": port, "user": a.user}
    if has_keychain() and not a.no_keychain:
        keychain_set(a.user, pw)
        where = "trousseau macOS"
    else:
        entry["password"] = pw
        where = CONFIG + " (droits 600)"
    cfg[a.name] = entry
    save_config(cfg)
    print(f"OK : compte '{a.name}' connecte. Mot de passe range dans : {where}")


def cmd_remove(a):
    cfg = load_config()
    acc = cfg.pop(a.name, None)
    if not acc:
        die(f"Compte inconnu : {a.name}")
    save_config(cfg)
    if has_keychain():
        subprocess.run(["/usr/bin/security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", acc["user"]], capture_output=True)
    print(f"OK : compte '{a.name}' retire.")


def cmd_accounts(a):
    cfg = load_config()
    print(json.dumps([{"name": k, "user": v["user"], "host": v["host"]} for k, v in cfg.items()], ensure_ascii=False, indent=1))


def cmd_folders(a):
    out = {}
    for acc in pick_accounts(load_config(), a.account):
        m = connect(acc)
        out[acc["name"]] = list_folders(m)
        m.logout()
    print(json.dumps(out, ensure_ascii=False, indent=1))


def cmd_search(a):
    crit, literal = build_criteria(a)
    results = []
    for acc in pick_accounts(load_config(), a.account):
        m = connect(acc)
        folders = searchable(list_folders(m)) if a.all_folders else [a.folder]
        for folder in folders:
            typ, _ = m.select(quote(folder), readonly=True)
            if typ != "OK":
                if not a.all_folders:
                    results.append({"account": acc["name"], "folder": folder, "error": "dossier introuvable (voir 'folders')"})
                continue
            try:
                if literal:
                    m.literal = literal
                typ, data = m.uid("SEARCH", *crit)
            except imaplib.IMAP4.error as e:
                results.append({"account": acc["name"], "folder": folder, "error": str(e)})
                continue
            uids = (data[0] or b"").split() if typ == "OK" else []
            uids = uids[-a.limit:]
            for h in fetch_headers(m, uids):
                h.update(account=acc["name"], folder=folder)
                results.append(h)
        m.logout()
    ok = [r for r in results if "error" not in r]
    ok.sort(key=lambda r: r["date"], reverse=True)
    ok = ok[:a.limit]
    print(json.dumps({"count": len(ok), "messages": ok, "errors": [r for r in results if "error" in r]}, ensure_ascii=False, indent=1))


def cmd_read(a):
    acc = pick_accounts(load_config(), a.account)[0]
    m = connect(acc)
    typ, _ = m.select(quote(a.folder), readonly=True)
    if typ != "OK":
        die(f"Dossier introuvable : {a.folder}")
    typ, data = m.uid("FETCH", str(a.uid), "(BODY.PEEK[])")
    raw = next((p[1] for p in data or [] if isinstance(p, tuple)), None)
    m.logout()
    if raw is None:
        die(f"Message introuvable : uid {a.uid} dans {a.folder}")
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    body, atts = body_and_attachments(msg)
    saved = []
    if a.save_attachments:
        os.makedirs(a.save_attachments, exist_ok=True)
        for i, at in enumerate(atts):
            name = re.sub(r"[^\w.\- ]", "_", at["filename"]) or f"piece-{i}"
            path = os.path.join(a.save_attachments, name)
            with open(path, "wb") as f:
                f.write(at["_data"])
            saved.append(path)
    truncated = len(body) > a.max_chars
    print(json.dumps({
        "account": acc["name"], "folder": a.folder, "uid": str(a.uid),
        "date": iso(msg.get("Date")), "from": hdr(msg.get("From")), "to": hdr(msg.get("To")),
        "cc": hdr(msg.get("Cc")), "subject": hdr(msg.get("Subject")),
        "message_id": (msg.get("Message-ID") or "").strip(),
        "in_reply_to": (msg.get("In-Reply-To") or "").strip(),
        "body": body[:a.max_chars], "body_truncated": truncated,
        "attachments": [{k: v for k, v in at.items() if k != "_data"} for at in atts],
        "saved": saved,
    }, ensure_ascii=False, indent=1))


def main():
    p = argparse.ArgumentParser(description="Lecture seule de boites mail en IMAP")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("add", help="ajouter un compte (demande le mot de passe au clavier)")
    s.add_argument("--name", required=True, help="nom court, ex. dts, cinetic, perso")
    s.add_argument("--user", required=True, help="adresse mail complete")
    s.add_argument("--provider", choices=sorted(PRESETS))
    s.add_argument("--host")
    s.add_argument("--port", type=int, default=993)
    s.add_argument("--no-keychain", action="store_true")
    s.set_defaults(fn=cmd_add)

    s = sub.add_parser("remove")
    s.add_argument("--name", required=True)
    s.set_defaults(fn=cmd_remove)

    s = sub.add_parser("accounts")
    s.set_defaults(fn=cmd_accounts)

    s = sub.add_parser("folders")
    s.add_argument("--account", default="all")
    s.set_defaults(fn=cmd_folders)

    s = sub.add_parser("search", help="chercher dans un ou tous les comptes")
    s.add_argument("--account", default="all")
    s.add_argument("--folder", default="INBOX")
    s.add_argument("--all-folders", action="store_true", help="tous les dossiers sauf corbeille, spam, brouillons")
    s.add_argument("--text", help="mot ou expression, dans tout le message")
    s.add_argument("--from", dest="sender")
    s.add_argument("--to")
    s.add_argument("--subject")
    s.add_argument("--since", help="AAAA-MM-JJ inclus")
    s.add_argument("--before", help="AAAA-MM-JJ exclu")
    s.add_argument("--unseen", action="store_true")
    s.add_argument("--limit", type=int, default=30)
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("read", help="lire un message complet")
    s.add_argument("--account", required=True)
    s.add_argument("--folder", default="INBOX")
    s.add_argument("--uid", required=True)
    s.add_argument("--max-chars", type=int, default=20000)
    s.add_argument("--save-attachments", metavar="DOSSIER")
    s.set_defaults(fn=cmd_read)

    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

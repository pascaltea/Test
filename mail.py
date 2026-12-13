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
import time
import urllib.error
import urllib.parse
import urllib.request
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



# ---------- Microsoft (Outlook.com, Hotmail, Live) : connexion OAuth2 ----------
# Microsoft n'accepte plus les mots de passe en IMAP. On passe par le "device code" :
# l'utilisateur saisit un code sur microsoft.com/devicelogin, et on garde un jeton
# de rafraichissement dans la config (droits 600). Aucun mot de passe n'est stocke.

MS_AUTHORITY = os.environ.get("CLAUDE_MAIL_MS_AUTHORITY", "https://login.microsoftonline.com")
MS_SCOPE = "https://outlook.office.com/IMAP.AccessAsUser.All offline_access"
MS_HOST = "outlook.office365.com"


def ms_post(tenant, endpoint, fields):
    url = f"{MS_AUTHORITY}/{tenant}/oauth2/v2.0/{endpoint}"
    data = urllib.parse.urlencode(fields).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            return {"error": f"http_{e.code}", "error_description": str(e)}
    except OSError as e:
        return {"error": "network", "error_description": str(e)}


def ms_device_login(client_id, tenant):
    d = ms_post(tenant, "devicecode", {"client_id": client_id, "scope": MS_SCOPE})
    if "device_code" not in d:
        die(f"Microsoft a refuse la demande : {d.get('error')} - {d.get('error_description', '')[:300]}")
    print("\n  1) Ouvrir : " + d.get("verification_uri", "https://microsoft.com/devicelogin"))
    print("  2) Saisir le code : " + d["user_code"])
    print("  3) Se connecter avec le compte Outlook et accepter.\n  En attente...", flush=True)
    wait = int(d.get("interval", 5))
    end = time.time() + int(d.get("expires_in", 900))
    while time.time() < end:
        time.sleep(wait)
        t = ms_post(tenant, "token", {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": client_id, "device_code": d["device_code"],
        })
        if "access_token" in t:
            return t
        err = t.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            wait += 5
            continue
        die(f"Connexion Microsoft echouee : {err} - {t.get('error_description', '')[:300]}")
    die("Delai depasse : le code n'a pas ete saisi a temps. Relancer la commande.")


def ms_access_token(acc):
    """Renvoie un jeton d'acces valide ; renouvelle et enregistre le jeton de rafraichissement."""
    if acc.get("access_token") and acc.get("expires_at", 0) > time.time() + 120:
        return acc["access_token"]
    t = ms_post(acc.get("tenant", "consumers"), "token", {
        "grant_type": "refresh_token", "client_id": acc["client_id"],
        "refresh_token": acc["refresh_token"], "scope": MS_SCOPE,
    })
    if "access_token" not in t:
        die(f"[{acc['name']}] Session Microsoft expiree ou revoquee ({t.get('error')}). "
            f"Relancer : mail.py add-outlook --name {acc['name']} --user {acc['user']} --client-id {acc['client_id']}")
    cfg = load_config()
    entry = cfg.get(acc["name"], {})
    entry.update(access_token=t["access_token"], expires_at=int(time.time()) + int(t.get("expires_in", 3600)))
    if t.get("refresh_token"):
        entry["refresh_token"] = t["refresh_token"]
    cfg[acc["name"]] = entry
    save_config(cfg)
    return t["access_token"]


def xoauth2(user, token):
    return ("user=%s\x01auth=Bearer %s\x01\x01" % (user, token)).encode()


# ---------- IMAP ----------

def connect(acc):
    try:
        m = imaplib.IMAP4_SSL(acc["host"], int(acc.get("port", 993)), timeout=30)
        if acc.get("auth") == "ms-oauth":
            token = acc.get("_token") or ms_access_token(acc)
            m.authenticate("XOAUTH2", lambda _c: xoauth2(acc["user"], token))
        else:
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


def cmd_add_outlook(a):
    cfg = load_config()
    t = ms_device_login(a.client_id, a.tenant)
    acc = {"name": a.name, "host": MS_HOST, "port": 993, "user": a.user, "auth": "ms-oauth", "_token": t["access_token"]}
    m = connect(acc)
    m.logout()
    if not t.get("refresh_token"):
        die("Microsoft n'a pas fourni de jeton de rafraichissement (portee offline_access refusee).")
    cfg[a.name] = {
        "host": MS_HOST, "port": 993, "user": a.user, "auth": "ms-oauth",
        "client_id": a.client_id, "tenant": a.tenant,
        "refresh_token": t["refresh_token"], "access_token": t["access_token"],
        "expires_at": int(time.time()) + int(t.get("expires_in", 3600)),
    }
    save_config(cfg)
    print(f"OK : compte '{a.name}' connecte via Microsoft. Jetons ranges dans : {CONFIG} (droits 600)")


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
        **({"html": html_part(msg)[:a.max_chars]} if getattr(a, "html", False) else {}),
        "attachments": [{k: v for k, v in at.items() if k != "_data"} for at in atts],
        "saved": saved,
    }, ensure_ascii=False, indent=1))


# ---------- brouillons (depot uniquement : IMAP ne peut pas envoyer) ----------

DRAFT_ACCOUNTS = [x.strip() for x in os.environ.get("MAIL_DRAFT_ACCOUNTS", "dts").split(",") if x.strip()]
MAX_DRAFT_CHARS = 20000


def find_folder(folders, flag, names):
    for f in folders:
        if flag in f["flags"].lower():
            return f["folder"]
    low = {f["folder"].lower(): f["folder"] for f in folders}
    for n in names:
        if n in low:
            return low[n]
    return None


def last_sent_from(m, folders, fallback):
    """Reprend l'en-tete From du dernier mail envoye, pour que le brouillon porte le meme nom d'expediteur."""
    sent = find_folder(folders, "\\sent", ("sent", "sent items", "sent messages", "envoyés", "éléments envoyés", "inbox.sent"))
    if not sent:
        return fallback
    typ, _ = m.select(quote(sent), readonly=True)
    if typ != "OK":
        return fallback
    typ, data = m.uid("SEARCH", None, "ALL")
    uids = (data[0] or b"").split() if typ == "OK" and data else []
    if not uids:
        return fallback
    typ, data = m.uid("FETCH", uids[-1].decode(), "(BODY.PEEK[HEADER.FIELDS (FROM)])")
    raw = next((p[1] for p in data or [] if isinstance(p, tuple)), b"")
    frm = hdr(email.message_from_bytes(raw).get("From"))
    return frm if frm and fallback.lower() in frm.lower() else fallback


def quote_original(msg):
    body, _ = body_and_attachments(msg)
    body = body[:MAX_DRAFT_CHARS]
    try:
        when = parsedate_to_datetime(msg.get("Date")).strftime("%d.%m.%Y à %H:%M")
    except Exception:
        when = hdr(msg.get("Date"))
    head = f"Le {when}, {hdr(msg.get('From'))} a écrit :"
    return head + "\n\n" + "\n".join("> " + line for line in body.splitlines())


# ---------- mise en forme : reprendre la typo et la signature d'un vrai mail envoye ----------

from html.parser import HTMLParser

VOID_TAGS = {"br", "img", "hr", "meta", "link", "input", "area", "base", "col", "embed", "source", "track", "wbr"}
BLOCK_TAGS = {"div", "p", "tr", "li", "table", "blockquote", "h1", "h2", "h3", "h4", "ul", "ol", "pre"}
SKIP_TEXT_TAGS = {"script", "style", "head", "title"}
QUOTE_CLASSES = ("ik_mail_quote", "gmail_quote", "moz-cite-prefix", "yahoo_quoted", "outlookmessageheader", "gmail_attr")
QUOTE_IDS = ("divrplyfwdmsg", "appendonsend", "mail-editor-reference-message-container")
QUOTE_TEXT_RE = re.compile(
    r"^\s*(Le\s.{5,120}\sa écrit|On\s.{5,120}\swrote|Début du message réexpédié|Begin forwarded message|"
    r"-{2,}\s*(Original|Message d'origine|Forwarded)|De\s*:\s|From\s*:\s)", re.I | re.S)


class HNode:
    __slots__ = ("tag", "raw", "attrs", "children", "parent", "data")

    def __init__(self, tag=None, raw="", attrs=None, parent=None, data=""):
        self.tag, self.raw, self.attrs, self.parent, self.data = tag, raw, dict(attrs or []), parent, data
        self.children = []

    def html(self):
        if self.tag is None:
            return self.data
        if self.tag == "#root":
            return "".join(c.html() for c in self.children)
        inner = "".join(c.html() for c in self.children)
        return self.raw + inner + ("" if self.tag in VOID_TAGS else f"</{self.tag}>")

    def text(self):
        if self.tag is None:
            return html.unescape(self.data)
        if self.tag in SKIP_TEXT_TAGS or self.tag == "#comment":
            return ""
        out = []
        for c in self.children:
            t = c.text()
            if c.tag in BLOCK_TAGS:
                t = "\n" + t + "\n"
            elif c.tag == "br":
                t = "\n"
            out.append(t)
        return "".join(out)

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()

    def ancestors(self):
        n = self.parent
        while n is not None:
            yield n
            n = n.parent


class HTree(HTMLParser):
    """Arbre HTML minimal qui conserve le texte source de chaque balise, pour le recopier a l'identique."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.root = HNode("#root")
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        n = HNode(tag, self.get_starttag_text() or f"<{tag}>", attrs, self.cur)
        self.cur.children.append(n)
        if tag not in VOID_TAGS:
            self.cur = n

    def handle_startendtag(self, tag, attrs):
        raw = self.get_starttag_text() or f"<{tag}>"
        n = HNode(tag, raw, attrs, self.cur)
        self.cur.children.append(n)
        if tag not in VOID_TAGS:
            n.raw = raw.rstrip("/>").rstrip() + ">"

    def handle_endtag(self, tag):
        n = self.cur
        while n is not None and n.tag != tag:
            n = n.parent
        if n is not None and n.parent is not None:
            self.cur = n.parent

    def _text(self, data):
        self.cur.children.append(HNode(None, parent=self.cur, data=data))

    def handle_data(self, data):
        self._text(data)

    def handle_entityref(self, name):
        self._text(f"&{name};")

    def handle_charref(self, name):
        self._text(f"&#{name};")

    def handle_comment(self, data):
        self.cur.children.append(HNode("#comment", f"<!--{data}-->", parent=self.cur))

    def handle_decl(self, decl):
        pass


def parse_html(s):
    t = HTree()
    try:
        t.feed(s)
        t.close()
    except Exception:
        pass
    for n in t.root.walk():  # un commentaire se serialise tel quel
        if n.tag == "#comment":
            n.data, n.tag = n.raw, None
    return t.root


def is_quote(n):
    if n.tag is None:
        return False
    if n.tag == "blockquote":
        return True
    cls = (n.attrs.get("class") or "").lower()
    if any(c in cls for c in QUOTE_CLASSES) or (n.attrs.get("id") or "").lower() in QUOTE_IDS:
        return True
    return n.tag in ("div", "p", "span", "b") and bool(QUOTE_TEXT_RE.match(n.text().replace("\xa0", " ")))


def has_quote(n):
    return any(is_quote(x) for x in n.walk())


def css_decls(style):
    out = {}
    for part in (style or "").split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().lower()] = v.strip()
    return out


FONT_PROPS = ("font-family", "font-size", "color", "line-height")


def font_style(nodes):
    """Fusionne les styles de police portes par une chaine d'elements (du plus externe au plus interne)."""
    merged = {}
    for n in nodes:
        if n.tag is None:
            continue
        d = css_decls(n.attrs.get("style"))
        if n.tag == "font":
            if n.attrs.get("face"):
                d.setdefault("font-family", n.attrs["face"])
            if n.attrs.get("color"):
                d.setdefault("color", n.attrs["color"])
        for k in FONT_PROPS:
            if d.get(k):
                merged[k] = d[k]
    return "; ".join(f"{k}: {v}" for k, v in merged.items())


def analyse_sent_html(src, name):
    """Extrait d'un mail envoye : la signature (HTML exact), le style de police du texte, les styles d'en-tete.
    Renvoie None si aucune signature complete n'est reconnue."""
    root = parse_html(src)
    body = next((n for n in root.walk() if n.tag == "body"), root)
    key = name.casefold()
    target = None
    for n in body.walk():
        if n.tag is None:
            txt = html.unescape(n.data).replace("\xa0", " ").casefold()
            # le nom doit ouvrir la ligne : au milieu d'une phrase, ce n'est pas une signature
            if key in txt and not txt.split(key, 1)[0].strip() and not any(is_quote(a) for a in n.ancestors()):
                target = n
                break
    if target is None:
        return None
    e = target if target.parent is body else target.parent

    def text_before(parent, child):
        out = []
        for c in parent.children:
            if c is child:
                break
            out.append(c.text())
        return "".join(out).replace("\xa0", " ").strip()

    if e is not target and text_before(e, target):
        return None  # le nom est au milieu d'une phrase, pas en tete de signature
    while e.parent is not None and e.parent is not body:
        par = e.parent
        if text_before(par, e) or has_quote(par):
            break
        e = par
    par = e.parent or body
    start = par.children.index(e)
    sig = []
    for n in par.children[start:]:
        if is_quote(n) or has_quote(n):
            break
        sig.append(n)
    while sig and not sig[-1].text().replace("\xa0", " ").strip() and not any(x.tag == "img" for x in sig[-1].walk()):
        sig.pop()
    sig_text = re.sub(r"\n\s*\n+", "\n", "".join(("\n" + n.text() + "\n") if n.tag in BLOCK_TAGS else n.text() for n in sig)).strip()
    sig_text = sig_text.replace("\xa0", " ")
    if not (40 <= len(sig_text) <= 1500) or not (re.search(r"\d[\d .]{6,}\d", sig_text) or "www." in sig_text.lower() or "@" in sig_text):
        return None  # signature courte (prenom seul) : on cherche un mail avec la signature complete
    lead_blank = False
    for n in (x for top in sig for x in top.walk()):
        if n.tag == "br":
            lead_blank = True
            break
        if n.tag is None and html.unescape(n.data).replace("\xa0", " ").strip():
            break
    sig_chain = [a for a in reversed(list(e.ancestors())) if a.tag not in ("#root", "html", "body")]
    sig_html = "".join(n.html() for n in sig)
    sig_style = font_style([body] + sig_chain)
    if sig_style:
        sig_html = f'<div style="{html.escape(sig_style, quote=True)}">{sig_html}</div>'

    # style du texte : premier texte du corps, hors signature et hors citation
    sig_ids = {id(x) for n in sig for x in n.walk()}
    first = None
    for n in body.walk():
        if n.tag is None and html.unescape(n.data).replace("\xa0", " ").strip() and id(n) not in sig_ids:
            if not any(is_quote(a) or a.tag in SKIP_TEXT_TAGS for a in n.ancestors()):
                first = n
                break
    chain = [body] + ([a for a in reversed(list(first.ancestors())) if a.tag not in ("#root", "html", "body")] if first else [])
    para = next((a for a in (first.ancestors() if first else []) if a.tag in ("div", "p")), None)
    para_open = para.raw if para is not None and para is not body and len(para.raw) < 400 else "<div>"
    para_tag = para.tag if para_open != "<div>" else "div"
    head = next((n for n in root.walk() if n.tag == "head"), None)
    head_styles = "".join(n.html() for n in head.children if n.tag == "style") if head else ""
    body_attrs = body.raw[5:-1] if body.tag == "body" and body.raw.lower().startswith("<body") else ""
    return {"sig_html": sig_html, "sig_text": sig_text, "text_style": font_style(chain),
            "para_open": para_open, "para_tag": para_tag, "head_styles": head_styles, "body_attrs": body_attrs,
            "lead_blank": lead_blank}


def html_part(msg):
    """Code HTML du message. Certains logiciels (Mail d'Apple avec une image dans le texte) decoupent
    le message en plusieurs morceaux HTML : ils sont alors recolles dans l'ordre."""
    parts = []
    for part in msg.walk():
        if not part.is_multipart() and part.get_content_type() == "text/html" and not part.get_filename():
            try:
                parts.append(part.get_content())
            except Exception:
                parts.append((part.get_payload(decode=True) or b"").decode("utf-8", "replace"))
    if len(parts) <= 1:
        return parts[0] if parts else ""
    root = parse_html(parts[0])
    body = next((n for n in root.walk() if n.tag == "body"), root)
    for extra in parts[1:]:
        r2 = parse_html(extra)
        b2 = next((n for n in r2.walk() if n.tag == "body"), r2)
        for c in b2.children:
            c.parent = body
            body.children.append(c)
    return root.html()


# Quelle signature reprendre quand l'utilisateur en a plusieurs (une par appareil) :
# "recent" = celle du dernier mail envoye ; "caps" = celle ou le nom est en capitales ; "mixed" = l'autre.
SIGNATURE_PREF = os.environ.get("MAIL_DRAFT_SIGNATURE", "recent").strip().lower()


def sent_template(m, folders, name, scan=40, max_size=400000):
    """Cherche, du plus recent au plus ancien, un mail envoye en HTML qui porte la signature complete."""
    sent = find_folder(folders, "\\sent", ("sent", "sent items", "sent messages", "envoyés", "éléments envoyés", "inbox.sent"))
    if not sent or not name:
        return None
    typ, _ = m.select(quote(sent), readonly=True)
    if typ != "OK":
        return None
    typ, data = m.uid("SEARCH", None, "ALL")
    uids = (data[0] or b"").split() if typ == "OK" and data else []
    fallback = None
    if SIGNATURE_PREF != "recent":
        scan = max(scan, 120)  # une variante precise peut dater de plusieurs jours
    for uid in reversed(uids[-scan:]):
        typ, data = m.uid("FETCH", uid.decode(), "(RFC822.SIZE)")
        meta = b" ".join(p if isinstance(p, bytes) else p[0] for p in data or [] if p)
        mo = re.search(rb"RFC822\.SIZE (\d+)", meta)
        if mo and int(mo.group(1)) > max_size:
            continue
        typ, data = m.uid("FETCH", uid.decode(), "(BODY.PEEK[])")
        raw = next((p[1] for p in data or [] if isinstance(p, tuple)), None)
        if not raw:
            continue
        src = html_part(email.message_from_bytes(raw, policy=email.policy.default))
        if not src:
            continue
        try:
            tpl = analyse_sent_html(src, name)
        except Exception:
            tpl = None
        if tpl:
            tpl["source_uid"] = uid.decode()
            caps = tpl["sig_text"][:len(name)].isupper()
            if SIGNATURE_PREF == "recent" or (SIGNATURE_PREF == "caps") == caps:
                return tpl
            fallback = fallback or tpl  # pas la variante voulue : on la garde en secours
    return fallback


def strip_signature(body, sig_text):
    """Retire du texte fourni une signature deja recopiee en fin de message, pour ne pas la doubler."""
    norm = lambda x: re.sub(r"\s+", " ", x).strip().casefold()
    sig_lines = {norm(x) for x in sig_text.splitlines() if norm(x)}
    lines = body.rstrip().splitlines()
    cut = len(lines)
    while cut > 0 and (not norm(lines[cut - 1]) or norm(lines[cut - 1]) in sig_lines):
        cut -= 1
    removed = [x for x in lines[cut:] if norm(x)]
    return ("\n".join(lines[:cut]).rstrip() if len(removed) >= 2 else body.rstrip())


MAX_INLINE_BYTES = 8 * 1024 * 1024


def inline_images(msg):
    """Images placees dans le texte du message d'origine (reperees par leur Content-ID)."""
    out, total = {}, 0
    for part in msg.walk():
        cid = (part.get("Content-ID") or "").strip().strip("<>")
        if part.is_multipart() or not cid or part.get_content_maintype() != "image":
            continue
        data = part.get_payload(decode=True) or b""
        total += len(data)
        if total > MAX_INLINE_BYTES:
            break
        out[cid] = (data, part.get_content_subtype(), hdr(part.get_filename()) or None)
    return out


def clean_quoted_html(src, keep_cids=()):
    """Corps HTML du message cite. Les scripts sont retires ; une image du texte n'est gardee que si
    elle est jointe au brouillon (keep_cids). Renvoie aussi la liste des images reellement utilisees."""
    root = parse_html(src)
    body = next((n for n in root.walk() if n.tag == "body"), root)
    used = []
    for n in list(root.walk()):
        drop = n.tag == "script"
        if n.tag == "img":
            ref = urllib.parse.unquote((n.attrs.get("src") or "").strip())
            if ref.lower().startswith("cid:"):
                cid = ref[4:]
                if cid in keep_cids:
                    used.append(cid)
                else:
                    drop = True
        if drop and n.parent is not None:
            n.parent.children.remove(n)
    # les styles declares dans l'en-tete du message d'origine (interlignes, marges) suivent la citation
    head = next((n for n in root.walk() if n.tag == "head"), None)
    styles = "".join(n.html() for n in head.children if n.tag == "style") if head is not None and head is not body else ""
    return styles + "".join(c.html() for c in body.children), used


def text_to_html(text, para_open, para_tag):
    out = []
    for line in text.split("\n"):
        out.append(f"{para_open}{html.escape(line, quote=False) if line.strip() else '<br>'}</{para_tag}>")
    return "".join(out)


def build_html(body, tpl, original=None, body_html=None, images=None):
    """Renvoie (code HTML, liste des identifiants d'images du message d'origine a joindre)."""
    empty = "" if tpl.get("lead_blank") else f"{tpl['para_open']}<br></{tpl['para_tag']}>"
    inner = body_html if body_html else text_to_html(body, tpl["para_open"], tpl["para_tag"]) + empty + tpl["sig_html"]
    if tpl["text_style"] and not body_html:
        inner = f'<div style="{html.escape(tpl["text_style"], quote=True)}">{inner}</div>'
    quoted, used = "", []
    if original is not None:
        try:
            when = parsedate_to_datetime(original.get("Date")).strftime("%d.%m.%Y à %H:%M")
        except Exception:
            when = hdr(original.get("Date"))
        oh = html_part(original)
        if oh:
            oq, used = clean_quoted_html(oh, set(images or ()))
        else:
            ot, _ = body_and_attachments(original)
            oq = html.escape(ot[:MAX_DRAFT_CHARS], quote=False).replace("\n", "<br>")
        quoted = (f'<div><br></div><blockquote type="cite"><div>Le {html.escape(when)}, '
                  f'{html.escape(hdr(original.get("From")))} a écrit :</div><br>{oq}</blockquote>')
    return ('<html><head><meta http-equiv="content-type" content="text/html; charset=utf-8">'
            f'{tpl["head_styles"]}</head><body{tpl["body_attrs"]}>{inner}{quoted}</body></html>'), used


def build_draft(frm, to, cc, subject, body, original=None, tpl=None, body_html=None):
    from email.message import EmailMessage
    from email.utils import formatdate, make_msgid
    msg = EmailMessage()
    msg["From"] = frm
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    domain = frm.rsplit("@", 1)[-1].strip("> ") or "localhost"
    msg["Message-ID"] = make_msgid(domain=domain)
    text = body.rstrip() + "\n"
    if tpl is not None and not body_html:
        text += "\n" + tpl["sig_text"] + "\n"
    if original is not None:
        mid = (original.get("Message-ID") or "").strip()
        if mid:
            msg["In-Reply-To"] = mid
            refs = " ".join(x for x in ((original.get("References") or "").split() + [mid]) if x)
            msg["References"] = refs
        text += "\n" + quote_original(original) + "\n"
    msg.set_content(text, subtype="plain", charset="utf-8")
    if tpl is not None:
        images = inline_images(original) if original is not None else {}
        code, used = build_html(body, tpl, original, body_html, images)
        msg.add_alternative(code, subtype="html", charset="utf-8")
        part = msg.get_body(("html",))
        for cid in dict.fromkeys(used):
            data, subtype, fname = images[cid]
            part.add_related(data, maintype="image", subtype=subtype, cid=f"<{cid}>",
                             **({"filename": fname} if fname else {}), disposition="inline")
    return msg


def cmd_draft(a):
    try:
        req = json.load(sys.stdin)
    except Exception as e:
        die(f"Entree JSON invalide : {e}")
    name = str(req.get("account") or "")
    if name not in DRAFT_ACCOUNTS:
        die(f"Le depot de brouillons n'est pas autorise pour le compte '{name}'. Comptes autorises : {', '.join(DRAFT_ACCOUNTS) or 'aucun'}.")
    body = str(req.get("body") or "")
    if not body.strip():
        die("Le corps du brouillon est vide.")
    if len(body) > MAX_DRAFT_CHARS:
        die(f"Brouillon trop long ({len(body)} caracteres, maximum {MAX_DRAFT_CHARS}).")
    to, cc, subject = (str(req.get(k) or "").strip() for k in ("to", "cc", "subject"))
    for field in (to, cc, subject):
        if "\n" in field or "\r" in field:
            die("Retour a la ligne interdit dans les champs to, cc et subject.")
    reply_uid = str(req.get("reply_uid") or "").strip()
    reply_folder = str(req.get("reply_folder") or "INBOX")

    acc = pick_accounts(load_config(), name)[0]
    m = connect(acc)
    folders = list_folders(m)
    drafts = find_folder(folders, "\\drafts", ("drafts", "brouillons", "inbox.drafts", "draft"))
    if not drafts:
        m.logout()
        die("Dossier des brouillons introuvable sur ce compte.")

    original = None
    if reply_uid:
        typ, _ = m.select(quote(reply_folder), readonly=True)
        if typ != "OK":
            m.logout()
            die(f"Dossier introuvable : {reply_folder}")
        typ, data = m.uid("FETCH", reply_uid, "(BODY.PEEK[])")
        raw = next((p[1] for p in data or [] if isinstance(p, tuple)), None)
        if raw is None:
            m.logout()
            die(f"Message introuvable : uid {reply_uid} dans {reply_folder}")
        original = email.message_from_bytes(raw, policy=email.policy.default)
        if not to:
            to = hdr(original.get("Reply-To") or original.get("From"))
        if not subject:
            osub = hdr(original.get("Subject"))
            subject = osub if re.match(r"(?i)\s*re\s*:", osub) else "Re: " + osub
    if not to:
        m.logout()
        die("Destinataire manquant (to), ou reply_uid pour repondre a un message.")
    if not subject:
        m.logout()
        die("Objet manquant (subject).")

    frm = last_sent_from(m, folders, acc["user"])
    tpl, body_html = None, str(req.get("body_html") or "").strip()
    if len(body_html) > 60000:
        m.logout()
        die("body_html trop long (maximum 60000 caracteres).")
    if req.get("signature", True) is not False or body_html:
        display = re.sub(r"\s*<[^>]*>\s*$", "", frm).strip(' "')
        tpl = sent_template(m, folders, display if "@" not in display else "")
        if tpl is not None and not body_html:
            body = strip_signature(body, tpl["sig_text"])
        if tpl is None and body_html:
            tpl = {"sig_html": "", "sig_text": "", "text_style": "", "para_open": "<div>", "para_tag": "div",
                   "head_styles": "", "body_attrs": ""}
    msg = build_draft(frm, to, cc, subject, body, original, tpl, body_html or None)
    typ, data = m.append(quote(drafts), "(\\Draft \\Seen)", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
    m.logout()
    if typ != "OK":
        die(f"Le serveur a refuse le brouillon : {data}")
    print(json.dumps({
        "ok": True, "account": acc["name"], "folder": drafts, "from": frm, "to": to, "cc": cc,
        "subject": subject, "reply_to_uid": reply_uid or None,
        "format": ("html fourni" if body_html else "typo et signature reprises du mail envoye uid " + tpl["source_uid"]) if tpl else "texte simple (aucun mail envoye avec signature complete trouve)",
        "signature": (tpl or {}).get("sig_text") or None,
        "note": "Brouillon depose. Rien n'a ete envoye : l'envoi se fait a la main depuis la boite.",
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

    s = sub.add_parser("add-outlook", help="ajouter un compte Outlook.com / Hotmail (connexion Microsoft par code)")
    s.add_argument("--name", required=True)
    s.add_argument("--user", required=True, help="adresse Outlook complete")
    s.add_argument("--client-id", required=True, help="ID d'application (client) de l'inscription Microsoft Entra")
    s.add_argument("--tenant", default="consumers", help="consumers (comptes perso), common, ou ID d'annuaire")
    s.set_defaults(fn=cmd_add_outlook)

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
    s.add_argument("--html", action="store_true", help="ajouter le code HTML brut du message")
    s.set_defaults(fn=cmd_read)

    s = sub.add_parser("draft", help="deposer un brouillon (JSON sur l'entree standard), sans rien envoyer")
    s.set_defaults(fn=cmd_draft)

    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

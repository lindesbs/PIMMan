"""Email accounts of the installed mail programs.

Reads them and takes them over into KMail, Mailspring or Geary. No user interface.
"""

import configparser
import ctypes
import glob
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import time
from base64 import b64decode, b64encode
from contextlib import suppress
from email.header import decode_header, make_header
from email.utils import formataddr, parseaddr

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

import mail_accounts
from core import AccountError, read_password, save_password
from programs import back_up, config_path, data_path, on_bus

TARGETS = {"kmail": "KMail", "mailspring": "Mailspring", "geary": "Geary"}
MAILSPRING = "Mailspring/config.json"
KEY = ("Mailspring Keys", "Mailspring Safe Storage")
# How Mailspring spells the encryption.
SPELLED = {"SSL": "SSL / TLS", "STARTTLS": "STARTTLS", "None": "none"}
# How Geary spells the encryption.
GEARY_TLS = {"transport": "SSL", "start-tls": "STARTTLS", "none": "None"}
# Signing in through the browser, as Thunderbird and KMail count it.
OAUTH2, XOAUTH2 = 10, 9

# An account is {"from", "id", "name", "address", "browser"} and the servers as in
# mail_accounts.py; "out" has a "user" of its own.
# With "browser" the program has no password but a sign-in that is valid for this
# program only.


# --- Thunderbird -------------------------------------------------------------


def _profile():
    """The folder of the profile Thunderbird opens, or None."""
    for base in (os.path.expanduser("~/.thunderbird"), config_path("thunderbird")):
        ini = configparser.RawConfigParser(strict=False)
        ini.read(os.path.join(base, "profiles.ini"), encoding="utf-8")
        parts = [ini[name] for name in ini.sections()]
        chosen = [
            p["default"]
            for p in parts
            if p.name.startswith("Install") and "default" in p
        ]
        for path in chosen + [
            p["path"] for p in parts if p.get("default") == "1" and "path" in p
        ]:
            if os.path.exists(os.path.join(base, path, "prefs.js")):
                return os.path.join(base, path)
    return None


def _thunderbird():
    folder = _profile()
    if not folder:
        return []
    with open(os.path.join(folder, "prefs.js"), encoding="utf-8") as file:
        lines = re.findall(r'^user_pref\("(mail\.[^"]+)", (.*)\);$', file.read(), re.M)
    prefs = {key: json.loads(value, strict=False) for key, value in lines}

    def server(kind, name, tls, user):
        def get(key, default=""):
            return prefs.get(f"mail.{kind}.{name}.{key}", default)

        safety = {1: "STARTTLS", 2: "STARTTLS", 3: "SSL"}.get(get(tls), "None")
        usual = {"server": (993, 143), "smtpserver": (465, 587)}[kind][safety != "SSL"]
        found = {
            "host": get("hostname"),
            "port": get("port", usual),
            "tls": safety,
            "user": get(user),
        }
        return found, get("authMethod") == OAUTH2

    found = []
    for account in prefs.get("mail.accountmanager.accounts", "").split(","):
        name = prefs.get(f"mail.account.{account}.server")
        # shortcut: only the first sender of an account, take all if someone uses
        # several
        sender = prefs.get(f"mail.account.{account}.identities", "").split(",")[0]
        # Local folders, POP3, newsgroups.
        if not sender or prefs.get(f"mail.server.{name}.type") != "imap":
            continue
        receive, browser = server("server", name, "socketType", "userName")
        smtp = prefs.get(f"mail.identity.{sender}.smtpServer") or prefs.get(
            "mail.smtp.defaultserver"
        )
        send, also = server("smtpserver", smtp, "try_ssl", "username")
        found.append(
            {
                "from": "Thunderbird",
                "id": account,
                "name": prefs.get(f"mail.identity.{sender}.fullName", ""),
                "address": prefs.get(f"mail.identity.{sender}.useremail", ""),
                "user": receive.pop("user"),
                "in": receive,
                "out": send if send["host"] else None,
                "browser": browser or also,
            }
        )
    return found


class _Item(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint),
        ("data", ctypes.c_void_p),
        ("len", ctypes.c_uint),
    ]


def _reveal(folder, coded):
    """Decrypt values from Thunderbird's logins.json with Mozilla's own library.

    It only reads, so Thunderbird can stay open.
    """
    nss, plain = ctypes.CDLL("libnss3.so"), []
    trouble = AccountError(
        "Thunderbird's passwords cannot be read, probably because a primary password"
        " protects them. Enter the password of the mailbox here."
    )
    # 1: read only.
    if nss.NSS_Initialize(f"sql:{folder}".encode(), b"", b"", b"secmod.db", 1):
        raise trouble
    try:
        for raw in map(b64decode, coded):
            buffer, result = ctypes.create_string_buffer(raw, len(raw)), _Item()
            item = _Item(0, ctypes.addressof(buffer), len(raw))
            if nss.PK11SDR_Decrypt(ctypes.byref(item), ctypes.byref(result), None):
                raise trouble
            plain.append(ctypes.string_at(result.data, result.len).decode())
            nss.SECITEM_ZfreeItem(ctypes.byref(result), 0)
        return plain
    finally:
        nss.NSS_Shutdown()


def _thunderbird_passwords(account):
    places = [
        (f"imap://{account['in']['host']}", account["user"]),
        (f"smtp://{account['out']['host']}", account["out"]["user"]),
    ]
    folder = _profile()
    try:
        with open(os.path.join(folder, "logins.json"), encoding="utf-8") as file:
            logins = [
                entry
                for entry in json.load(file)["logins"]
                if entry["hostname"] in dict(places)
            ]
    except FileNotFoundError:
        return "", ""
    if not logins:
        return "", ""
    keys = ("encryptedUsername", "encryptedPassword")
    plain = _reveal(folder, [entry[key] for entry in logins for key in keys])
    known = {
        (entry["hostname"], user): password
        for entry, user, password in zip(logins, plain[::2], plain[1::2])
    }
    return tuple(known.get(place, "") for place in places)


# --- Mailspring --------------------------------------------------------------


def _settings():
    """Mailspring's settings file, or None before its first start."""
    try:
        with open(config_path(MAILSPRING), encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return None


def _mailspring():
    names = {spelled: tls for tls, spelled in SPELLED.items()}
    result = []
    for account in (_settings() or {}).get("*", {}).get("accounts") or []:
        stored = account["settings"]
        if not stored.get("imap_host"):
            continue
        receive, send = (
            {
                "host": stored[f"{way}_host"],
                "port": int(stored[f"{way}_port"]),
                "tls": names.get(stored.get(f"{way}_security"), "None"),
            }
            for way in ("imap", "smtp")
        )
        result.append(
            {
                "from": "Mailspring",
                "id": account["id"],
                "name": account.get("name", ""),
                "address": account["emailAddress"],
                "user": stored["imap_username"],
                "in": receive,
                "out": send | {"user": stored["smtp_username"]},
                "browser": account["provider"] in ("gmail", "office365", "outlook"),
            }
        )
    return result


def _cipher():
    """Chromium's encryption (os_crypt).

    Mailspring uses it with a key of its own in KWallet.
    """
    key = hashlib.pbkdf2_hmac("sha1", read_password(KEY).encode(), b"saltysalt", 1, 16)
    return Cipher(algorithms.AES(key), modes.CBC(b" " * 16))


def _unlock(settings):
    """All of Mailspring's passwords: {"<address>-imap": password, ...}"""
    stored = settings["*"].get("credentials")
    if not stored or stored == "null":
        return {}
    blob = bytes(stored["data"])
    try:
        if blob[:3] != b"v11" or not read_password(KEY):
            raise ValueError
        step, strip = _cipher().decryptor(), PKCS7(128).unpadder()
        padded = step.update(blob[3:]) + step.finalize()
        return json.loads(strip.update(padded) + strip.finalize())
    except ValueError:
        raise AccountError(
            "Mailspring's saved passwords cannot be read. Start Mailspring once, quit"
            " it and try again."
        ) from None


def _lock(keys):
    # Mailspring has never stored a password; this is how it would create its key.
    if not read_password(KEY):
        save_password(KEY, b64encode(secrets.token_bytes(16)).decode())
    step, fill = _cipher().encryptor(), PKCS7(128).padder()
    padded = fill.update(json.dumps(keys).encode()) + fill.finalize()
    return {
        "type": "Buffer",
        "data": list(b"v11" + step.update(padded) + step.finalize()),
    }


def _add_to_mailspring(account, password, out_password):
    mail_accounts.check(account, password, out_password)
    require_closed("mailspring")
    settings = _settings()
    if not settings:
        raise AccountError(
            "Mailspring is not set up yet. Start it once, quit it and try again."
        )
    if any(_same(account, other) for other in _mailspring()):
        raise AccountError("This account is already in Mailspring.")
    address, receive, send = account["address"], account["in"], account["out"]
    keys, part = _unlock(settings), settings["*"]
    who = {
        "imap_username": account["user"],
        "imap_host": receive["host"],
        "smtp_username": send["user"] or account["user"],
        "smtp_host": send["host"],
    }
    # Same rule as idForAccount in Mailspring's onboarding-helpers.ts, so that adding
    # the account there by hand finds this one.
    text = address + json.dumps(who, separators=(",", ":"), ensure_ascii=False)
    number = hashlib.sha256(text.encode()).hexdigest()[:8]
    part["accounts"] = (part.get("accounts") or []) + [
        {
            "id": number,
            "metadata": [],
            "name": account["name"],
            "provider": "imap",
            "emailAddress": address,
            "label": address,
            "aliases": [],
            "color": "",
            "autoaddress": {"type": "bcc", "value": ""},
            "syncState": "ok",
            "authedAt": time.time(),
            "__cls": "Account",
            "settings": (
                who
                | {
                    "imap_port": receive["port"],
                    "imap_security": SPELLED[receive["tls"]],
                    "imap_allow_insecure_ssl": False,
                    "smtp_port": send["port"],
                    "smtp_security": SPELLED[send["tls"]],
                    "smtp_allow_insecure_ssl": False,
                    "container_folder": "",
                }
            ),
        }
    ]
    part["accountsVersion"] = (part.get("accountsVersion") or 0) + 1
    part["credentials"] = _lock(
        keys | {f"{address}-imap": password, f"{address}-smtp": out_password}
    )
    back_up((MAILSPRING,))
    mail_accounts.replace_file(config_path(MAILSPRING), json.dumps(settings, indent=2))


# --- Geary -------------------------------------------------------------------


def _geary():
    result = []
    for path in sorted(glob.glob(config_path("geary/account_*/geary.ini"))):
        ini = configparser.RawConfigParser(delimiters="=", strict=False)
        ini.read(path, encoding="utf-8")
        receive, send = (
            {
                "host": ini.get(way, "host", fallback=""),
                "port": ini.getint(way, "port", fallback=0),
                "tls": GEARY_TLS.get(ini.get(way, "transport_security", fallback="")),
                "user": _unescape(ini.get(way, "login", fallback="")),
            }
            for way in ("Incoming", "Outgoing")
        )
        # shortcut: Gmail and Outlook accounts name no server here, add their usual ones
        # if someone has such an account in Geary
        if not receive["host"] or not send["host"]:
            continue
        shared = ini.get("Outgoing", "credentials", fallback="") == "use-incoming"
        if shared:
            send["user"] = receive["user"]
        senders = ini.get("Account", "sender_mailboxes", fallback="")
        first = re.match(r"(?:\\.|[^;\\])*", senders)[0]
        name, address = parseaddr(_unescape(first))
        result.append(
            {
                "from": "Geary",
                "id": os.path.basename(os.path.dirname(path)),
                "name": str(make_header(decode_header(name))),
                "address": address,
                "user": receive.pop("user"),
                "in": receive,
                "out": send,
                "browser": False,
                "shared": shared,
            }
        )
    return result


def _unescape(text):
    """Read a text the way GLib spells it in settings files."""
    spaces = {"s": " ", "n": "\n", "t": "\t", "r": "\r"}
    return re.sub(r"\\(.)", lambda found: spaces.get(found[1], found[1]), text)


def _keyring(action, protocol, host, user, password=None):
    """Look up or store a password where Geary keeps it, in the GNOME keyring."""
    label = ["--label", f"Geary {protocol} password"] if action == "store" else []
    place = ["xdg:schema", "org.gnome.Geary", "proto", protocol, "host", host]
    try:
        done = subprocess.run(
            ["secret-tool", action, *label, *place, "login", user],
            input=password,
            capture_output=True,
            text=True,
            timeout=300,  # the keyring may ask the user to unlock it
        )
    except (OSError, subprocess.TimeoutExpired):
        raise AccountError("The GNOME keyring does not answer.") from None
    if done.returncode and (action == "store" or done.stderr):
        raise AccountError("The GNOME keyring is locked. Unlock it and try again.")
    return done.stdout


def _geary_passwords(account):
    receive = _keyring("lookup", "IMAP", account["in"]["host"], account["user"])
    if account["shared"]:
        return receive, receive
    send = account["out"]
    return receive, _keyring("lookup", "SMTP", send["host"], send["user"])


def _add_to_geary(account, password, out_password):
    mail_accounts.check(account, password, out_password)
    require_closed("geary")
    if any(_same(account, other) for other in _geary()):
        raise AccountError("This account is already in Geary.")
    number = 1
    while any(
        os.path.exists(folder(f"geary/account_{number:02}"))
        for folder in (config_path, data_path)
    ):
        number += 1
    receive, send, user = account["in"], account["out"], account["user"]
    out_user = send["user"] or user
    shared = (out_user, out_password) == (user, password)
    spelled = {tls: name for name, tls in GEARY_TLS.items()}
    sender = formataddr((account["name"], account["address"])).replace("\\", "\\\\")
    ini = configparser.RawConfigParser()
    ini["Metadata"] = {"version": 1, "status": "enabled"}
    ini["Account"] = {
        "ordinal": number,
        "sender_mailboxes": sender.replace(";", "\\;") + ";",
        "service_provider": "other",
    }
    for way, server, login, credentials in (
        ("Incoming", receive, user, "custom"),
        ("Outgoing", send, out_user, "use-incoming" if shared else "custom"),
    ):
        ini[way] = {
            "login": login.replace("\\", "\\\\"),
            "remember_password": "true",
            "host": server["host"],
            "port": server["port"],
            "transport_security": spelled[server["tls"]],
            "credentials": credentials,
        }
    text = io.StringIO()
    ini.write(text, space_around_delimiters=False)
    entries = [("IMAP", receive["host"], user, password)]
    if not shared:
        entries.append(("SMTP", send["host"], out_user, out_password))
    for entry in entries:
        _keyring("store", *entry)
    path = config_path(f"geary/account_{number:02}/geary.ini")
    os.makedirs(os.path.dirname(path), mode=0o700)
    mail_accounts.replace_file(path, text.getvalue())


# --- all of them -------------------------------------------------------------


def _kmail():
    result = []
    for account in mail_accounts.list_accounts():
        user = account["user"]
        way = mail_accounts.imap_setting(account["id"], "authentication")
        address = user if "@" in user else account["address"]
        result.append(
            account
            | {
                "from": "KMail",
                "browser": way == XOAUTH2,
                "name": account["person"],
                "address": address,
            }
        )
    return result


def installed():
    return [target for target in TARGETS if shutil.which(target)]


def is_open(target):
    if target == "kmail":
        return mail_accounts.is_open()
    if target == "geary":
        return on_bus(("org.gnome.Geary",))
    try:  # Chromium's mark for a running program: a link to "<computer>-<process>"
        process = os.readlink(config_path("Mailspring/SingletonLock")).rsplit("-", 1)[1]
        with open(f"/proc/{process}/comm", encoding="utf-8") as file:
            return "mailspring" in file.read()
    except (OSError, IndexError):
        return False


def require_closed(target):
    if is_open(target):
        raise AccountError(f"{TARGETS[target]} is open. Quit it and try again.")


def _same(one, other):
    if one["address"].lower() == other["address"].lower():
        return True
    return (one["in"]["host"], one["user"]) == (other["in"]["host"], other["user"])


def load(target):
    """(accounts this program already has, accounts only other programs have)"""
    readers = {"kmail": _kmail, "mailspring": _mailspring, "geary": _geary}
    there, others = readers[target](), []
    for read in (_thunderbird, *readers.values()):
        for account in read():
            if not any(_same(account, known) for known in there + others):
                others.append(account)
    return there, others


def _passwords(account):
    """Read what the program has stored for receiving and sending.

    The texts are empty if there is nothing.
    """
    if account["from"] == "Thunderbird":
        return _thunderbird_passwords(account)
    if account["from"] == "Geary":
        return _geary_passwords(account)
    if account["from"] == "Mailspring":
        keys = _unlock(_settings())
        return tuple(
            keys.get(f"{account['address']}-{way}") or "" for way in ("imap", "smtp")
        )
    return tuple(
        read_password(entry)
        for entry in mail_accounts.wallet_entries(account["id"], account["out"]["id"])
    )


def take(target, account, password=""):
    """Take an account over with its stored password, or with this one.

    Both servers have to accept it first. In KMail it stays offline, see take_all().
    """
    require_closed(target)
    if not account["out"]:
        raise AccountError(
            f"{account['from']} has no server for sending for this account. Create it"
            " under Accounts, Add, Email instead."
        )
    if account["browser"] and not password:
        raise AccountError(
            f"{account['from']} signs in to this account through the browser, and that"
            " sign-in is only valid there. Some providers, such as Google, allow an"
            " app password instead. Create one in your account at the provider and"
            " enter it here."
        )
    receive, send = (password, password) if password else _passwords(account)
    if not receive and not send:
        raise AccountError(
            f"{account['from']} has not saved a password for this account. Enter it"
            " here."
        )
    receive, send = receive or send, send or receive
    if target == "kmail":
        return mail_accounts.create(
            account["name"], account["address"], receive, account, send, at_once=False
        )
    add = {"mailspring": _add_to_mailspring, "geary": _add_to_geary}[target]
    add(account, receive, send)


def take_all(target, jobs, cancel, progress):
    """Take over [(account, typed password or "")].

    A problem with one does not stop the others. Returns the failed ones as
    [(account, why)].
    """
    failed, new = [], []
    try:
        for number, (account, password) in enumerate(jobs, 1):
            if cancel.is_set():
                break
            progress(number, account["address"])
            try:
                new.append(take(target, account, password))
            except AccountError as error:
                failed.append((account, str(error)))
    finally:
        # Only now: creating an account while another one gets its mail can crash
        # Akonadi.
        for account in filter(None, new):
            with suppress(AccountError):
                mail_accounts.fetch(account)
    return failed

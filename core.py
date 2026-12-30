"""Core of the Account Center: Nextcloud login, KWallet and Akonadi.

No user interface.
"""

import base64
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import closing

from PyQt6.QtCore import QMetaType, QSettings
from PyQt6.QtDBus import QDBus, QDBusArgument, QDBusConnection, QDBusMessage

APP = "Account Center"
DAV_TYPE = "akonadi_davgroupware_resource"
MANAGER = (
    "org.freedesktop.Akonadi.Control",
    "/AgentManager",
    "org.freedesktop.Akonadi.AgentManager",
)
WALLET = ("org.kde.kwalletd6", "/modules/kwalletd6", "org.kde.KWallet")
IDLE, RUNNING = 0, 1


class AccountError(Exception):
    """Message is shown to the user as it is, so it never contains a password."""


# --- Nextcloud ---------------------------------------------------------------


def clean_url(text):
    """Turn what the user typed into the base address.

    Only https is accepted, except on this computer.
    """
    text = text.strip()
    parts = urllib.parse.urlsplit(text if "://" in text else "https://" + text)
    try:
        host, port = parts.hostname, parts.port
    except ValueError:
        host = None
    local = host in ("localhost", "127.0.0.1")
    if not host or not (parts.scheme == "https" or (parts.scheme == "http" and local)):
        raise AccountError(
            "Please enter the address of your Nextcloud with https, for example"
            " cloud.example.org."
        )
    path = re.split(
        r"/(?:index\.php|remote\.php|apps|login|settings)(?:/|$)", parts.path + "/"
    )[0].rstrip("/")
    return f"{parts.scheme}://{host}{f':{port}' if port else ''}{path}"


def http_request(method, url, data=None, headers=None, login=None, seconds=20):
    headers = {"User-Agent": APP, **(headers or {})}
    if login:
        headers["Authorization"] = (
            "Basic " + base64.b64encode(":".join(login).encode()).decode()
        )
    request = urllib.request.Request(url, data, headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=seconds) as reply:
            return reply.read()
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise AccountError(
            f"The server cannot be reached: {getattr(error, 'reason', error)}"
        ) from None


def login_start(server):
    """Start Nextcloud's Login Flow v2.

    Returns (page to open in the browser, poll address, token).
    """
    try:
        reply = json.loads(http_request("POST", server + "/index.php/login/v2", b""))
        page, poll = reply["login"], reply["poll"]
        clean_url(page)
        clean_url(poll["endpoint"])
        return page, poll["endpoint"], poll["token"]
    except (urllib.error.HTTPError, ValueError, KeyError, TypeError):
        raise AccountError("There is no Nextcloud at this address.") from None


def login_wait(endpoint, token, cancel, seconds=1200):
    """Wait for the confirmation in the browser.

    Returns (server, user, password) or None if cancelled.
    """
    end = time.monotonic() + seconds
    body = urllib.parse.urlencode({"token": token}).encode()
    while time.monotonic() < end:
        if cancel.wait(2):
            return None
        try:
            reply = json.loads(http_request("POST", endpoint, body))
            return clean_url(reply["server"]), reply["loginName"], reply["appPassword"]
        except urllib.error.HTTPError as error:
            if error.code != 404:  # 404 means: not confirmed yet
                raise AccountError(
                    f"The server rejected the sign-in (error {error.code})."
                ) from None
        except (ValueError, KeyError, TypeError):
            raise AccountError("The reply from Nextcloud could not be read.") from None
    raise AccountError("The sign-in was not confirmed in time.")


def revoke(server, user, password):
    """Delete the app password on the server. Returns False if that did not work."""
    try:
        http_request(
            "DELETE",
            server + "/ocs/v2.php/core/apppassword",
            headers={"OCS-APIRequest": "true"},
            login=(user, password),
        )
        return True
    except (AccountError, urllib.error.HTTPError):
        return False


NS = {
    "d": "DAV:",
    "c": "urn:ietf:params:xml:ns:caldav",
    "a": "urn:ietf:params:xml:ns:carddav",
}
KINDS = {
    "CalDav": ("c:calendar-home-set", "c:calendar"),
    "CardDav": ("a:addressbook-home-set", "a:addressbook"),
}


def discover(server, user, password):
    """Count calendars and address books on the server, the way KDE looks for them."""
    parts = urllib.parse.urlsplit(server)

    def propfind(path, depth, props):
        body = (
            f'<d:propfind xmlns:d="{NS["d"]}" xmlns:c="{NS["c"]}"'
            f' xmlns:a="{NS["a"]}"><d:prop>'
            + "".join(f"<{p}/>" for p in props)
            + "</d:prop></d:propfind>"
        ).encode()
        # Only the path of an answer is used, so the password never goes to another
        # host.
        url = f"{parts.scheme}://{parts.netloc}{path}"
        return ET.fromstring(
            http_request(
                "PROPFIND",
                url,
                body,
                {"Depth": depth, "Content-Type": "application/xml"},
                (user, password),
            )
        )

    def href(tree, prop):
        found = tree.find(f".//{prop}/d:href", NS)
        return (
            urllib.parse.urlsplit(found.text).path
            if found is not None and found.text
            else None
        )

    try:
        principal = href(
            propfind(
                parts.path + "/remote.php/dav/", "0", ["d:current-user-principal"]
            ),
            "d:current-user-principal",
        )
        if not principal:
            raise AccountError(
                "Nextcloud does not name a user for calendars and contacts."
            )
        homes = propfind(principal, "0", [home for home, _ in KINDS.values()])
        found = {}
        for kind, (home, marker) in KINDS.items():
            path = href(homes, home)
            tree = propfind(path, "1", ["d:resourcetype"]) if path else None
            found[kind] = (
                len(tree.findall(f".//d:resourcetype/{marker}", NS)) if path else 0
            )
        return found
    except urllib.error.HTTPError as error:
        raise AccountError(
            f"Calendars and contacts cannot be read (error {error.code})."
        ) from None
    except ET.ParseError:
        raise AccountError("The reply from Nextcloud could not be read.") from None


# --- D-Bus, KWallet ----------------------------------------------------------


def call(target, method, *args, seconds=30):
    message = QDBusMessage.createMethodCall(*target, method)
    message.setArguments(list(args))
    reply = QDBusConnection.sessionBus().call(
        message, QDBus.CallMode.Block, seconds * 1000
    )
    if reply.type() == QDBusMessage.MessageType.ErrorMessage:
        raise AccountError(
            f"A KDE service does not answer ({method}): {reply.errorMessage()}"
        )
    return (reply.arguments() or [None])[0]


def open_wallet():
    name, no_window = call(WALLET, "networkWallet"), QDBusArgument(
        0, QMetaType.Type.LongLong.value
    )
    # Long timeout: KWallet may ask the user to unlock it.
    handle = call(WALLET, "open", name, no_window, APP, seconds=300)
    if handle < 0:
        raise AccountError("KWallet is locked. Unlock it and try again.")
    return handle


def _wallet_entry(account):
    return "Passwords", f"{account},$default$"  # folder and key the DAV resource reads


def save_password(entry, password):
    handle, (folder, key) = open_wallet(), entry
    if not call(WALLET, "hasFolder", handle, folder, APP):
        call(WALLET, "createFolder", handle, folder, APP)
    if call(WALLET, "writePassword", handle, folder, key, password, APP) != 0:
        raise AccountError("The password could not be saved in KWallet.")


def read_password(entry):
    return call(WALLET, "readPassword", open_wallet(), *entry, APP)


def forget_password(entry):
    call(WALLET, "removeEntry", open_wallet(), *entry, APP)


def _delete(account):
    """Remove the account from Akonadi, KWallet and our own list.

    KDE itself leaves the password behind in KWallet.
    """
    call(MANAGER, "removeAgentInstance", account)
    own_accounts().remove(account)
    forget_password(_wallet_entry(account))


# --- Akonadi -----------------------------------------------------------------


def own_accounts():
    """Accounts created by this tool; only these are ever changed."""
    return QSettings("account-center", "accounts")


def data_path(*parts):
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, *parts)


def _database():
    return data_path("akonadi", "akonadi.db")


def _busy():
    """Is an account working, or has something been written to the database just now?"""
    files = filter(os.path.exists, (_database(), _database() + "-wal"))
    written = max(map(os.path.getmtime, files), default=0)
    # An account can also hang and claim to be working for ever.
    if time.time() - written > 15:
        return False
    return time.time() - written < 2 or any(
        call(MANAGER, "agentInstanceStatus", account) == RUNNING
        for account in call(MANAGER, "agentInstances")
    )


def query(sql, *args):
    """Read from Akonadi's database; it is never written to."""
    # shortcut: reads Akonadi's SQLite file, needs another way if Akonadi is moved to
    # MySQL or PostgreSQL
    try:
        with closing(
            sqlite3.connect(
                f"file:{urllib.parse.quote(_database())}?mode=ro", uri=True, timeout=5
            )
        ) as db:
            return db.execute(sql, args).fetchall()
    except sqlite3.Error as error:
        raise AccountError(f"Akonadi's data cannot be read: {error}") from None


def contents(account):
    """Count what has arrived in Akonadi.

    That is calendars, address books and mail folders, each with their entries.
    """
    rows = query(
        """
        SELECT group_concat(m.name),
               (SELECT count(*) FROM PimItemTable p WHERE p.collectionId = c.id)
        FROM CollectionTable c
        JOIN ResourceTable r ON r.id = c.resourceId
        JOIN CollectionMimeTypeRelation x ON x.Collection_id = c.id
        JOIN MimeTypeTable m ON m.id = x.MimeType_id
        WHERE r.name = ? AND c.parentId IS NOT NULL
        GROUP BY c.id
        """,
        account,
    )
    types = {
        "CalDav": "akonadi.calendar",
        "CardDav": "text/directory",
        "Mail": "message/rfc822",
    }
    result = {}
    for kind, mime in types.items():
        found = [n for mimes, n in rows if mime in mimes]
        result |= {kind: len(found), f"{kind}Entries": sum(found)}
    return result


def list_accounts():
    own = own_accounts()
    result = []
    for account in call(MANAGER, "agentInstances"):
        if call(MANAGER, "agentInstanceType", account) != DAV_TYPE:
            continue
        server = own.value(f"{account}/server")
        if not server:
            urls = _setting(account, "remoteUrls") or []
            server = clean_url(urls[0].split("|")[-1]) if urls else ""
        result.append(
            {
                "id": account,
                "name": call(MANAGER, "agentInstanceName", account),
                "service": "Nextcloud",
                "own": own.contains(f"{account}/server"),
                "server": server,
                "online": call(MANAGER, "agentInstanceOnline", account),
                **contents(account),
            }
        )
    return result


def new_account(kind):
    """Create an empty account.

    Akonadi's server crashes and loses it if something else is being written. So wait
    for a quiet moment and look afterwards.
    """
    for _ in range(2):  # the server is back a few seconds after a crash
        end = time.monotonic() + 120
        while _busy():
            if time.monotonic() > end:
                raise AccountError(
                    "Akonadi is fetching a lot of data right now. Wait until it has"
                    " finished and try again."
                )
            time.sleep(0.5)
        account = call(MANAGER, "createAgentInstance", kind)
        end = time.monotonic() + 10
        while account and time.monotonic() < end:
            if query("SELECT 1 FROM ResourceTable WHERE name = ?", account):
                return account
            time.sleep(0.2)
        if account:
            call(MANAGER, "removeAgentInstance", account)
    raise AccountError(
        "Akonadi could not create the account. Wait a moment and try again."
    )


def wait_until_running(account, instead_of=None, kind="Resource"):
    """Wait until the account's process is there (a new one, if instead_of is given).

    Returns its bus address.
    """
    bus, end = QDBusConnection.sessionBus().interface(), time.monotonic() + 30
    while time.monotonic() < end:
        owner = bus.serviceOwner(f"org.freedesktop.Akonadi.{kind}.{account}")
        if owner.isValid() and owner.value() != instead_of:
            return owner.value()
        time.sleep(0.2)
    raise AccountError("The account did not start.")


def restart(account, kind="Resource"):
    """A running account keeps its old password and settings until it restarts."""
    before = wait_until_running(account, kind=kind)
    call(MANAGER, "restartAgentInstance", account)
    wait_until_running(account, before, kind)


def _setting(account, method, *args):
    return call(
        (
            wait_until_running(account),
            "/Settings",
            "org.kde.Akonadi.davGroupware.Settings",
        ),
        method,
        *args,
    )


def _configure(account, server, user, password, kinds, name):
    save_password(_wallet_entry(account), password)
    urls = [f"$default$|{kind}|{server}/remote.php/dav/" for kind in kinds]
    _setting(account, "setDisplayName", name)
    _setting(account, "setDefaultUsername", user)
    _setting(
        account, "setRemoteUrls", QDBusArgument(urls, QMetaType.Type.QStringList.value)
    )
    # KDE's default would leave out events older than three months.
    _setting(account, "setLimitSyncRange", False)
    _setting(account, "setSettingsVersion", 3)
    _setting(account, "save")
    call(MANAGER, "setAgentInstanceName", account, name)
    restart(account)
    call(MANAGER, "agentInstanceSynchronize", account)


def create(server, user, password, kinds):
    """Create the account in Akonadi and return its id.

    Leaves nothing behind if that fails.
    """
    names = [
        call(MANAGER, "agentInstanceName", a) for a in call(MANAGER, "agentInstances")
    ]
    name = (
        "Nextcloud"
        if "Nextcloud" not in names
        else f"Nextcloud ({urllib.parse.urlsplit(server).hostname})"
    )
    account = new_account(DAV_TYPE)
    own = own_accounts()
    own.setValue(f"{account}/server", server)
    own.setValue(f"{account}/user", user)
    own.sync()
    try:
        _configure(account, server, user, password, kinds, name)
    except AccountError:
        _delete(account)
        raise
    return account


def require_own(account):
    if not own_accounts().contains(f"{account}/server"):
        raise AccountError("This account was not created here and stays unchanged.")


def renew(account, server, user, password, kinds):
    """Sign in again: replace the password of an own account and revoke the old one."""
    require_own(account)
    own = own_accounts()
    old = (
        own.value(f"{account}/server"),
        own.value(f"{account}/user"),
        read_password(_wallet_entry(account)),
    )
    _configure(
        account,
        server,
        user,
        password,
        kinds,
        call(MANAGER, "agentInstanceName", account),
    )
    own.setValue(f"{account}/server", server)
    own.setValue(f"{account}/user", user)
    if old[2] and old[2] != password:
        revoke(*old)
    return account


def synchronize(account):
    require_own(account)
    call(MANAGER, "agentInstanceSynchronize", account)


def wait_for_data(account, expected, seconds=120):
    """Wait until everything expected has arrived and the account is idle.

    Returns the contents either way.
    """
    end, quiet = time.monotonic() + seconds, 0
    while True:
        now = contents(account)
        done = all(now[kind] >= count for kind, count in expected.items())
        done = done and call(MANAGER, "agentInstanceStatus", account) == IDLE
        quiet = quiet + 1 if done else 0
        if quiet == 3 or time.monotonic() > end:
            return now
        time.sleep(1)


def remove(account):
    """Remove an own account here and its access on the server.

    Returns False if the server part failed.
    """
    require_own(account)
    own = own_accounts()
    access = (
        own.value(f"{account}/server"),
        own.value(f"{account}/user"),
        read_password(_wallet_entry(account)),
    )
    _delete(account)
    return bool(access[2]) and revoke(*access)

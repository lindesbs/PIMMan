"""Email accounts: find the servers, check the sign-in, set everything up in KDE.

That is receiving with IMAP, sending and the sender. No user interface.
"""

import base64
import http.client
import imaplib
import os
import random
import re
import smtplib
import ssl
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

from PyQt6.QtCore import QEventLoop, QTimer
from PyQt6.QtDBus import QDBusConnection, QDBusMessage
from PyQt6.QtNetwork import QDnsLookup

from core import (
    IDLE,
    MANAGER,
    AccountError,
    call,
    forget_password,
    http_request,
    new_account,
    own_accounts,
    query,
    require_own,
    restart,
    save_password,
    wait_until_running,
)
from programs import back_up, config_path, on_bus, run_config_tool

IMAP_TYPE = "akonadi_imap_resource"
SERVICES = (
    "org.kde.kmail",
    "org.kde.kontact",
    "kde.org.merkuro.mail",
    "org.kde.merkuro.mail",
)
IDENTITIES, TRANSPORTS = "emailidentities", "mailtransports"
ENCRYPTION = {"SSL": "SSL/TLS", "STARTTLS": "STARTTLS"}
# The same choice as mailtransports spells it.
SMTP_ENCRYPTION = {"SSL": "SSL", "STARTTLS": "TLS", "None": "None"}
PLAIN, CLEAR = 1, 7  # MailTransport's authentication types, used by the IMAP account

# A server is {"host", "port", "tls"}; "servers" is {"in": server, "out": server,
# "user": name}. "out" can have a "user" of its own.


# --- finding the servers -----------------------------------------------------


def split_address(address):
    """(part before the @, domain as it is used in the network)"""
    match = re.fullmatch(r"([^@\s]+)@([^@\s]+\.[^@\s.]+)", address)
    try:
        return match[1], match[2].lower().encode("idna").decode()
    except (TypeError, UnicodeError):
        raise AccountError(
            "Please enter a complete email address, for example anna@example.org."
        ) from None


def _published(url, address):
    """Read the settings a provider publishes for mail programs, or return None.

    They are in Mozilla's autoconfig format.
    """
    try:
        tree = ET.fromstring(http_request("GET", url, seconds=8))
    except (
        AccountError,
        OSError,
        ValueError,
        ET.ParseError,
        http.client.HTTPException,
    ):
        return None
    found = {}
    for way, path in (
        ("in", ".//incomingServer[@type='imap']"),
        ("out", ".//outgoingServer[@type='smtp']"),
    ):
        for server in tree.findall(path):
            host, port, tls = (
                server.findtext(part, "").strip()
                for part in ("hostname", "port", "socketType")
            )
            if way not in found and tls in ENCRYPTION and port.isdigit():
                found[way] = {"host": host, "port": int(port), "tls": tls}
                # shortcut: one user name for both servers, split it if a provider needs
                # two.
                if way == "in":
                    found["user"] = (
                        server.findtext("username", "").strip() or "%EMAILADDRESS%"
                    )
    if not {"in", "out"} <= set(found):
        return None
    name, domain = address.split("@")
    for mark, value in (
        ("%EMAILADDRESS%", address),
        ("%EMAILLOCALPART%", name),
        ("%EMAILDOMAIN%", domain),
    ):
        found["user"] = found["user"].replace(mark, value)
    return found


def _dns(kind, name):
    lookup, loop = QDnsLookup(kind, name), QEventLoop()
    lookup.finished.connect(loop.quit)
    QTimer.singleShot(5000, loop.quit)
    lookup.lookup()
    loop.exec()
    return lookup


def _service(name):
    """Host and port a domain announces in DNS (RFC 6186), or None."""
    records = [
        r
        for r in _dns(QDnsLookup.Type.SRV, name).serviceRecords()
        if r.target().strip(".")
    ]
    return (records[0].target().rstrip("."), records[0].port()) if records else None


def _first_answering(way, places):
    """The first of these servers that answers with a valid certificate.

    Nobody signs in here.
    """

    def answers(place):
        try:
            _close(_open(way, place, 6))
            return True
        except AccountError:
            return False

    places = [{"host": host, "port": port, "tls": tls} for host, port, tls in places]
    with ThreadPoolExecutor(8) as pool:
        return next(
            (place for place, good in zip(places, pool.map(answers, places)) if good),
            None,
        )


def discover(address):
    """Look up the servers for an address.

    What was not found is None. Only the domain is sent, never the whole address.
    """
    _, domain = split_address(address)
    mail_hosts = [
        r.exchange().rstrip(".")
        for r in _dns(QDnsLookup.Type.MX, domain).mailExchangeRecords()
    ][:2]
    database = "https://autoconfig.thunderbird.net/v1.1/"
    owners = [
        ".".join(host.split(".")[-parts:])
        for host in mail_hosts[:1]
        for parts in (2, 3)
        if host.count(".") >= parts - 1
    ]
    pages = [
        f"https://autoconfig.{domain}/mail/config-v1.1.xml",
        f"https://{domain}/.well-known/autoconfig/mail/config-v1.1.xml",
        database + domain,
        *(database + owner for owner in owners),
    ]
    with ThreadPoolExecutor(len(pages)) as pool:
        if found := next(
            filter(None, pool.map(lambda page: _published(page, address), pages)), None
        ):
            return found
    announced = {
        "in": [
            (_service(f"_imaps._tcp.{domain}"), "SSL"),
            (_service(f"_imap._tcp.{domain}"), "STARTTLS"),
        ],
        "out": [
            (_service(f"_submissions._tcp.{domain}"), "SSL"),
            (_service(f"_submission._tcp.{domain}"), "STARTTLS"),
        ],
    }
    usual = {
        "in": (("imap", "mail"), ((993, "SSL"), (143, "STARTTLS"))),
        "out": (("smtp", "mail"), ((465, "SSL"), (587, "STARTTLS"))),
    }
    found = {"user": address}
    for way, (names, doors) in usual.items():
        hosts = [f"{name}.{domain}" for name in names] + mail_hosts
        places = [(*place, tls) for place, tls in announced[way] if place]
        places += [(host, *door) for host in hosts for door in doors]
        found[way] = _first_answering(way, places)
    return found


# --- signing in, without KDE -------------------------------------------------


def _open(way, server, seconds=15):
    """Connect to a server, encrypted and with a checked certificate.

    Only a server on this computer may do without encryption.
    """
    host, port, tls = server["host"], server["port"], server["tls"]
    if tls not in ("SSL", "STARTTLS") and host not in ("localhost", "127.0.0.1"):
        raise AccountError("No password is sent without encryption.")
    context = ssl.create_default_context()
    try:
        if way == "in":
            if tls == "SSL":
                link = imaplib.IMAP4_SSL(
                    host, port, ssl_context=context, timeout=seconds
                )
            else:
                link = imaplib.IMAP4(host, port, timeout=seconds)
            if tls == "STARTTLS":
                link.starttls(context)
        else:
            me = "[127.0.0.1]"  # instead of this computer's name
            if tls == "SSL":
                link = smtplib.SMTP_SSL(
                    host, port, me, timeout=seconds, context=context
                )
            else:
                link = smtplib.SMTP(host, port, me, timeout=seconds)
            if tls == "STARTTLS":
                link.starttls(context=context)
            link.ehlo()
        return link
    except ssl.SSLCertVerificationError:
        raise AccountError(
            f"The certificate of {host} is not valid for this name. Check the server"
            " name."
        ) from None
    except (OSError, ValueError, imaplib.IMAP4.error, smtplib.SMTPException):
        raise AccountError(
            f"{host} does not answer as expected on port {port}. Check server, port and"
            " encryption."
        ) from None


def _close(link):
    with suppress(Exception):
        if isinstance(link, imaplib.IMAP4):
            link.logout()
        else:
            link.quit()


def _coded(text):
    return base64.b64encode(text.encode()).decode()


def check(servers, password, out_password=None):
    """Sign in to both servers, nothing is stored.

    Returns how KDE has to sign in: (IMAP type, SMTP type).
    """
    user = servers["user"]
    rejected = (
        "{} rejected the user name or password. Some providers require a separate app"
        " password for mail programs. You create it in your provider's settings."
    )
    link = _open("in", servers["in"])
    try:
        receive = PLAIN if "AUTH=PLAIN" in link.capabilities else CLEAR
        if receive == PLAIN:
            link.authenticate("PLAIN", lambda _: f"\0{user}\0{password}".encode())
        else:
            link.login(user, password)
    except (OSError, ValueError, imaplib.IMAP4.error):
        raise AccountError(rejected.format(servers["in"]["host"])) from None
    finally:
        _close(link)
    link, host = _open("out", servers["out"]), servers["out"]["host"]
    user, password = servers["out"].get("user") or user, out_password or password
    try:
        offered = link.esmtp_features.get("auth", "").upper().split()
        send = next((way for way in ("PLAIN", "LOGIN") if way in offered), None)
        if not send:
            raise AccountError(
                f"{host} does not offer signing in with a password on this port."
            )
        # Done by hand: smtplib cannot send passwords with umlauts.
        if send == "PLAIN":
            steps = ["AUTH PLAIN " + _coded(f"\0{user}\0{password}")]
        else:
            steps = ["AUTH LOGIN", _coded(user), _coded(password)]
        if [link.docmd(step)[0] for step in steps][-1] != 235:
            raise AccountError(rejected.format(host))
    except (OSError, smtplib.SMTPException):
        raise AccountError(rejected.format(host)) from None
    finally:
        _close(link)
    return receive, send


# --- KDE's settings ----------------------------------------------------------


def imap_setting(account, method, *args):
    return call(
        (wait_until_running(account), "/Settings", "org.kde.Akonadi.Imap.Settings"),
        method,
        *args,
    )


def _groups(file, prefix):
    """The rest of all group names that begin with this prefix."""
    try:
        with open(config_path(file), encoding="utf-8") as text:
            return re.findall(rf"^\[{re.escape(prefix)}(\d+)\]$", text.read(), re.M)
    except FileNotFoundError:
        return []


def read_setting(file, group, key):
    return run_config_tool("kreadconfig6", (file, group, key, ""))


def write_settings(file, group, **values):
    for key, value in values.items():
        run_config_tool(
            "kwriteconfig6", (file, group, key.replace("_", " "), ""), "--", str(value)
        )


def replace_file(path, text):
    """Write a settings file in one go, readable for this user only."""

    def private(name, flags):
        return os.open(name, flags, 0o600)

    with open(path + ".new", "w", encoding="utf-8", opener=private) as file:
        file.write(text)
    os.replace(path + ".new", path)


def _remove_group(file, group):
    """Delete a whole group; kwriteconfig6 can only delete single keys."""
    path = config_path(file)
    with open(path, encoding="utf-8") as text:
        old = text.read()
    replace_file(
        path, re.sub(rf"^\[{re.escape(group)}\]\n(?:(?!\[).*\n?)*", "", old, flags=re.M)
    )


def _identity(uoid):
    """The group of the sender with this number, or None."""
    for number in _groups(IDENTITIES, "Identity #"):
        if read_setting(IDENTITIES, f"Identity #{number}", "uoid") == str(uoid):
            return f"Identity #{number}"
    return None


def _announce():
    """Tell KDE's mail services, which run all the time, to read the files again."""
    bus = QDBusConnection.sessionBus()
    bus.send(
        QDBusMessage.createSignal(
            "/TransportManager", "org.kde.pim.TransportManager", "changesCommitted"
        )
    )
    identities = QDBusMessage.createSignal(
        "/AccountCenter", "org.kde.pim.IdentityManager", "identitiesChanged"
    )
    identities.setArguments([""])
    bus.send(identities)


def is_open():
    return on_bus(SERVICES)


def require_closed():
    if is_open():
        raise AccountError("KMail is open. Close it and try again.")


def _default(key):
    group = _identity(read_setting(IDENTITIES, "General", "Default Identity"))
    return read_setting(IDENTITIES, group, key) if group else ""


def default_name():
    """The user's name as it stands in the default sender."""
    return _default("Name")


def new_numbers():
    """New numbers for a sender and its way of sending."""
    taken = set(_groups(TRANSPORTS, "Transport "))
    for number in _groups(IDENTITIES, "Identity #"):
        taken.add(read_setting(IDENTITIES, f"Identity #{number}", "uoid"))
    drawn = random.sample(range(1, 2**31 - 1), 50)
    return [number for number in drawn if str(number) not in taken][:2]


def add_sender(person, address, uoid, transport, **way):
    """Create a sender and its way of sending.

    The first one of each becomes the default.
    """
    back_up((IDENTITIES, TRANSPORTS))
    write_settings(TRANSPORTS, f"Transport {transport}", id=transport, **way)
    if not read_setting(TRANSPORTS, "General", "default-transport"):
        write_settings(TRANSPORTS, "General", **{"default-transport": transport})
    numbers = _groups(IDENTITIES, "Identity #")
    titles = {read_setting(IDENTITIES, f"Identity #{n}", "Identity") for n in numbers}
    title = next(
        t
        for t in (address, *(f"{address} ({n})" for n in range(2, 100)))
        if t not in titles
    )
    number = max(map(int, numbers), default=-1) + 1
    write_settings(
        IDENTITIES,
        f"Identity #{number}",
        Identity=title,
        Name=person,
        Email_Address=address,
        Transport=transport,
        uoid=uoid,
    )
    # KDE itself creates a default sender without an address.
    if not _default("Email Address"):
        write_settings(IDENTITIES, "General", Default_Identity=uoid)
    _announce()


def remove_sender(uoid, transport):
    back_up((IDENTITIES, TRANSPORTS))
    places = (
        (IDENTITIES, _identity(uoid), "Default Identity", uoid),
        (TRANSPORTS, f"Transport {transport}", "default-transport", transport),
    )
    for file, group, default, number in places:
        if group and os.path.exists(config_path(file)):
            _remove_group(file, group)
            # KDE then takes the first one that is left.
            if read_setting(file, "General", default) == str(number):
                run_config_tool(
                    "kwriteconfig6", (file, "General", default, ""), "--delete", ""
                )
    _announce()


# --- accounts ----------------------------------------------------------------


def wallet_entries(account, transport):
    """Where KWallet keeps the password for receiving and for sending."""
    return ("imap", f"{account}rc"), (TRANSPORTS, str(transport))


def _sender(account):
    """The group of the sender that belongs to this account, or None."""
    if imap_setting(account, "useDefaultIdentity"):
        return _identity(read_setting(IDENTITIES, "General", "Default Identity"))
    return _identity(imap_setting(account, "accountIdentity"))


def _sending(account):
    """Return how mail of this account is sent, or None if no server is set.

    That is the server of its sender, else the default one.
    """
    group = _sender(account)
    transport = group and read_setting(IDENTITIES, group, "Transport")
    transport = transport or read_setting(TRANSPORTS, "General", "default-transport")
    if transport not in _groups(TRANSPORTS, "Transport "):
        return None

    def get(key, default):  # defaults as in KDE PIM 26.12
        return read_setting(TRANSPORTS, f"Transport {transport}", key) or default

    tls = get("encryption", "SSL")
    return {
        "host": get("host", ""),
        "port": int(get("port", "465")),
        "tls": "STARTTLS" if tls == "TLS" else tls,
        "auth": get("auth", "false") == "true",
        "smtp": get("identifier", "SMTP") == "SMTP",
        "user": get("user", ""),
        "id": transport,
    }


def problem(sending):
    """Why sending will probably fail with these settings, or an empty text."""
    if not sending:
        return "No server for sending is set."
    faults = []
    if sending["smtp"] and sending["host"] not in ("localhost", "127.0.0.1"):
        needed = {587: "STARTTLS", 465: "SSL"}.get(sending["port"], sending["tls"])
        if needed != sending["tls"]:
            chosen = ENCRYPTION.get(sending["tls"], "no encryption")
            faults.append(
                f"Port {sending['port']} needs {ENCRYPTION[needed]}, but {chosen} is"
                " set."
            )
        if not sending["auth"]:
            faults.append("Signing in to the server is turned off.")
    return " ".join(faults)


def contents(account):
    """What has arrived in Akonadi: number of folders and messages."""
    [(folders, messages)] = query(
        """
        SELECT count(DISTINCT c.id), count(p.id)
        FROM CollectionTable c
        JOIN ResourceTable r ON r.id = c.resourceId
        LEFT JOIN PimItemTable p ON p.collectionId = c.id
        WHERE r.name = ? AND c.parentId IS NOT NULL
        """,
        account,
    )
    return {"folders": folders, "messages": messages}


def _mailboxes():
    return [
        a
        for a in call(MANAGER, "agentInstances")
        if call(MANAGER, "agentInstanceType", a) == IMAP_TYPE
    ]


def list_accounts():
    result = []
    for account in _mailboxes():
        group = _sender(account)
        result.append(
            {
                "id": account,
                "name": call(MANAGER, "agentInstanceName", account),
                "person": read_setting(IDENTITIES, group, "Name") if group else "",
                "address": (
                    read_setting(IDENTITIES, group, "Email Address") if group else ""
                ),
                "own": own_accounts().contains(f"{account}/server"),
                "online": call(MANAGER, "agentInstanceOnline", account),
                "user": imap_setting(account, "userName"),
                "in": {
                    "host": imap_setting(account, "imapServer"),
                    "port": imap_setting(account, "imapPort"),
                    "tls": imap_setting(account, "safety"),
                },
                "out": _sending(account),
                **contents(account),
            }
        )
    return result


def fetch(account):
    """Connect a new account and get its mail.

    It went offline while it had no server yet.
    """
    call(MANAGER, "setAgentInstanceOnline", account, True)
    call(MANAGER, "agentInstanceSynchronize", account)


def create(name, address, password, servers, out_password=None, at_once=True):
    """Check the sign-in, then set up receiving, sending and sender.

    Returns the account's id, leaves nothing behind on failure. Without at_once the
    account stays offline until fetch().
    """
    split_address(address)
    for server in (servers["in"], servers["out"]):
        if (
            not re.fullmatch(r"[A-Za-z0-9.-]+", server["host"])
            or not 0 < server["port"] < 65536
        ):
            raise AccountError(
                "Please enter a server and a port for receiving and for sending."
            )
    wanted = servers["in"]["host"], servers["user"]
    for other in _mailboxes():
        if (
            imap_setting(other, "imapServer"),
            imap_setting(other, "userName"),
        ) == wanted:
            raise AccountError("This mailbox is already set up.")
    require_closed()
    receive, send = check(servers, password, out_password)

    account = new_account(IMAP_TYPE)
    uoid, transport = new_numbers()
    own = own_accounts()
    own.setValue(f"{account}/server", servers["in"]["host"])
    own.setValue(f"{account}/user", servers["user"])
    own.setValue(f"{account}/identity", uoid)
    own.setValue(f"{account}/transport", transport)
    own.sync()
    try:
        for entry, secret in zip(
            wallet_entries(account, transport), (password, out_password or password)
        ):
            save_password(entry, secret)
        out = servers["out"]
        add_sender(
            name,
            address,
            uoid,
            transport,
            name=f"SMTP ({address})",
            host=out["host"],
            port=out["port"],
            user=out.get("user") or servers["user"],
            auth="true",
            storepass="true",
            encryption=SMTP_ENCRYPTION[out["tls"]],
            authtype=send,
        )
        imap_setting(account, "setName", address)
        imap_setting(account, "setImapServer", servers["in"]["host"])
        imap_setting(account, "setImapPort", servers["in"]["port"])
        imap_setting(account, "setUserName", servers["user"])
        imap_setting(account, "setSafety", servers["in"]["tls"])
        imap_setting(account, "setAuthentication", receive)
        imap_setting(account, "setUseDefaultIdentity", False)
        imap_setting(account, "setAccountIdentity", uoid)
        imap_setting(account, "save")
        call(MANAGER, "setAgentInstanceName", account, address)
        call(MANAGER, "setAgentInstanceOnline", account, False)
        restart(account)
        if at_once:
            fetch(account)
    except AccountError:
        _delete(account)
        raise
    return account


def _delete(account):
    own = own_accounts()
    uoid, transport = (
        str(own.value(f"{account}/{key}")) for key in ("identity", "transport")
    )
    call(MANAGER, "removeAgentInstance", account)
    remove_sender(uoid, transport)
    for entry in wallet_entries(account, transport):
        forget_password(entry)
    own.remove(account)


def remove(account):
    """Remove an own account with its sender and its server for sending.

    The mail on the server stays.
    """
    require_own(account)
    require_closed()
    _delete(account)


def renew(account, password):
    """Replace the password of an own account, after it has been checked."""
    require_own(account)
    now = next(a for a in list_accounts() if a["id"] == account)
    if not now["out"]:
        raise AccountError(
            "The server for sending is missing. Remove the account and create it again."
        )
    # shortcut: one new password for both servers, ask for two if someone took over an
    # account with two.
    check(now, password)
    for entry in wallet_entries(account, own_accounts().value(f"{account}/transport")):
        save_password(entry, password)
    restart(account)
    if "akonadi_maildispatcher_agent" in call(MANAGER, "agentInstances"):
        # It sends the mail and remembers the old password.
        restart("akonadi_maildispatcher_agent", "Agent")
    call(MANAGER, "agentInstanceSynchronize", account)
    return account


def wait_for_data(account, seconds=90):
    """Wait until folders and the first messages are there.

    The rest arrives in the background. Returns the contents either way.
    """
    end, quiet = time.monotonic() + seconds, 0
    while True:
        now = contents(account)
        idle = now["folders"] and call(MANAGER, "agentInstanceStatus", account) == IDLE
        quiet = quiet + 1 if idle else 0  # an empty mailbox never gets messages
        if now["folders"] and now["messages"] or quiet == 5 or time.monotonic() > end:
            return now
        time.sleep(1)

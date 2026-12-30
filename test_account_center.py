"""End-to-end check: python3 test_account_center.py [part ...]

Runs a real Akonadi in throw-away folders on its own D-Bus, with stand-ins for
Nextcloud, mail servers, Google, Microsoft and KWallet. The real accounts, wallet
and settings are not touched. The parts are listed in PARTS. Without an argument all
of them run, three at a time.
"""

import atexit
import ctypes
import json
import os
import re
import resource
import shutil
import signal
import socketserver
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from base64 import b64decode, b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib
from PyQt6.QtCore import QByteArray, QDataStream, QIODevice, QTimer
from PyQt6.QtNetwork import QDnsLookup
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
)

import core
import mail_accounts
import mail_programs
import main_window
import online
import programs
from programs import CONTACT, EVENT, TODO, config_path

HERE = os.path.dirname(os.path.abspath(__file__))
USER, PASSWORD = "anna@example.org", "test-app-password"
EVENT_TEXT = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:x
BEGIN:VEVENT
UID:{0}
DTSTAMP:20200101T000000Z
DTSTART:20200101T100000Z
DTEND:20200101T110000Z
SUMMARY:Old
END:VEVENT
END:VCALENDAR
""".replace("\n", "\r\n")
CARD_TEXT = """BEGIN:VCARD
VERSION:3.0
UID:{0}
FN:Test Person
END:VCARD
""".replace("\n", "\r\n")
CAL, BOOK = (
    "/nc/remote.php/dav/calendars/anna/",
    "/nc/remote.php/dav/addressbooks/users/anna/",
)
ITEMS = {
    CAL + "personal/": ["e1.ics", "e2.ics"],
    CAL + "work/": ["e3.ics"],
    BOOK + "contacts/": ["p1.vcf"],
}


class Nextcloud(BaseHTTPRequestHandler):
    """Just enough of Nextcloud.

    Login Flow v2, app password removal, CalDAV and CardDAV reading.
    """

    confirmed, valid = False, {PASSWORD}
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def answer(self, code, text="", kind="application/xml; charset=utf-8"):
        self.send_response(code)
        if code == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="test"')
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(text.encode())))
        self.end_headers()
        self.wfile.write(text.encode())

    def allowed(self):
        self.body = self.rfile.read(
            int(self.headers.get("Content-Length") or 0)
        ).decode()
        good = {
            "Basic " + b64encode(f"{USER}:{p}".encode()).decode() for p in self.valid
        }
        if self.headers.get("Authorization") in good:
            return True
        self.answer(401)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        base = f"http://127.0.0.1:{self.server.server_port}/nc"
        if self.path == "/nc/index.php/login/v2":
            self.answer(
                200,
                json.dumps(
                    {
                        "login": base + "/login/v2/flow/x",
                        "poll": {"endpoint": base + "/login/v2/poll", "token": "t"},
                    }
                ),
            )
        elif self.path == "/nc/login/v2/poll" and Nextcloud.confirmed:
            self.answer(
                200,
                json.dumps(
                    {"server": base, "loginName": USER, "appPassword": PASSWORD}
                ),
            )
        else:
            self.answer(404, "[]")

    def do_DELETE(self):
        if self.allowed():
            coded = self.headers["Authorization"].split()[1]
            password = b64decode(coded).decode().split(":", 1)[1]
            Nextcloud.valid = Nextcloud.valid - {password}
            self.answer(200, "{}")

    def multistatus(self, parts):
        rows = "".join(
            f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{props}</d:prop>"
            "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
            for href, props in parts
        )
        self.answer(
            207,
            '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"'
            ' xmlns:c="urn:ietf:params:xml:ns:caldav"'
            ' xmlns:a="urn:ietf:params:xml:ns:carddav"'
            f' xmlns:s="http://calendarserver.org/ns/">{rows}</d:multistatus>',
        )

    def do_PROPFIND(self):
        if not self.allowed():
            return
        principal = "/nc/remote.php/dav/principals/users/anna/"
        if self.path == "/nc/remote.php/dav/":
            user = (
                f"<d:current-user-principal><d:href>{principal}</d:href>"
                "</d:current-user-principal>"
            )
            self.multistatus([(self.path, user)])
        elif self.path == principal:
            homes = (
                f"<c:calendar-home-set><d:href>{CAL}</d:href></c:calendar-home-set>"
                f"<a:addressbook-home-set><d:href>{BOOK}</d:href>"
                "</a:addressbook-home-set>"
            )
            self.multistatus([(self.path, homes)])
        elif self.path in (CAL, BOOK):
            kind = "<c:calendar/>" if self.path == CAL else "<a:addressbook/>"
            parts = [(self.path, "<d:resourcetype><d:collection/></d:resourcetype>")]
            for path in ITEMS:
                if not path.startswith(self.path):
                    continue
                props = (
                    f"<d:displayname>{path.split('/')[-2]}</d:displayname>"
                    "<s:getctag>1</s:getctag>"
                    f"<d:resourcetype><d:collection/>{kind}</d:resourcetype>"
                )
                if path == CAL + "work/":  # events only, and read-only
                    props += (
                        "<c:supported-calendar-component-set>"
                        '<c:comp name="VEVENT"/>'
                        "</c:supported-calendar-component-set>"
                        "<d:current-user-privilege-set>"
                        "<d:privilege><d:read/></d:privilege>"
                        "</d:current-user-privilege-set>"
                    )
                parts.append((path, props))
            self.multistatus(parts)
        else:
            self.multistatus(
                [
                    (self.path + n, f'<d:resourcetype/><d:getetag>"{n}"</d:getetag>')
                    for n in ITEMS.get(self.path, [])
                ]
            )

    def do_REPORT(self):
        if not self.allowed():
            return
        names = ITEMS.get(self.path, [])
        if "multiget" in self.body:
            tag, text = (
                ("c:calendar-data", EVENT_TEXT)
                if self.path.startswith(CAL)
                else ("a:address-data", CARD_TEXT)
            )
            asked = [n for n in names if re.search(re.escape(n), self.body)]
            self.multistatus(
                [
                    (
                        self.path + n,
                        f'<d:getetag>"{n}"</d:getetag><{tag}>{text.format(n)}</{tag}>',
                    )
                    for n in asked
                ]
            )
        elif "calendar-query" in self.body:
            self.multistatus(
                [
                    (self.path + n, f'<d:resourcetype/><d:getetag>"{n}"</d:getetag>')
                    for n in names
                    if "VEVENT" in self.body
                ]
            )
        else:
            self.answer(415)


MAIL_TEXT = """From: Ben <ben@example.org>
To: anna@example.org
Subject: Hello {0}
Message-ID: <{0}@example.org>
Date: Wed, 01 Jan 2020 10:00:00 +0000

Text {0}
""".replace("\n", "\r\n")
MAILS = [MAIL_TEXT.format(number) for number in (1, 2)]
MAILBOXES = {"INBOX": MAILS, "Archive": MAILS[:1], "Empty": []}
MAIL_PASSWORD = "secret-with-ä"


class MailServer(socketserver.StreamRequestHandler):
    """Just enough of IMAP and SMTP.

    It offers STARTTLS, or TLS from the start, if the server has a certificate.
    """

    password, sent, logins = MAIL_PASSWORD, [], []
    others, seen = {}, set()  # more users with their passwords; who has signed in where

    def say(self, text):
        self.wfile.write(text.encode() + b"\r\n")

    def line(self):
        return self.rfile.readline().decode().rstrip("\r\n")

    def secure(self):
        self.connection = self.request = self.server.tls.wrap_socket(
            self.connection, server_side=True
        )
        socketserver.StreamRequestHandler.setup(self)

    def allowed(self, coded):
        _, user, password = b64decode(coded).decode().split("\0")
        good = ({USER: MailServer.password} | MailServer.others).get(user) == password
        if good:
            MailServer.seen.add((self.server.way, user))
        MailServer.logins.append((self.server.way, good))
        return good

    def envelope(self, mail):
        date, subject, number = (
            re.search(rf"^{key}: (.*?)\r?$", mail, re.M)[1]
            for key in ("Date", "Subject", "Message-ID")
        )
        ben, anna = (
            '((NIL NIL "%s" "example.org"))' % name for name in ("ben", "anna")
        )
        return (
            f'"{date}"',
            f'"{subject}"',
            ben,
            ben,
            ben,
            anna,
            "NIL",
            "NIL",
            "NIL",
            f'"{number}"',
        )

    def handle(self):
        try:
            if self.server.tls and self.server.at_once:
                self.secure()
            if self.server.way == "in":
                self.imap()
            else:
                self.smtp()
        except (OSError, ValueError):  # the other side has gone
            pass

    def imap(self):
        able, box = "IMAP4rev1 AUTH=PLAIN", []
        if self.server.tls and not self.server.at_once:
            able += " STARTTLS"
        self.say(f"* OK [CAPABILITY {able}] ready")
        while text := self.line():
            tag, command, *rest = text.split(" ", 2)
            command, rest, end = command.upper(), rest[0] if rest else "", "OK done"
            if command == "UID":
                command, rest = rest.split(" ", 1)
            if command == "CAPABILITY":
                self.say(f"* CAPABILITY {able}")
            elif command == "STARTTLS":
                self.say(f"{tag} OK go")
                self.secure()
                continue
            elif command == "AUTHENTICATE":
                coded = rest.split(" ")[1:]
                if not coded:
                    self.say("+ ")
                    coded = [self.line()]
                end = "OK in" if self.allowed(coded[0]) else "NO wrong"
            elif command == "LOGIN":  # the way Mailspring and Geary sign in
                parts = re.findall(r'"((?:\\.|[^"\\])*)"|(\S+)', rest)
                parts = [re.sub(r"\\(.)", r"\1", text) or word for text, word in parts]
                coded = b64encode("\0".join(["", *parts]).encode())
                end = "OK in" if self.allowed(coded) else "NO wrong"
            elif command == "LIST":
                for name in MAILBOXES:
                    self.say(f'* LIST () "/" "{name}"')
            elif command in ("SELECT", "EXAMINE"):
                name = rest.split('"')[1] if '"' in rest else rest.split()[0]
                box = MAILBOXES.get(name, [])
                for part in (
                    f"{len(box)} EXISTS",
                    "0 RECENT",
                    r"FLAGS (\Seen \Deleted)",
                    "OK [UIDVALIDITY 1] x",
                    f"OK [UIDNEXT {len(box) + 1}] x",
                ):
                    self.say("* " + part)
                end = "OK [READ-WRITE] done"
            elif command == "SEARCH":
                self.say("* SEARCH " + " ".join(str(n + 1) for n in range(len(box))))
            elif command == "FETCH":
                asked = re.search(r"BODY(?:\.PEEK)?(\[[^]]*\])", rest)
                for number, mail in enumerate(box, 1):
                    reply = (
                        f"* {number} FETCH (UID {number} FLAGS () RFC822.SIZE"
                        f' {len(mail)} INTERNALDATE "01-Jan-2020 10:00:00 +0000"'
                    )
                    if "ENVELOPE" in rest:
                        reply += f" ENVELOPE ({' '.join(self.envelope(mail))})"
                    if asked:
                        reply += f" BODY{asked[1]} {{{len(mail)}}}\r\n{mail}"
                    self.say(reply + ")")
            elif command == "LOGOUT":
                self.say("* BYE")
            self.say(f"{tag} {end}")

    def smtp(self):
        self.say("220 ready")
        while text := self.line():
            command = text.upper().split(" ")[0].split(":")[0]
            if command == "EHLO":
                safe = self.server.at_once or isinstance(self.connection, ssl.SSLSocket)
                extra = (
                    "AUTH PLAIN LOGIN" if safe or not self.server.tls else "STARTTLS"
                )
                self.say(f"250-test\r\n250 {extra}")
            elif command == "STARTTLS":
                self.say("220 go")
                self.secure()
            elif command == "AUTH":
                coded = text.split(" ")[2:]
                if not coded:
                    self.say("334 ")
                    coded = [self.line()]
                self.say("235 in" if self.allowed(coded[0]) else "535 wrong")
            elif command == "DATA":
                self.say("354 go")
                mail = []
                while (part := self.line()) != ".":
                    mail.append(part)
                MailServer.sent.append((self.sender, "\n".join(mail)))
                self.say("250 taken")
            else:
                if command == "MAIL":
                    self.sender = re.search("<(.*?)>", text)[1]
                self.say("221 bye" if command == "QUIT" else "250 ok")


def mail_servers(tls="None", context=None):
    """Start both stand-ins; returns what the user would confirm in the window."""
    servers = {"user": USER}
    for way in ("in", "out"):
        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), MailServer)
        server.daemon_threads, server.way, server.tls, server.at_once = (
            True,
            way,
            context,
            tls == "SSL",
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers[way] = {
            "host": "localhost",
            "port": server.server_address[1],
            "tls": tls,
        }
    return servers


ONLINE = (
    "login.microsoftonline.com",
    "graph.microsoft.com",
    "accounts.google.com",
    "www.googleapis.com",
    "people.googleapis.com",
)


class Online(BaseHTTPRequestHandler):
    """Just enough of Google and Microsoft for KDE's own account types.

    It runs without a network, see main().
    """

    asked, sent, tokens = [], [], []
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def answer(self, value, code=200, kind="application/json"):
        body = value.encode() if isinstance(value, str) else json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        path = urllib.parse.unquote(self.path)
        Online.asked.append(f"POST {self.headers['Host']}{path}")
        if path.endswith("/token"):
            Online.tokens.append(dict(urllib.parse.parse_qsl(body)))
            self.answer(
                {
                    "access_token": "access",
                    "refresh_token": "lasting",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                }
            )
        elif path == "/v1.0/$batch":
            missing = {"error": {"code": "ErrorItemNotFound", "message": "x"}}
            self.answer(
                {
                    "responses": [
                        {"id": request["id"], "status": 404, "body": missing}
                        for request in json.loads(body)["requests"]
                    ]
                }
            )
        elif path == "/v1.0/me/messages":
            Online.sent.append(b64decode(body).decode())
            self.answer({"id": "draft"}, 201)
        else:
            self.answer("", 202)

    def do_GET(self):
        path, _, query = urllib.parse.unquote(self.path).partition("?")
        Online.asked.append(f"GET {self.headers['Host']}{path}")
        graph = f"https://graph.microsoft.com{path}?$deltatoken=x"
        if self.headers.get("Authorization") != "Bearer access":
            self.answer({"error": {"code": 401, "message": "x"}}, 401)
        elif path.endswith("/$value"):
            self.answer(MAILS[0], kind="text/plain")
        elif self.headers["Host"].startswith("graph"):
            calendar = {
                "id": "k",
                "name": "Calendar",
                "canEdit": True,
                "isDefaultCalendar": True,
            }
            known = {
                "/me/mailFolders/msgfolderroot": {"id": "top"},
                "/me/calendars": {"value": [calendar]},
                "/me/todo/lists": {"value": [{"id": "a", "displayName": "Tasks"}]},
            }
            first = {
                "/me/mailFolders/delta": {
                    "id": "inbox",
                    "displayName": "Inbox",
                    "parentFolderId": "top",
                    "totalItemCount": 1,
                },
                "/me/mailFolders/inbox/messages/delta": {
                    "id": "m1",
                    "subject": "Hello 1",
                    "isRead": False,
                    "receivedDateTime": "2020-01-01T10:00:00Z",
                },
            }
            path = path.removeprefix("/v1.0")
            new = [first[path]] if path in first and "deltatoken" not in query else []
            self.answer(known.get(path) or {"value": new, "@odata.deltaLink": graph})
        elif path.endswith("/calendarList"):
            self.answer(
                {
                    "kind": "calendar#calendarList",
                    "items": [
                        {
                            "kind": "calendar#calendarListEntry",
                            "id": "first",
                            "summary": "Private",
                            "accessRole": "owner",
                        },
                        {
                            "kind": "calendar#calendarListEntry",
                            "id": "second",
                            "summary": "Not ticked",
                            "accessRole": "owner",
                        },
                    ],
                }
            )
        elif path.endswith("/calendars/first/events"):
            self.answer(
                {
                    "kind": "calendar#events",
                    "items": [
                        {
                            "kind": "calendar#event",
                            "id": "t1",
                            "status": "confirmed",
                            "summary": "Event",
                            "iCalUID": "t1@google.com",
                            "start": {"dateTime": "2026-01-01T10:00:00Z"},
                            "end": {"dateTime": "2026-01-01T11:00:00Z"},
                        }
                    ],
                }
            )
        elif path.endswith("/users/@me/lists"):
            self.answer(
                {
                    "kind": "tasks#taskLists",
                    "items": [
                        {"kind": "tasks#taskList", "id": "list", "title": "Tasks"}
                    ],
                }
            )
        elif path.endswith("/contactGroups"):
            self.answer(
                {
                    "contactGroups": [
                        {
                            "resourceName": "contactGroups/myContacts",
                            "groupType": "SYSTEM_CONTACT_GROUP",
                            "name": "myContacts",
                            "formattedName": "My contacts",
                        }
                    ]
                }
            )
        else:
            self.answer({"kind": "tasks#tasks", "items": []})


def google_window():
    """Stand in for KDE's window: do what it does on OK.

    What to do is in a file; "real" opens the real one.
    """
    account, todo = sys.argv[2], open(os.path.join(os.environ["HOME"], "todo")).read()
    if todo == "real":
        os.execv(
            "/usr/bin/akonadiagentconfigdialog", ["akonadiagentconfigdialog", account]
        )
    if todo == "cancel":
        return
    data = QByteArray()
    stream = QDataStream(data, QIODevice.OpenModeFlag.WriteOnly)
    values = {
        "accessToken": "access",
        "refreshToken": "lasting",
        "scopes": "https://www.googleapis.com/auth/calendar",
    }
    stream.writeUInt32(len(values))
    for key, value in values.items():
        stream.writeQString(key)
        stream.writeQString(value)
    wallet = dbus.Interface(
        dbus.SessionBus().get_object("org.kde.kwalletd6", "/modules/kwalletd6"),
        "org.kde.KWallet",
    )
    wallet.writeEntry(
        1, "Akonadi Google", "anna@gmail.com", dbus.ByteArray(data.data()), "x"
    )
    for key, value in {
        "Account": "anna@gmail.com",
        "Calendars": "first",
        "TaskLists": "list",
    }.items():
        subprocess.run(
            [
                "kwriteconfig6",
                "--file",
                f"{account}rc",
                "--group",
                "General",
                "--key",
                key,
                value,
            ],
            check=True,
        )
    dbus.SessionBus().get_object(
        f"org.freedesktop.Akonadi.Agent.{account}", "/"
    ).reconfigure(dbus_interface="org.freedesktop.Akonadi.Agent.Control")


def fails(text, function, *args):
    try:
        function(*args)
    except core.AccountError as error:
        assert text in str(error), error
    else:
        raise AssertionError(f"did not fail with {text!r}")


def wallet_stand_in():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    face, store = "org.kde.KWallet", {}

    class Wallet(dbus.service.Object):
        networkWallet = dbus.service.method(face, "", "s")(lambda self: "test")
        isEnabled = dbus.service.method(face, "", "b")(lambda self: True)
        close = dbus.service.method(face, "ibs", "i")(lambda self, h, f, a: 0)
        open = dbus.service.method(face, "sxs", "i")(lambda self, w, i, a: 1)
        hasFolder = dbus.service.method(face, "iss", "b")(
            lambda self, h, f, a: any(k[0] == f for k in store)
        )
        createFolder = dbus.service.method(face, "iss", "b")(lambda self, h, f, a: True)
        readEntry = dbus.service.method(face, "isss", "ay")(
            lambda self, h, f, k, a: store[f, k]
        )
        hasEntry = dbus.service.method(face, "isss", "b")(
            lambda self, h, f, k, a: (f, k) in store
        )
        readPassword = dbus.service.method(face, "isss", "s")(
            lambda self, h, f, k, a: store.get((f, k), "")
        )
        removeEntry = dbus.service.method(face, "isss", "i")(
            lambda self, h, f, k, a: 0 if store.pop((f, k), None) else -1
        )

        @dbus.service.method(face, "isss", "i")
        def entryType(self, handle, folder, key, app):
            if (folder, key) not in store:
                return 0
            return 1 if isinstance(store[folder, key], str) else 2

        @dbus.service.signal(face, "ii")
        def walletAsyncOpened(self, number, handle):
            pass

        @dbus.service.method(face, "sxsb", "i")
        # The way Mailspring opens it.
        def openAsync(self, wallet, window, app, session):
            GLib.timeout_add(50, lambda: self.walletAsyncOpened(7, 1))
            return 7

        @dbus.service.method(face, "issss", "i")
        def writePassword(self, handle, folder, key, value, app):
            store[folder, key] = value
            return 0

        @dbus.service.method(face, "issays", "i")
        def writeEntry(self, handle, folder, key, value, app):
            store[folder, key] = value
            return 0

    name = dbus.service.BusName("org.kde.kwalletd6", dbus.SessionBus())
    Wallet(name, "/modules/kwalletd6")
    GLib.MainLoop().run()


def on_bus(name):
    return programs.on_bus((name,))


def start():
    """The stand-in for Nextcloud and Akonadi are up; returns the address."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Nextcloud)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # Asking it too early would start a second one.
    while not on_bus("org.freedesktop.Akonadi.Control"):
        time.sleep(0.1)
    for _ in range(60):  # the first start of Akonadi takes a while
        try:
            if core.DAV_TYPE in core.call(core.MANAGER, "agentTypes"):
                break
        except core.AccountError:
            pass
        time.sleep(0.5)
    accounts = core.call(core.MANAGER, "agentInstances")
    while not all(
        on_bus(f"org.freedesktop.Akonadi.Agent.{account}") for account in accounts
    ):
        time.sleep(0.2)
    # On the very first start all of them write to the empty database at once.
    time.sleep(2)
    return f"http://127.0.0.1:{server.server_port}/nc"


def check_accounts(app, base):
    assert (
        core.clean_url("cloud.example.org/index.php/login")
        == "https://cloud.example.org"
    )
    for bad in ("http://cloud.example.org", "", "https://x:abc"):
        try:
            core.clean_url(bad)
            raise AssertionError(bad)
        except core.AccountError:
            pass

    page, endpoint, token = core.login_start(base)
    cancel = threading.Event()
    threading.Timer(3, lambda: setattr(Nextcloud, "confirmed", True)).start()
    access = core.login_wait(endpoint, token, cancel, 20)
    assert access == (base, USER, PASSWORD), access
    cancel.set()
    assert core.login_wait(endpoint, token, cancel) is None
    print("Sign-in ok")

    expected = core.discover(*access)
    assert expected == {"CalDav": 2, "CardDav": 1}, expected
    account = core.create(*access, list(expected))
    got = core.wait_for_data(account, expected, 90)
    assert got == {
        "CalDav": 2,
        "CalDavEntries": 3,
        "CardDav": 1,
        "CardDavEntries": 1,
        "Mail": 0,
        "MailEntries": 0,
    }, got
    print("Account created, data arrived:", got)

    shown = [a for a in core.list_accounts() if a["id"] == account][0]
    assert (
        shown["own"] and shown["server"] == base and shown["name"] == "Nextcloud"
    ), shown

    Nextcloud.valid = {"second-password"}
    ITEMS[CAL + "new/"] = ["e4.ics"]
    core.renew(account, base, USER, "second-password", list(expected))
    got = core.wait_for_data(account, {"CalDav": 3, "CardDav": 1}, 60)
    assert got["CalDav"] == 3 and got["CalDavEntries"] == 4, got
    print("Signing in again ok")

    foreign = core.new_account(core.DAV_TYPE)
    for change in (core.remove, core.synchronize):
        try:
            change(foreign)
            raise AssertionError("foreign account was changed")
        except core.AccountError:
            pass
    assert foreign in core.call(core.MANAGER, "agentInstances")

    assert core.remove(account) and not Nextcloud.valid
    assert account not in core.call(core.MANAGER, "agentInstances")
    assert not core.read_password(
        core._wallet_entry(account)
    ), "password left in wallet"
    print("Removing ok, foreign account unchanged")


def stored_senders():
    """The text of KDE's files with the senders and the servers for sending."""
    text = ""
    for name in (mail_accounts.IDENTITIES, mail_accounts.TRANSPORTS):
        if os.path.exists(config_path(name)):
            with open(config_path(name), encoding="utf-8") as file:
                text += file.read()
    return text


def quit_kmail(process):
    subprocess.run(
        [
            "busctl",
            "--user",
            "call",
            "org.kde.kmail",
            "/kmail2/kmail_mainwindow_1/actions/file_quit",
            "org.qtproject.Qt.QAction",
            "trigger",
        ],
        stdout=subprocess.DEVNULL,
    )
    process.wait(15)


def start_kmail():
    process = subprocess.Popen(
        ["kmail"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    end = time.monotonic() + 30
    while not mail_accounts.is_open():
        assert time.monotonic() < end and process.poll() is None, "KMail did not start"
        time.sleep(0.2)
    time.sleep(3)
    return process


def compose(subject):
    """Let the running KMail send a message."""
    subprocess.run(
        [
            "busctl",
            "--user",
            "call",
            "org.kde.kmail",
            "/KMail",
            "org.kde.kmail.kmail",
            "openComposer",
            "sssssb",
            "ben@example.org",
            "",
            "",
            subject,
            "Text",
            "true",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )


def tls_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(
        os.environ["SSL_CERT_FILE"], os.environ["SSL_CERT_FILE"] + ".key"
    )
    return context


def press(app, text):
    """Press a button of the question that is about to open."""

    def answer():
        box = app.activeModalWidget()
        assert isinstance(box, QMessageBox)
        [button for button in box.buttons() if button.text() == text][0].click()

    QTimer.singleShot(300, answer)


def check_mail(app, base):
    """Find and check servers and set up an account.

    The real KMail then receives and sends with it.
    """

    # Finding the servers: published settings first, else DNS and the usual names.
    page = """
        <clientConfig><emailProvider>
        <incomingServer type="pop3">
          <hostname>pop.x</hostname><port>995</port><socketType>SSL</socketType>
        </incomingServer>
        <incomingServer type="imap">
          <hostname>open.x</hostname><port>143</port><socketType>plain</socketType>
        </incomingServer>
        <incomingServer type="imap">
          <hostname>imap.x</hostname><port>993</port><socketType>SSL</socketType>
          <username>%EMAILLOCALPART%</username>
        </incomingServer>
        <outgoingServer type="smtp">
          <hostname>smtp.x</hostname><port>587</port><socketType>STARTTLS</socketType>
        </outgoingServer>
        </emailProvider></clientConfig>
    """
    real = mail_accounts.http_request, mail_accounts._dns, mail_accounts._open
    asked, looked_up, tried = [], [], []

    class Answer:
        def __init__(self, hosts, port=0):
            self.hosts, self.port = hosts, port

        def record(self, host):
            return SimpleNamespace(
                exchange=lambda: host, target=lambda: host, port=lambda: self.port
            )

        def serviceRecords(self):
            return [self.record(host) for host in self.hosts]

        mailExchangeRecords = serviceRecords

    def http(method, url, seconds):
        asked.append(url)
        if published and "thunderbird" in url and url.endswith("/provider.net"):
            return page.encode()
        raise core.AccountError("nothing")

    def reach(way, server, seconds):
        tried.append(server["host"])
        if (server["host"], server["port"]) not in (
            ("mx.provider.net", 993),
            ("announced.net", 465),
        ):
            raise core.AccountError("nothing")

    def dns(kind, name):
        looked_up.append(name)
        if kind == QDnsLookup.Type.MX:
            return Answer(["mx.provider.net."])
        if name.startswith("_submissions"):
            return Answer(["announced.net."], 465)
        return Answer([])

    mail_accounts.http_request, mail_accounts._open, published = http, reach, True
    mail_accounts._dns = dns
    found = mail_accounts.discover("anna@example.org")
    assert found == {
        "user": "anna",
        "in": {"host": "imap.x", "port": 993, "tls": "SSL"},
        "out": {"host": "smtp.x", "port": 587, "tls": "STARTTLS"},
    }, found
    assert not any("anna" in url for url in asked), asked
    published = False
    found = mail_accounts.discover("anna@example.org")
    assert found == {
        "user": "anna@example.org",
        "in": {"host": "mx.provider.net", "port": 993, "tls": "SSL"},
        "out": {"host": "announced.net", "port": 465, "tls": "SSL"},
    }, found
    assert {name.removesuffix(".example.org") for name in looked_up} == {
        "example.org",
        "_imaps._tcp",
        "_imap._tcp",
        "_submissions._tcp",
        "_submission._tcp",
    }, looked_up
    mail_accounts.http_request, mail_accounts._dns, mail_accounts._open = real
    fails("complete email address", mail_accounts.split_address, "anna@localhost")
    assert mail_accounts.split_address("a@Bücher.example") == (
        "a",
        "xn--bcher-kva.example",
    )

    # Signing in through real TLS, both ways, and refusing what is not safe.
    context = tls_context()
    for tls in ("SSL", "STARTTLS"):
        servers = mail_servers(tls, context)
        assert mail_accounts.check(servers, MAIL_PASSWORD) == (
            mail_accounts.PLAIN,
            "PLAIN",
        )
        fails(
            "certificate",
            mail_accounts._open,
            "in",
            servers["in"] | {"host": "127.0.0.1"},
        )
    fails(
        "without encryption",
        mail_accounts._open,
        "in",
        {"host": "mail.example.org", "port": 143, "tls": "None"},
    )
    servers = mail_servers()
    fails("rejected", mail_accounts.check, servers, "wrong")
    fails("rejected", mail_accounts.create, "Anna", USER, "wrong", servers)
    assert (
        not mail_accounts.list_accounts()
    ), "a wrong password must leave nothing behind"
    print("Finding servers and checking the sign-in ok")

    account = mail_accounts.create("Anna Example", USER, MAIL_PASSWORD, servers)
    got = mail_accounts.wait_for_data(account, 20)
    for _ in range(100):
        if mail_accounts.contents(account) == {"folders": 3, "messages": 3}:
            break
        time.sleep(0.2)
    [shown] = mail_accounts.list_accounts()
    assert (
        (shown["folders"], shown["messages"]) == (3, 3)
        and shown["own"]
        and got["folders"]
    ), shown
    [transport] = mail_accounts._groups(mail_accounts.TRANSPORTS, "Transport ")
    sending = servers["out"] | {
        "auth": True,
        "smtp": True,
        "user": USER,
        "id": transport,
    }
    assert shown["in"] == servers["in"] and shown["out"] == sending, shown
    assert not mail_accounts.problem(sending) and mail_accounts.problem(None)
    faulty = sending | {"host": "x", "port": 587, "tls": "SSL", "auth": False}
    assert mail_accounts.problem(faulty).count(".") == 2
    fails("already set up", mail_accounts.create, "Anna", USER, MAIL_PASSWORD, servers)
    assert mail_accounts.default_name() == "Anna Example"
    print("Account created, email arrived:", got)

    kmail = start_kmail()
    fails(
        "is open",
        mail_accounts.create,
        "Anna",
        "b@example.org",
        MAIL_PASSWORD,
        servers | {"user": "b"},
    )
    fails("is open", mail_accounts.remove, account)

    def send(subject):
        MailServer.logins.clear()
        compose(subject)
        end = time.monotonic() + 20
        while not any(f"Subject: {subject}" in mail for _, mail in MailServer.sent):
            assert time.monotonic() < end, (
                "KMail did not send",
                MailServer.logins,
                MailServer.sent,
            )
            time.sleep(0.2)
        sender, mail = MailServer.sent[-1]
        assert (
            sender == USER
            and "From: Anna Example <anna@example.org>" in mail
            and ("out", True) in MailServer.logins
        ), (sender, mail, MailServer.logins)

    send("First")
    MailServer.password = "new-password"
    fails("rejected", mail_accounts.renew, account, "wrong")
    MailServer.logins.clear()
    mail_accounts.renew(account, "new-password")
    end = time.monotonic() + 15
    while MailServer.logins.count(("in", True)) < 2:  # our own check, then KDE
        assert time.monotonic() < end, MailServer.logins
        time.sleep(0.2)
    assert not any(
        way == "in" and not good for way, good in MailServer.logins
    ), MailServer.logins
    send("Second")
    assert mail_accounts.contents(account)["messages"] == 3
    quit_kmail(kmail)
    print("KMail receives and sends, also after changing the password")

    before = stored_senders()
    mail_accounts.write_settings(
        mail_accounts.IDENTITIES,
        "Identity #7",
        Identity="Foreign",
        Name="[Foreign]",
        Email_Address="f@example.org",
        uoid=7,
    )
    mail_accounts.write_settings(
        mail_accounts.TRANSPORTS,
        "Transport 7",
        id=7,
        name="Foreign",
        host="smtp.example.org",
        port=465,
    )
    foreign = core.new_account(mail_accounts.IMAP_TYPE)
    fails("not created here", mail_accounts.remove, foreign)
    transport = core.own_accounts().value(f"{account}/transport")
    mail_accounts.remove(account)
    assert [a["id"] for a in mail_accounts.list_accounts()] == [foreign]
    assert not any(
        core.read_password(entry)
        for entry in mail_accounts.wallet_entries(account, transport)
    ), "password left in wallet"
    assert USER not in stored_senders(), (before, stored_senders())
    name = mail_accounts.read_setting(mail_accounts.IDENTITIES, "Identity #7", "Name")
    host = mail_accounts.read_setting(mail_accounts.TRANSPORTS, "Transport 7", "host")
    assert (name, host) == ("[Foreign]", "smtp.example.org")
    assert os.stat(config_path(mail_accounts.TRANSPORTS)).st_mode & 0o077 == 0
    print("Removing ok, foreign accounts unchanged")


def check_mail_window(app, base):
    """Add a mailbox through the window and correct a mistake on the way.

    Then change the password and remove it.
    """
    mail_accounts.ENCRYPTION["None"] = "none"
    servers = mail_servers()
    mail_accounts.discover = lambda address: servers | {"out": None}
    window, until, click, visible, texts = open_window(app)
    until("No account yet")
    window.add.click()
    until("Step 1 of 3")
    click("Email\nany mailbox with IMAP")
    until("Step 2 of 3")
    name, address, password = visible(QLineEdit)
    assert password.echoMode() == QLineEdit.EchoMode.Password
    for field, text in ((name, "Anna Example"), (address, USER), (password, "wrong")):
        field.setText(text)
    click("Continue")
    until("Please complete the servers")
    fields = visible(QLineEdit)
    assert (
        fields[0].text() == "localhost"
        and fields[2].text() == ""
        and fields[4].text() == USER
    ), [f.text() for f in fields]
    fields[2].setText("localhost")
    fields[3].setText(str(servers["out"]["port"]))
    tls = visible(QComboBox)[1]
    tls.setCurrentIndex(tls.findData("None"))
    click("Sign in and set up")
    until("rejected")
    assert (
        visible(QLineEdit)[2].text() == "localhost"
        and not mail_accounts.list_accounts()
    )
    click("Back")
    until("Step 2 of 3")
    fields = visible(QLineEdit)
    assert [f.text() for f in fields] == ["Anna Example", USER, ""]
    fields[2].setText(MAIL_PASSWORD)
    mail_accounts.discover = lambda address: servers
    click("Continue")
    until("This was found")
    click("Sign in and set up")
    until("What this account provides")
    assert (
        "3 folders" in texts()
        and "Sending will probably fail" not in texts()
        and window.list.isEnabled()
    ), texts()
    click("Synchronize now")
    while not window.list.isEnabled():  # the pages in between can be gone in a moment
        app.processEvents()
    until("3 folders, 3 messages")

    MailServer.password = "new"
    click("Change password")
    until("It is first checked")
    visible(QLineEdit)[0].setText("new")
    click("Check and save")
    until("What this account provides")

    foreign = core.new_account(mail_accounts.IMAP_TYPE)
    window.reload(foreign)
    until("not created here")
    assert not visible(QPushButton), "a foreign account has no buttons"
    window.list.setCurrentRow(1 - window.list.currentRow())
    until("signed in as " + USER)
    press(app, "Remove")
    click("Remove account")
    until("not created here")
    assert window.list.count() == 1
    window.close()
    print("Email page ok")


def check_program_page(app, window, base, until, visible):
    """Tick a calendar, choose the default, apply, undo and discard in the window."""
    Nextcloud.valid = {PASSWORD}
    account = core.create(base, USER, PASSWORD, ["CalDav", "CardDav"])
    assert core.wait_for_data(account, {"CalDav": 2, "CardDav": 1}, 20)["CalDav"] == 2

    def stored():
        return programs.read("korganizer", window.known)

    def bar(text):
        end = time.monotonic() + 20
        while text not in window.bar_text.text() or not window.page.isEnabled():
            app.processEvents()
            time.sleep(0.02)
            assert (
                time.monotonic() < end
            ), f"waited for {text!r}, seeing {window.bar_text.text()!r}"

    window.nav["Programs"].click()
    until("Show these calendars")
    assert not window.bar.isVisible() and window.list.count() == len(
        programs.installed()
    ) + len(mail_programs.installed())
    empty = stored()
    events, todos = visible(QComboBox)
    # Work is read-only.
    assert [todos.itemText(i) for i in range(todos.count())] == [
        "Not set",
        "personal, Nextcloud",
    ]
    events.setCurrentIndex(1)
    bar(
        "2 changes not applied yet\nKOrganizer: show “personal”\nKOrganizer: New events"
        " in “personal”"
    )
    until("New entries go here")
    assert stored() == empty, "written before applying"
    window.bar_apply.click()
    bar("Applied")
    personal = next(n for n, f in window.known.items() if f["name"] == "personal")
    assert stored() == {
        "visible": {personal},
        "defaults": {programs.EVENT: personal, programs.TODO: None},
    }, stored()
    window.bar_back.click()
    while window.bar.isVisible():
        app.processEvents()
    assert stored() == empty
    app.processEvents()
    [b for b in visible(QCheckBox) if b.text() == "work"][0].click()
    bar("1 change not applied yet")
    window.bar_back.click()
    assert not window.bar.isVisible() and not window.changes()
    window.list.setCurrentRow(1)
    until("Show these address books")
    window.nav["Accounts"].click()
    until("What this account provides")
    print("Programs page ok")


def check_programs(app, base):
    """Check that the real programs understand what we write, and we what they write."""
    account = core.create(base, USER, PASSWORD, ["CalDav", "CardDav"])
    core.wait_for_data(account, {"CalDav": 2, "CardDav": 1}, 60)
    known, states, opened = programs.load()
    ids = {
        folder["name"]: number
        for number, folder in known.items()
        if folder["source"] == "Nextcloud"
    }
    personal, work, contacts = ids["personal"], ids["work"], ids["contacts"]
    assert (
        known[personal]["writable"]
        and not known[work]["writable"]
        and known[work]["kinds"] == {EVENT}
    ), known
    assert not opened and not states["korganizer"]["visible"]

    def raw(*place):
        return programs.run_config_tool("kreadconfig6", (*place, ""))

    event, todo = ("korganizerrc", "Calendar", "Default Event Calendar Path"), (
        "korganizerrc",
        "Calendar",
        "Default Todo Calendar Path",
    )
    chosen = ("korganizerrc", "GlobalCollectionSelection", "Selection")

    # KOrganizer gets bare folder numbers and must turn them into exactly the paths we
    # would write.
    for place, value in (
        (chosen, f"c{personal}"),
        ((*event[:2], "Default Event Calendar"), str(personal)),
        ((*todo[:2], "Default Todo Calendar"), str(personal)),
    ):
        programs.run_config_tool("kwriteconfig6", (*place, ""), value)
    merkuro = "merkuro" in programs.installed()
    # The others get our own settings beside an unknown folder: they drop what they do
    # not find, so what stays was understood.
    unknown = [
        ("kaddressbookrc", "CollectionViewCheckState", "Selection"),
        ("merkuro.calendarrc", "GlobalCollectionSelection", "Selection"),
    ][: 1 + merkuro]
    for place in unknown:
        programs.run_config_tool("kwriteconfig6", (*place, ""), "c99999")
    wanted = {"kaddressbook": {"visible": {contacts}, "defaults": {CONTACT: contacts}}}
    if merkuro:
        wanted["merkuro"] = {
            "visible": {personal},
            "defaults": {EVENT: personal, TODO: personal},
        }
    programs.apply(wanted, known)
    assert raw(*unknown[0]) == f"c99999,c{contacts}", "unknown entries must be kept"

    def while_open():
        try:
            programs.apply(
                {"kaddressbook": {"visible": set(), "defaults": {CONTACT: None}}}, known
            )
            raise AssertionError("wrote settings of an open program")
        except core.AccountError as error:
            assert "is open" in str(error), error

    run_programs(while_open)
    # KAddressBook creates and ticks a local one on its first start.
    new = {f"c{number}" for number in programs.folders() if number not in known}
    left = [set(programs.split_list(raw(*place))) - new for place in unknown]
    assert left == [{f"c{contacts}"}, {f"c{personal}"}][: 1 + merkuro], (left, new)
    assert {p: programs.read(p, known) for p in wanted} == wanted
    written = [raw(*place) for place in (chosen, event, todo)]
    assert written == [known[personal]["path"]] * 3, (written, known[personal]["path"])
    print(
        "KOrganizer, KAddressBook"
        + (" and Merkuro" if merkuro else "")
        + " understand the settings"
    )

    before = {"korganizer": programs.read("korganizer", known)}
    programs.apply(
        {
            "korganizer": {
                "visible": {personal, work},
                "defaults": {EVENT: None, TODO: personal},
            }
        },
        known,
    )
    assert (
        raw(*event) == ""
        and raw(*todo) == written[0]
        and set(programs.split_list(raw(*chosen)))
        == {known[personal]["path"], known[work]["path"]}
    )
    programs.apply(before, known)
    assert [raw(*place) for place in (chosen, event, todo)] == written
    kept = os.path.join(os.environ["XDG_DATA_HOME"], "account-center", "backup")
    assert any("korganizerrc" in files for _, _, files in os.walk(kept))
    assert programs.split_list(r"a\,b,c\\d") == ["a,b", r"c\d"]
    print("Undo and backup ok")


def run_programs(while_open):
    """Open KOrganizer, KAddressBook and Merkuro (if installed).

    Wait until they have loaded, then close them the way a user does.
    """
    env = {**os.environ, "QT_QUICK_BACKEND": "software"}
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    commands = {
        "korganizer": "korganizer",
        "kaddressbook": "kaddressbook",
        "merkuro": "merkuro-calendar",
    }

    def leave(program):
        if program == "merkuro":
            return (
                "kde.org.merkuro.calendar",
                "/MainApplication",
                "org.qtproject.Qt.QCoreApplication",
                "quit",
            )
        return (
            f"org.kde.{program}",
            f"/{program}/MainWindow_1/actions/file_quit",
            "org.qtproject.Qt.QAction",
            "trigger",
        )

    running = {
        p: subprocess.Popen([commands[p]], env=env, **quiet)
        for p in programs.installed()
    }
    end = time.monotonic() + 25
    while not all(programs.is_open(p) for p in running):
        assert time.monotonic() < end, {p: programs.is_open(p) for p in running}
        time.sleep(0.2)
    time.sleep(5)  # they restore their selection only after all folders are loaded
    while_open()
    for program in running:
        subprocess.run(
            ["busctl", "--user", "call", *leave(program)],
            stdout=subprocess.DEVNULL,
            check=True,
        )
    for process in running.values():
        process.wait(15)
    while any(programs.is_open(p) for p in running):
        time.sleep(0.1)


def open_window(app):
    """Open the window and return what a user does with it.

    That is: wait for a text, click a button, look around.
    """
    shots = os.environ.get("AC_SHOTS")
    main_window.dress(app)
    window = main_window.Window()
    window.show()
    page = window.page

    def visible(kind):
        return [widget for widget in page.findChildren(kind) if widget.isVisible()]

    def texts():
        return " | ".join(widget.text() for widget in visible(QLabel))

    def until(text, seconds=30):
        end = time.monotonic() + seconds
        while text not in texts():
            app.processEvents()
            time.sleep(0.02)
            assert time.monotonic() < end, f"waited for {text!r}, seeing: {texts()}"
        app.processEvents()
        if shots:
            window.grab().save(
                os.path.join(
                    shots, f"{os.environ['AC_PART']}{len(os.listdir(shots)) + 1}.png"
                )
            )

    def click(text):
        [b for b in visible(QPushButton) if b.text() == text][0].click()

    return window, until, click, visible, texts


def check_window(app, base):
    """Click through the window like a user, up to the arrived data.

    Then remove the account again.
    """
    Nextcloud.confirmed, Nextcloud.valid, opened = False, {PASSWORD}, []

    class Browser:
        @staticmethod
        def openUrl(url):
            opened.append(url.toString())
            QTimer.singleShot(1500, lambda: setattr(Nextcloud, "confirmed", True))

    main_window.QDesktopServices = Browser
    window, until, click, visible, texts = open_window(app)
    until("No account yet")
    core.new_account(core.DAV_TYPE)
    window.reload()
    until("not created here")
    window.add.click()
    until("Step 1 of 3")
    click("Cancel")
    until("not created here")
    window.add.click()
    until("Step 1 of 3")
    click("Nextcloud\nCalendars, tasks and contacts")
    until("Step 2 of 3")
    visible(QLineEdit)[0].setText(base)
    click("Sign in with the browser")
    until("The browser is open")
    assert opened == [base + "/login/v2/flow/x"], opened
    until("This was found")
    assert [b.text() for b in visible(QCheckBox)] == [
        "Calendars and tasks: 2 calendars",
        "Contacts: 1 address book",
    ]
    click("Set up account")
    until("Fetching data")
    until("2 calendars, 3 entries")
    assert "1 address book, 1 entry" in texts() and window.list.isEnabled(), texts()

    press(app, "Remove")
    click("Remove account")
    until("not created here")
    assert window.list.count() == 1 and not Nextcloud.valid

    check_program_page(app, window, base, until, visible)

    # Cancelling after the sign-in must delete the access on the server.
    Nextcloud.valid = {PASSWORD}
    window.add.click()
    until("Step 1 of 3")
    click("Nextcloud\nCalendars, tasks and contacts")
    until("Step 2 of 3")
    visible(QLineEdit)[0].setText(base)
    click("Sign in with the browser")
    until("This was found")
    window.close()
    assert not Nextcloud.valid and window.isHidden()
    print("Window ok")


NOBODY, CLIENT = threading.Event(), "12345678-aaaa-bbbb-cccc-1234567890ab"


def online_server():
    """Start the stand-in for Google and Microsoft.

    Returns which of their accounts exist.
    """
    context = tls_context()
    server = ThreadingHTTPServer(("127.0.0.1", 443), Online)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return lambda: [
        a
        for a in core.call(core.MANAGER, "agentInstances")
        if a.startswith(("akonadi_google", "akonadi_graph"))
    ]


def later(seconds):
    """Somebody presses Cancel after so many seconds."""
    cancel = threading.Event()
    timer = threading.Timer(seconds, cancel.set)
    timer.daemon = True
    timer.start()
    return cancel


def check_google(app, base):
    """Open KDE's window and cancel it, then sign in with its stand-in.

    KDE's real account type then fetches the data.
    """
    ours = online_server()

    def say(text):
        with open(os.path.join(os.environ["HOME"], "todo"), "w") as file:
            file.write(text)

    say("cancel")
    fails("No Google account was signed in", online.google, NOBODY)
    say("real")
    began = time.monotonic()
    assert (
        online.google(later(4)) is None
        and time.monotonic() - began > 3.5
        and not ours()
    ), "KDE's window must stay open until it is cancelled"
    print("Google: cancelling leaves nothing behind")

    say("ok")
    window, until, click, visible, texts = open_window(app)
    until("No account yet")
    assert online.unsupported() == []
    real, online.unsupported = online.unsupported, lambda: ["Google", "Microsoft"]
    window.add.click()
    until("cannot sign in to Google and Microsoft yet")
    assert "Google\nCalendars" not in texts() and "Microsoft\nEmail" not in texts()
    online.unsupported = real
    click("Cancel")
    until("No account yet")
    window.add.click()
    until("Step 1 of 3")
    click("Google\nCalendars, tasks and contacts")
    until("Step 2 of 3")
    click("Open sign-in window")
    until("What this account provides")
    assert (
        "Google, signed in as anna@gmail.com" in texts()
        and "2 calendars, 1 entry" in texts()
        and "2 address books" in texts()
    ), texts()
    assert "Email" not in texts() and not any(
        "second" in path for path in Online.asked
    ), (texts(), Online.asked)
    [account] = ours()
    assert online._value(account, "EnableIntervalCheck") == "true"
    say("cancel")
    click("Sign in again")
    until("Sign in to Google")
    until("What this account provides")
    assert ours() == [account], "cancelling must keep an existing account"

    foreign = core.new_account(online.GOOGLE_TYPE)
    for change in (online.remove, core.synchronize, lambda a: online.google(NOBODY, a)):
        fails("not created here", change, foreign)
    window.reload(foreign)
    until("not created here")
    window.reload(account)
    until("signed in as anna@gmail.com")
    press(app, "Remove")
    click("Remove account")
    until("not created here")
    assert ours() == [foreign] and not core.call(
        core.WALLET, "hasEntry", 1, "Akonadi Google", "anna@gmail.com", "x"
    ), "sign-in left in wallet"
    window.close()
    print("Google: sign in, show, remove ok")


def check_microsoft(app, base):
    """Answer the browser for the user.

    KDE's real account type then fetches and the real KMail sends.
    """
    ours, seen = online_server(), []

    def pages():
        with open(
            os.path.join(os.environ["HOME"], "akonadi.log"), errors="replace"
        ) as log:
            return re.findall(r'opening browser for login: "([^"]+)"', log.read())

    def browser(answer):
        """Wait for the next page KDE opens, and answer it like Microsoft would."""
        end = time.monotonic() + 40
        while len(pages()) <= len(seen):
            assert time.monotonic() < end, "KDE did not open the browser"
            time.sleep(0.2)
        seen[:] = pages()
        asked = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(seen[-1]).query))
        assert asked["client_id"] == CLIENT, asked
        urllib.request.urlopen(
            asked["redirect_uri"]
            + "?"
            + urllib.parse.urlencode({"state": asked["state"], **answer}),
            timeout=10,
        ).read()

    def answering(**answer):
        """Do that in the background.

        Returns an event that ends the sign-in if nothing came of it.
        """
        threading.Thread(target=browser, args=(answer,), daemon=True).start()
        return later(50)

    fails(
        "application ID", online.microsoft, NOBODY, "Anna", "anna@outlook.com", "wrong"
    )
    fails("application ID", online.microsoft, NOBODY, "", "anna@outlook.com", CLIENT)
    fails(
        "did not accept",
        online.microsoft,
        answering(error="access_denied"),
        "Anna",
        "anna@outlook.com",
        CLIENT,
    )
    assert not ours() and "outlook" not in stored_senders(), (ours(), stored_senders())
    print("Microsoft: a rejected sign-in leaves nothing behind")

    window, until, click, visible, texts = open_window(app)
    until("No account yet")
    window.add.click()
    until("Step 1 of 3")
    click("Microsoft\nEmail, calendars, tasks and contacts")
    until("Step 2 of 3")
    for field, text in zip(
        visible(QLineEdit), ("Anna Example", "anna@outlook.com", "wrong")
    ):
        field.setText(text)
    click("Sign in with the browser")
    until("The application ID looks like this")
    assert [f.text() for f in visible(QLineEdit)] == [
        "Anna Example",
        "anna@outlook.com",
        "wrong",
    ]
    visible(QLineEdit)[2].setText(CLIENT)
    answering(code="x")
    click("Sign in with the browser")
    until("Sign in to Microsoft")
    until("What this account provides", 60)
    assert (
        Online.tokens[0]["client_id"] == CLIENT and Online.tokens[0]["code"] == "x"
    ), Online.tokens
    account = next(a for a in ours() if a.startswith(online.GRAPH_TYPE))
    end = time.monotonic() + 20
    while core.contents(account)["MailEntries"] < 1:
        assert time.monotonic() < end, (core.contents(account), Online.asked)
        time.sleep(0.2)
    window.reload(account)
    until("1 folder, 1 message")
    assert (
        "2 calendars" in texts()
        and "1 address book" in texts()
        and "signed in as anna@outlook.com" in texts()
    ), texts()
    fails(
        "already set up", online.microsoft, NOBODY, "Anna", "Anna@Outlook.com", CLIENT
    )
    print("Microsoft: sign in and show ok")

    kmail = start_kmail()
    fails("is open", online.remove, account)
    compose("Greeting")
    end = time.monotonic() + 20
    while not any(asked.endswith("/me/messages/draft/send") for asked in Online.asked):
        assert time.monotonic() < end, ("KMail did not send", Online.asked[-5:])
        time.sleep(0.2)
    assert (
        "From: Anna Example <anna@outlook.com>" in Online.sent[0]
        and "ben@example.org" in Online.sent[0]
    ), Online.sent
    quit_kmail(kmail)
    print("Microsoft: KMail sends through it")

    token = online._token(account)
    seen[:] = pages()
    assert (
        online.microsoft_again(answering(code="new"), account) == account
        and Online.tokens[-1].get("code") == "new"
    ), Online.tokens
    assert (
        online.microsoft_again(later(3), account) is None
        and core.read_password(token) == "lasting"
    ), "cancelling must keep the old sign-in"
    end = time.monotonic() + 15
    while (
        Online.tokens[-1].get("refresh_token") != "lasting"
        or core.call(core.MANAGER, "agentInstanceStatus", account) != core.IDLE
    ):
        assert time.monotonic() < end, (
            "KDE did not take the old sign-in back",
            Online.tokens,
        )
        time.sleep(0.2)
    press(app, "Remove")
    click("Remove account")
    until("No account yet")
    assert (
        not ours()
        and "outlook" not in stored_senders()
        and not core.read_password(token)
    ), (ours(), stored_senders())
    window.close()
    print("Microsoft: sign in again, cancel, remove ok")


SMTP_PASSWORD = "only-for-sending-ä"


def thunderbird(servers):
    """Create a Thunderbird profile and return its folder.

    Its passwords are encrypted by Mozilla's library as Thunderbird 162 does it.
    """
    folder = os.path.expanduser("~/.thunderbird/x.default-release")
    os.makedirs(folder)
    with open(os.path.join(folder, "..", "profiles.ini"), "w") as file:
        file.write(
            "[Profile1]\nName=default\nIsRelative=1\nPath=old.default\nDefault=1\n\n"
            "[InstallABC]\nDefault=x.default-release\nLocked=1\n\n"
            "[General]\nVersion=2\n"
        )
    safety = {"None": 0, "STARTTLS": 2, "SSL": 3}[servers["in"]["tls"]]
    prefs = {
        "mail.accountmanager.accounts": (
            "account1,account2,account3,account4,account5,account6"
        ),
        "mail.account.account5.server": "server5",
        "mail.server.server5.type": "none",
        "mail.account.account6.server": "server6",
        "mail.account.account6.identities": "id1",
        "mail.server.server6.type": "pop3",
    }
    for n, (address, user) in enumerate(
        (
            (USER, USER),
            ("ben@example.org", "ben"),
            ("browser@gmail.com", "browser@gmail.com"),
            ("bare@example.org", "bare@example.org"),
        ),
        1,
    ):
        prefs |= {
            f"mail.account.account{n}.server": f"server{n}",
            f"mail.account.account{n}.identities": f"id{n}",
            f"mail.identity.id{n}.useremail": address,
            f"mail.identity.id{n}.fullName": f'Person "{n}" ä',
            f"mail.identity.id{n}.smtpServer": f"smtp{n}",
            f"mail.server.server{n}.type": "imap",
            f"mail.server.server{n}.hostname": "localhost",
            f"mail.server.server{n}.port": servers["in"]["port"],
            f"mail.server.server{n}.socketType": safety,
            f"mail.server.server{n}.userName": address,
            f"mail.smtpserver.smtp{n}.hostname": "localhost",
            f"mail.smtpserver.smtp{n}.port": servers["out"]["port"],
            f"mail.smtpserver.smtp{n}.try_ssl": safety,
            f"mail.smtpserver.smtp{n}.username": user,
        }
    prefs["mail.server.server3.authMethod"] = 10
    with open(os.path.join(folder, "prefs.js"), "w", encoding="utf-8") as file:
        file.write(
            "// Mozilla User Preferences\n"
            + "".join(
                f'user_pref("{key}", {json.dumps(value, ensure_ascii=False)});\n'
                for key, value in prefs.items()
            )
        )
    subprocess.run(
        ["certutil", "-N", "-d", f"sql:{folder}", "--empty-password"], check=True
    )
    nss = ctypes.CDLL("libnss3.so")
    nss.PK11_GetInternalKeySlot.restype = ctypes.c_void_p
    assert nss.NSS_Initialize(f"sql:{folder}".encode(), b"", b"", b"secmod.db", 0) == 0
    slot = ctypes.c_void_p(nss.PK11_GetInternalKeySlot())

    def hide(text):
        raw, result = text.encode(), mail_programs._Item()
        buffer = ctypes.create_string_buffer(raw, len(raw))
        aes = 0x1082
        key, item = mail_programs._Item(), mail_programs._Item(
            0, ctypes.addressof(buffer), len(raw)
        )
        assert (
            nss.PK11SDR_EncryptWithMechanism(
                slot,
                ctypes.byref(key),
                ctypes.c_ulong(aes),
                ctypes.byref(item),
                ctypes.byref(result),
                None,
            )
            == 0
        )
        return b64encode(ctypes.string_at(result.data, result.len)).decode()

    logins = [
        ("imap://localhost", USER, MAIL_PASSWORD),
        ("imap://localhost", "ben@example.org", MAIL_PASSWORD),
        ("smtp://localhost", "ben", SMTP_PASSWORD),
        ("imap://other", "bare@example.org", "x"),
    ]
    with open(os.path.join(folder, "logins.json"), "w") as file:
        json.dump(
            {
                "logins": [
                    {
                        "hostname": host,
                        "encryptedUsername": hide(user),
                        "encryptedPassword": hide(password),
                    }
                    for host, user, password in logins
                ]
            },
            file,
        )
    nss.PK11_FreeSlot(slot)
    nss.NSS_Shutdown()
    MailServer.others = {
        "ben@example.org": MAIL_PASSWORD,
        "ben": SMTP_PASSWORD,
        "bare@example.org": "typed",
    }
    return folder


def virtual_screen():
    """Start a screen nobody sees and return the environment for programs on it.

    It works without the graphics card, whose memory may be full.
    """
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    env |= {"WAYLAND_DISPLAY": "ac-0", "GTK_USE_PORTAL": "0"}
    env |= {"KWIN_COMPOSE": "Q", "LIBGL_ALWAYS_SOFTWARE": "1"}
    mesa = "/usr/share/glvnd/egl_vendor.d/50_mesa.json"
    env["__EGL_VENDOR_LIBRARY_FILENAMES"] = mesa  # and not the driver of the card
    screen = subprocess.Popen(
        ["kwin_wayland", "--virtual", "--no-lockscreen", "--socket", "ac-0"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # main() cannot find it: KWin has special rights, which hide its environment.
    atexit.register(screen.terminate)
    while not os.path.exists(os.path.join(os.environ["XDG_RUNTIME_DIR"], "ac-0")):
        assert screen.poll() is None, "the virtual screen did not start"
        time.sleep(0.1)
    return env


def check_mail_programs(app, base):
    """Take accounts from Thunderbird to KMail and Mailspring and between those two.

    The real Mailspring then signs in with them.
    """
    context = tls_context()
    servers = mail_servers("SSL", context)
    folder = thunderbird(servers)
    before = {
        name: open(os.path.join(folder, name), "rb").read()
        for name in ("prefs.js", "logins.json", "key4.db")
    }
    there, others = mail_programs.load("kmail")
    assert not there and [a["address"] for a in others] == [
        USER,
        "ben@example.org",
        "browser@gmail.com",
        "bare@example.org",
    ], (there, others)
    anna, ben, browser, bare = others
    assert (
        anna["name"] == 'Person "1" ä'
        and anna["in"] == servers["in"]
        and anna["out"] == servers["out"] | {"user": USER}
    ), anna
    assert mail_programs._passwords(anna) == (
        MAIL_PASSWORD,
        "",
    ) and mail_programs._passwords(ben) == (MAIL_PASSWORD, SMTP_PASSWORD)
    fails("app password", mail_programs.take, "kmail", browser)
    fails("not saved a password", mail_programs.take, "kmail", bare)
    fails("rejected", mail_programs.take, "kmail", bare, "wrong")
    fails("not set up yet", mail_programs.take, "mailspring", anna)
    assert not mail_accounts.list_accounts()
    print("Reading Thunderbird ok")

    steps = []
    assert (
        mail_programs.take_all(
            "kmail",
            [(anna, ""), (browser, ""), (ben, "")],
            threading.Event(),
            lambda *now: steps.append(now),
        )[0][0]
        == browser
    )
    assert steps == [(1, USER), (2, "browser@gmail.com"), (3, "ben@example.org")]
    mine = {a["address"]: a for a in mail_accounts.list_accounts()}
    assert (
        set(mine) == {USER, "ben@example.org"}
        and mine["ben@example.org"]["out"]["user"] == "ben"
    ), mine
    assert [
        core.read_password(e)
        for e in mail_accounts.wallet_entries(
            mine["ben@example.org"]["id"], mine["ben@example.org"]["out"]["id"]
        )
    ] == [MAIL_PASSWORD, SMTP_PASSWORD]
    assert all(
        mail_accounts.wait_for_data(a["id"], 30)["messages"] for a in mine.values()
    )
    there, others = mail_programs.load("kmail")
    assert (len(there), len(others)) == (2, 2), (there, others)
    print("Taken over into KMail, email arrived")

    if "mailspring" not in mail_programs.installed():
        print("Mailspring is not installed, not checked")
        return
    env = virtual_screen()

    def run_mailspring(ready, seconds=20):
        log = os.path.expanduser("~/mailspring.log")
        with open(log, "w") as file:
            program = subprocess.Popen(
                [
                    "mailspring",
                    "--no-sandbox",
                    "--ozone-platform=wayland",
                    "--disable-gpu",
                    "--enable-logging=stderr",
                ],
                env=env,
                stdout=file,
                stderr=file,
            )
        end = time.monotonic() + seconds
        while not (mail_programs.is_open("mailspring") and ready()):
            if time.monotonic() > end:
                subprocess.run(
                    f"tail -n 40 {log} {config_path('Mailspring')}/mailsync-*.log",
                    shell=True,
                )
                raise AssertionError(
                    (
                        "Mailspring did not get there",
                        MailServer.logins[-6:],
                        MailServer.seen,
                    )
                )
            time.sleep(0.2)
        fails("is open", mail_programs.take, "mailspring", anna)
        os.kill(
            int(os.readlink(config_path("Mailspring/SingletonLock")).rsplit("-", 1)[1]),
            signal.SIGTERM,
        )
        while mail_programs.is_open("mailspring"):
            assert time.monotonic() < end + 10, "Mailspring did not quit"
            time.sleep(0.2)
        program.wait(10)

    run_mailspring(lambda: os.path.exists(config_path(mail_programs.MAILSPRING)))
    for account in (anna, ben):
        mail_programs.take("mailspring", account)
    fails("already in Mailspring", mail_programs.take, "mailspring", anna)
    raw = open(config_path(mail_programs.MAILSPRING)).read()
    assert (
        MAIL_PASSWORD not in json.dumps(json.loads(raw), ensure_ascii=False)
        and SMTP_PASSWORD not in raw
    )
    MailServer.seen.clear()

    def count():
        place = f"file:{config_path('Mailspring/edgehill.db')}?mode=ro"
        with closing(sqlite3.connect(place, uri=True)) as database:
            return database.execute(
                "SELECT count(DISTINCT accountId), count(*) FROM Message"
            ).fetchone()

    run_mailspring(
        lambda: {("in", USER), ("in", "ben@example.org")} <= MailServer.seen
        and count()[0] == 2
    )
    there, _ = mail_programs.load("mailspring")
    assert [(a["address"], a["out"]["user"]) for a in there] == [
        (USER, USER),
        ("ben@example.org", "ben"),
    ], there
    assert mail_programs._passwords(there[1]) == (
        MAIL_PASSWORD,
        SMTP_PASSWORD,
    ), "Mailspring has changed the passwords"
    print("The real Mailspring signs in to both accounts and fetches email:", count())

    os.rename(os.path.dirname(folder), os.path.dirname(folder) + ".gone")
    mail_accounts.remove(mine["ben@example.org"]["id"])
    there, [ben] = mail_programs.load("kmail")
    assert ben["from"] == "Mailspring" and [a["address"] for a in there] == [USER], (
        there,
        ben,
    )
    mail_programs.take("kmail", ben)
    os.remove(config_path(mail_programs.MAILSPRING))
    with open(config_path(mail_programs.MAILSPRING), "w") as file:
        file.write('{"*": {"env": "production"}}')
    there, others = mail_programs.load("mailspring")
    assert not there and {(a["from"], a["address"], a["name"]) for a in others} == {
        ("KMail", USER, 'Person "1" ä'),
        ("KMail", "ben@example.org", 'Person "2" ä'),
    }, others
    mail_programs.take("mailspring", next(a for a in others if a["user"] != USER))
    [ben] = mail_programs.load("mailspring")[0]
    assert (
        mail_programs._passwords(ben) == (MAIL_PASSWORD, SMTP_PASSWORD)
        and json.load(open(config_path(mail_programs.MAILSPRING)))["*"]["env"]
        == "production"
    )
    os.rename(os.path.dirname(folder) + ".gone", os.path.dirname(folder))
    assert before == {
        name: open(os.path.join(folder, name), "rb").read() for name in before
    }, "Thunderbird's files have changed"
    print("Between KMail and Mailspring ok in both directions, Thunderbird unchanged")


def check_geary(app, base):
    """Take accounts from Thunderbird to Geary and from there to KMail.

    The real Geary signs in with them and must understand what we write.
    """
    if "geary" not in mail_programs.installed():
        print("Geary is not installed, not checked")
        return
    # An empty keyring of its own, already unlocked, so that nobody has to be asked.
    keyring = ["gnome-keyring-daemon", "--unlock", "--components=secrets"]
    subprocess.run(keyring, input="test", text=True, check=True, capture_output=True)
    while not on_bus("org.freedesktop.secrets"):
        time.sleep(0.1)
    folder = thunderbird(mail_servers())
    there, (anna, ben, browser, bare) = mail_programs.load("geary")
    assert not there
    fails("app password", mail_programs.take, "geary", browser)
    fails("rejected", mail_programs.take, "geary", bare, "wrong")
    assert not os.path.exists(config_path("geary")), "a failure must leave nothing"
    for account in (anna, ben):
        mail_programs.take("geary", account)
    fails("already in Geary", mail_programs.take, "geary", anna)

    def check_accounts_in_geary():
        found = mail_programs.load("geary")[0]
        for wanted, got in zip((anna, ben), found, strict=True):
            # Geary itself drops the quotes when it saves the name.
            names = {account["name"].replace('"', "") for account in (got, wanted)}
            assert len(names) == 1, names
            for key in ("address", "user", "in", "out"):
                assert got[key] == wanted[key], (key, got, wanted)
        passwords = [mail_programs._passwords(account) for account in found]
        assert passwords == [(MAIL_PASSWORD,) * 2, (MAIL_PASSWORD, SMTP_PASSWORD)]
        return found

    check_accounts_in_geary()
    MailServer.seen.clear()
    MailServer.logins.clear()
    env = virtual_screen()
    # Its own sandbox for web pages does not start on a screen like this.
    env["WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS"] = "1"
    log = os.path.expanduser("~/geary.log")
    with open(log, "w") as file:
        program = subprocess.Popen(
            ["geary", "--debug"], env=env, stdout=file, stderr=file
        )
    end = time.monotonic() + 30
    while not {("in", USER), ("in", "ben@example.org")} <= MailServer.seen:
        if time.monotonic() > end or program.poll() is not None:
            subprocess.run(["tail", "-n", "40", log])
            raise AssertionError(("Geary did not sign in", MailServer.logins))
        time.sleep(0.2)
    assert all(good for _, good in MailServer.logins), MailServer.logins
    fails("is open", mail_programs.take, "geary", bare)
    subprocess.run(["geary", "--quit"], env=env, check=True, capture_output=True)
    program.wait(20)
    [_, ben] = check_accounts_in_geary()
    print("The real Geary signs in to both accounts")

    os.rename(os.path.dirname(folder), os.path.dirname(folder) + ".gone")
    assert ben in mail_programs.load("kmail")[1]
    mail_programs.take("kmail", ben)
    [mine] = mail_accounts.list_accounts()
    entries = mail_accounts.wallet_entries(mine["id"], mine["out"]["id"])
    passwords = [core.read_password(entry) for entry in entries]
    assert passwords == [MAIL_PASSWORD, SMTP_PASSWORD]
    print("From Geary to KMail ok")


def check_mail_program_page(app, base):
    """Pick accounts in the window; what fails gets a password there."""
    thunderbird(mail_servers())
    os.makedirs(os.path.dirname(config_path(mail_programs.MAILSPRING)))
    with open(config_path(mail_programs.MAILSPRING), "w") as file:
        file.write('{"*": {}}')
    mail_programs.installed = lambda: list(mail_programs.TARGETS)
    window, until, click, visible, texts = open_window(app)
    until("No account yet")
    window.nav["Programs"].click()
    until("Show these calendars")
    first = window.list.count() - len(mail_programs.TARGETS)
    window.list.setCurrentRow(first)
    until("Accounts from other mail programs")
    boxes = visible(QCheckBox)
    go = [b for b in visible(QPushButton) if b.text() == "Take over selected"][0]
    assert (
        [b.text() for b in boxes]
        == [USER, "ben@example.org", "browser@gmail.com", "bare@example.org"]
        and not go.isEnabled()
        and "Already in" not in texts()
    )
    assert "from Thunderbird, signed in through the browser there" in texts()
    boxes[0].click()
    boxes[3].click()
    click("Take over selected")
    until("Taking over account 1 of 2")
    until("Not everything taken over yet", 100)  # waits until Akonadi is not busy
    assert (
        "1 account is now in KMail" in texts()
        and "not saved a password" in texts()
        and window.list.isEnabled()
    ), texts()
    [field] = visible(QLineEdit)
    assert field.echoMode() == QLineEdit.EchoMode.Password
    field.setText("typed")
    click("Try again")
    until("The messages are fetched in the background")
    assert not visible(QLineEdit)
    click("Done")
    until("Already in KMail")
    assert len(visible(QCheckBox)) == 2 and {
        a["address"] for a in mail_accounts.list_accounts()
    } == {USER, "bare@example.org"}
    window.list.setCurrentRow(first + 1)
    until("then also appears in Mailspring")
    [b for b in visible(QCheckBox) if b.text() == "ben@example.org"][0].click()
    click("Take over selected")
    until("You will find them at the next start of Mailspring")
    click("Done")
    until("Already in Mailspring")
    assert [a["address"] for a in mail_programs.load("mailspring")[0]] == [
        "ben@example.org"
    ]
    window.close()
    print("Mail programs page ok")


PARTS = {
    "nextcloud": check_accounts,
    "window": check_window,
    "programs": check_programs,
    "mail": check_mail,
    "mail_window": check_mail_window,
    "google": check_google,
    "microsoft": check_microsoft,
    "mail_programs": check_mail_programs,
    "geary": check_geary,
    "mail_programs_window": check_mail_program_page,
}


def online_world(env):
    """Return the command that runs a program without a network.

    Google and Microsoft are this computer there, and our certificate is trusted.
    """
    home, pem = env["HOME"], env["SSL_CERT_FILE"]

    def path(name):
        return os.path.join(home, name)

    for folder in ("certs", "bin"):
        os.mkdir(path(folder))
    number = subprocess.run(
        ["openssl", "x509", "-hash", "-noout", "-in", pem],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    for name in ("ca-certificates.crt", f"{number}.0"):
        shutil.copy(pem, os.path.join(path("certs"), name))
    for name, text in {
        "hosts": f"127.0.0.1 localhost {' '.join(ONLINE)}\n",
        "nsswitch": "passwd: files\ngroup: files\nhosts: files\n",
        "bin/akonadiagentconfigdialog": (
            f"#!/bin/sh\nexec {sys.executable}"
            f' {os.path.join(HERE, "test_account_center.py")} google_window "$@"\n'
        ),
    }.items():
        with open(path(name), "w") as file:
            file.write(text)
    os.chmod(path("bin/akonadiagentconfigdialog"), 0o700)
    env.update(PATH=f"{path('bin')}:{env['PATH']}", QT_LOGGING_RULES="*graph*=true")
    return [
        "bwrap",
        "--dev-bind",
        "/",
        "/",
        "--unshare-net",
        "--cap-add",
        "CAP_NET_BIND_SERVICE",
        "--bind",
        path("certs"),
        "/etc/ssl/certs",
        "--ro-bind",
        path("hosts"),
        "/etc/hosts",
        "--ro-bind",
        path("nsswitch"),
        "/etc/nsswitch.conf",
        "--",
    ]


def main(part, again=True):
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # clean up then, too
    # 1 and not 0: only then the kernel keeps a crash in here from the user's crash
    # reports.
    resource.setrlimit(resource.RLIMIT_CORE, (1, 1))
    home = tempfile.mkdtemp(prefix="ac-")
    env = {
        **os.environ,
        "HOME": home,
        "QT_QPA_PLATFORM": "offscreen",
        "AC_TEST": "1",
        "AC_PART": part,
        "KDE_DEBUG": "1",
        "QT_FORCE_STDERR_LOGGING": "1",
    }
    for name, folder in {
        "XDG_DATA_HOME": "data",
        "XDG_CONFIG_HOME": "config",
        "XDG_CACHE_HOME": "cache",
        "XDG_STATE_HOME": "state",
        "XDG_RUNTIME_DIR": "run",
    }.items():
        env[name] = os.path.join(home, folder)
        os.mkdir(env[name], 0o700)
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "QTKEYCHAIN_BACKEND"):
        env.pop(name, None)
    env.update(
        XDG_CURRENT_DESKTOP="KDE",
        KDE_SESSION_VERSION="6",
        SSL_CERT_FILE=os.path.join(home, "test.pem"),
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-days",
            "2",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName="
            + ",".join(f"DNS:{host}" for host in ("localhost", *ONLINE)),
            "-keyout",
            env["SSL_CERT_FILE"] + ".key",
            "-out",
            env["SSL_CERT_FILE"],
        ],
        check=True,
        capture_output=True,
    )
    apart = (
        online_world(env) if part in ("google", "microsoft", "mail_programs") else []
    )
    # Mailspring would also ask the desktop portal for a key, which waits for a wallet
    # dialog nobody sees.
    if part == "mail_programs":
        apart[-1:] = [
            "--ro-bind",
            "/dev/null",
            "/usr/share/dbus-1/services/org.freedesktop.portal.Desktop.service",
            "--",
        ]
    crashed = False
    try:
        code = subprocess.run(
            [
                *apart,
                "dbus-run-session",
                "--",
                sys.executable,
                os.path.join(HERE, "test_account_center.py"),
                part,
            ],
            env=env,
            timeout=150,
        ).returncode
        log = Path(home, "akonadi.log")
        if code and log.exists():
            crashed = "akonadiserver' crashed" in log.read_text(errors="replace")
    finally:
        ending = []
        # Helpers the KDE programs started in our throw-away folders.
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open(f"/proc/{pid}/environ", "rb") as file:
                    if f"HOME={home}".encode() in file.read().split(b"\0"):
                        os.kill(int(pid), signal.SIGTERM)
                        ending.append(f"/proc/{pid}")
            except OSError:
                pass
        end = time.monotonic() + 5  # some still write their settings while they quit
        while any(map(os.path.exists, ending)) and time.monotonic() < end:
            time.sleep(0.1)
        shutil.rmtree(home, ignore_errors=True)
    # KMail creates its local folders at its first start, which can crash Akonadi and
    # stop the sending. That is a bug in KDE and none of ours.
    if crashed and again:
        print(f"{part}: Akonadi crashed, trying once more in fresh folders", flush=True)
        return main(part, again=False)
    return code


if __name__ == "__main__":
    chosen = sys.argv[1:]
    if chosen == ["wallet"]:
        wallet_stand_in()
    elif chosen[:1] == ["google_window"]:
        google_window()
    elif os.environ.get("AC_TEST"):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # clean up then, too
        log = open(os.path.join(os.environ["HOME"], "akonadi.log"), "w")
        application = QApplication([])
        wallet = subprocess.Popen([sys.executable, __file__, "wallet"], stderr=log)
        while not on_bus("org.kde.kwalletd6"):  # before Akonadi asks for it
            assert wallet.poll() is None, "the stand-in for KWallet did not start"
            time.sleep(0.1)
        akonadi = subprocess.Popen(["akonadi_control"], stdout=log, stderr=log)
        try:
            PARTS[chosen[0]](application, start())
            print(chosen[0], "ok")
        finally:
            subprocess.run(["akonadictl", "stop"], stdout=log, stderr=log, timeout=30)
            try:
                akonadi.wait(20)
            except subprocess.TimeoutExpired:
                akonadi.kill()
            wallet.kill()
            if os.environ.get("AC_LOG"):
                shutil.copy(log.name, os.environ["AC_LOG"])
    elif chosen:
        sys.exit(max(map(main, chosen)))
    else:
        # More at once and the KDE programs miss their data.
        with ThreadPoolExecutor(3) as pool:
            runs = pool.map(
                lambda part: subprocess.run([sys.executable, __file__, part]),
                reversed(PARTS),
            )
            sys.exit(max(run.returncode for run in runs))

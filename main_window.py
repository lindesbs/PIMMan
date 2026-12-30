#!/usr/bin/env python3
"""Window of the Account Center. What it does is in the other modules."""

import sys
import threading
import urllib.parse
from contextlib import suppress
from copy import deepcopy
from pathlib import Path

from PyQt6.QtCore import QSize, Qt, QThread, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QIntValidator, QPalette
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

import core
import mail_accounts
import mail_programs
import online
import programs

NEW = {
    programs.EVENT: "New events",
    programs.TODO: "New tasks",
    programs.CONTACT: "New contacts",
}

STYLE = """
* { font-family: Inter, "Noto Sans", sans-serif; font-size: 15px; color: #EEEEF0; }
QMainWindow, #nav { background: #18181A; }
#list, #page, QMessageBox { background: #1D1D1F; }
#bar { background: #2A2A2D; border: 0 solid #38383C; border-top-width: 1px; }
QScrollArea { border: 0; background: #1D1D1F; }
QComboBox {
    min-height: 42px;
    padding: 0 14px;
    border: 1px solid #84848B;
    border-radius: 6px;
    background: #222224;
}
QComboBox:focus { border: 2px solid #8FBFFF; }
QComboBox::drop-down { border: 0; width: 36px; }
QComboBox::down-arrow { image: url(ARROW); width: 16px; height: 16px; }
QComboBox QAbstractItemView {
    background: #2A2A2D;
    border: 1px solid #55555B;
    selection-background-color: #263451;
    selection-color: #CFE0FF;
}
QComboBox QAbstractItemView::item { min-height: 36px; }
#list { border: 0 solid #38383C; border-left-width: 1px; border-right-width: 1px; }
QLabel { background: transparent; }
QLabel[look="title"] { font-size: 24px; font-weight: 600; }
QLabel[look="head"] { font-size: 17px; font-weight: 600; }
QLabel[look="dim"] { color: #B6B6BC; }
QLabel[look="info"] {
    background: #262C39;
    color: #CFE0FF;
    border-radius: 8px;
    padding: 16px 20px;
}
QLabel[look="alert"] { background: #3A2A2E; border-radius: 8px; padding: 16px 20px; }
QPushButton {
    min-height: 42px;
    padding: 0 18px;
    border: 1px solid #55555B;
    border-radius: 6px;
    background: #2A2A2D;
}
QPushButton:hover { background: #333337; }
QPushButton:focus, QLineEdit:focus { border: 2px solid #8FBFFF; }
QPushButton:disabled { color: #8E8E95; border-color: #38383C; }
QPushButton[look="main"] {
    background: #5AA2FF;
    border-color: #5AA2FF;
    color: #08132B;
    font-weight: 600;
}
QPushButton[look="main"]:hover { background: #7BB5FF; }
QPushButton[look="main"]:focus { border-color: #EEEEF0; }
QPushButton[look="main"]:disabled {
    background: #2F4566;
    border-color: #2F4566;
    color: #A9B8D0;
}
QPushButton[look="danger"] {
    background: transparent;
    border-color: transparent;
    color: #FF9999;
}
QPushButton[look="choice"] {
    text-align: left;
    padding: 14px 20px;
    border-radius: 8px;
    font-size: 17px;
}
QPushButton[look="nav"] {
    text-align: left;
    padding: 0 12px;
    border-color: transparent;
    background: transparent;
    border-radius: 8px;
}
QPushButton[look="nav"]:checked {
    background: #263451;
    color: #CFE0FF;
    font-weight: 600;
}
QLineEdit {
    min-height: 46px;
    padding: 0 14px;
    border: 1px solid #84848B;
    border-radius: 6px;
    background: #222224;
    font-size: 17px;
}
QListWidget { background: transparent; border: 0; outline: 0; }
QListWidget::item { border: 1px solid transparent; border-radius: 8px; }
QListWidget::item:selected { background: #262C39; border-color: #5AA2FF; }
QCheckBox { spacing: 16px; font-size: 17px; }
QCheckBox::indicator {
    width: 22px;
    height: 22px;
    border: 2px solid #84848B;
    border-radius: 5px;
    background: #222224;
}
QCheckBox::indicator:checked {
    border-color: #5AA2FF;
    background: #5AA2FF;
    image: url(CHECK);
}
QCheckBox::indicator:focus { border-color: #EEEEF0; }
"""
for mark in ("check", "arrow"):
    picture = Path(__file__).resolve().with_name(f"{mark}.svg")
    STYLE = STYLE.replace(mark.upper(), str(picture))


class Work(QThread):
    """Runs one function beside the window, in a thread of its own."""

    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, function, *args):
        super().__init__()
        self.function, self.args = function, args

    def run(self):
        try:
            self.done.emit(self.function(*self.args))
        except core.AccountError as error:
            self.failed.emit(str(error))
        except Exception as error:
            # The type only: a message could contain sign-in data.
            self.failed.emit(f"Unexpected error ({type(error).__name__}).")


def label(text, look=""):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setProperty("look", look)
    return widget


def pair(title, text):
    widget, box = QWidget(), QVBoxLayout()
    box.setContentsMargins(0, 0, 0, 0)
    box.setSpacing(4)
    box.addWidget(label(title, "head"))
    box.addWidget(label(text, "dim"))
    widget.setLayout(box)
    return widget


def dress(app):
    """MailCraft colours; the palette is for what the style sheet cannot reach."""
    app.setStyle("Fusion")
    palette = QPalette(QColor("#2A2A2D"), QColor("#1D1D1F"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#222224"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#EEEEF0"))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#A0A0A6"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#5AA2FF"))
    palette.setColor(QPalette.ColorRole.Accent, QColor("#5AA2FF"))
    app.setPalette(palette)
    app.setStyleSheet(STYLE)


def tick(title, about):
    """A box to tick with a line below it: (widget, box)."""
    widget, text, box = QWidget(), QVBoxLayout(), QCheckBox(title.replace("&", "&&"))
    below = label(about, "dim")
    below.setContentsMargins(42, 0, 0, 0)
    text.setContentsMargins(0, 0, 0, 0)
    text.setSpacing(0)
    text.addWidget(box)
    text.addWidget(below)
    widget.setLayout(text)
    return widget, box


def button(text, action, look=""):
    widget = QPushButton(text)
    widget.setProperty("look", look)
    widget.clicked.connect(lambda: action())
    return widget


def seen_in(*commands):
    return "shown in " + " and ".join(
        ", ".join(programs.names(*commands)).rsplit(", ", 1)
    )


def amount(number, one, many):
    return f"{number:,} {one if number == 1 else many}"


def is_empty(account):
    kinds = ("folders",) if "out" in account else ("CalDav", "CardDav", "Mail")
    return not any(account[kind] for kind in kinds)


class Window(QMainWindow):
    progress = pyqtSignal(int, str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(core.APP)
        self.resize(1180, 900)
        self.works, self.cancel, self.access, self.renewing = (
            set(),
            threading.Event(),
            None,
            None,
        )

        nav, nav_box = QWidget(objectName="nav"), QVBoxLayout()
        nav.setFixedWidth(200)
        nav_box.setContentsMargins(12, 24, 12, 24)
        title = label(core.APP, "head")
        title.setContentsMargins(12, 0, 0, 16)
        nav_box.addWidget(title)
        self.mode, self.nav = "Accounts", {}
        for text in ("Accounts", "Programs"):
            self.nav[text] = entry = button(
                text, lambda text=text: self.switch(text), "nav"
            )
            entry.setCheckable(True)
            entry.setAutoExclusive(True)
            entry.setChecked(text == self.mode)
            nav_box.addWidget(entry)
        nav_box.addStretch()
        nav.setLayout(nav_box)

        side, side_box, top = QFrame(objectName="list"), QVBoxLayout(), QHBoxLayout()
        side.setFixedWidth(350)
        side_box.setContentsMargins(12, 24, 12, 24)
        top.setContentsMargins(12, 0, 0, 12)
        self.add = button("Add", self.ask_kind, "main")
        self.head = label("Accounts", "head")
        self.head.setMinimumHeight(44)
        top.addWidget(self.head)
        top.addWidget(self.add)
        side_box.addLayout(top)
        self.list = QListWidget()
        self.list.setSpacing(3)
        self.list.currentItemChanged.connect(self.open_item)
        side_box.addWidget(self.list)
        side.setLayout(side_box)

        self.page = QWidget(objectName="page")
        self.box = QVBoxLayout(self.page)
        self.box.setContentsMargins(32, 28, 32, 32)
        self.box.setSpacing(20)
        body, row = QWidget(), QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        for part in (nav, side):
            row.addWidget(part)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.page)
        row.addWidget(scroll, 1)

        self.known, self.saved, self.wanted, self.opened, self.before = (
            {},
            {},
            {},
            set(),
            None,
        )
        self.bar, bar_box = QFrame(objectName="bar"), QHBoxLayout()
        bar_box.setContentsMargins(24, 14, 32, 14)
        bar_box.setSpacing(12)
        self.bar_text = label("")
        self.bar_back = button("Discard", self.go_back)
        self.bar_apply = button(
            "Back up and apply", lambda: self.apply(self.wanted), "main"
        )
        bar_box.addWidget(self.bar_text, 1)
        bar_box.addWidget(self.bar_back)
        bar_box.addWidget(self.bar_apply)
        self.bar.setLayout(bar_box)
        self.bar.hide()
        outer = QVBoxLayout()
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addLayout(row, 1)
        outer.addWidget(self.bar)
        body.setLayout(outer)
        self.setCentralWidget(body)
        self.reload()

    # --- helpers

    def fill(self, *parts):
        """Replace the page on the right. A tuple becomes a row of buttons."""

        def clear(layout):
            while item := layout.takeAt(0):
                if item.layout():
                    clear(item.layout())
                elif item.widget():
                    item.widget().hide()
                    item.widget().deleteLater()

        clear(self.box)
        for part in filter(None, parts):
            if isinstance(part, tuple):
                row = QHBoxLayout()
                row.setSpacing(12)
                for widget in part:
                    row.addWidget(widget)
                row.addStretch()
                self.box.addLayout(row)
            else:
                self.box.addWidget(part)
        self.box.addStretch()

    def start(self, function, *args, done, failed):
        work = Work(function, *args)
        self.works.add(work)
        work.done.connect(done)
        work.failed.connect(failed)
        work.finished.connect(lambda: self.works.discard(work))
        work.start()

    def lock(self, busy):
        for widget in (self.add, self.list, *self.nav.values()):
            widget.setDisabled(busy)

    def switch(self, mode):
        self.mode = mode
        self.head.setText(mode)
        self.list.setAccessibleName(mode)
        self.add.setVisible(mode == "Accounts")
        if mode == "Accounts":
            self.reload()
        else:
            self.load_programs()

    def open(self, entry):
        if isinstance(entry, str):
            self.show_program(entry)
        elif "out" in entry:
            self.show_mailbox(entry)
        else:
            self.show_account(entry)

    def open_item(self, item):
        if item:
            self.open(item.data(Qt.ItemDataRole.UserRole))

    def set_list(self, rows, chosen=0):
        """Fill the list in the middle with (entry, name, state, is it a problem)."""
        self.list.blockSignals(True)
        self.list.clear()
        for entry, name, state, problem in rows:
            item, row, text = QListWidgetItem(), QWidget(), QVBoxLayout()
            item.setData(Qt.ItemDataRole.UserRole, entry)
            item.setData(Qt.ItemDataRole.AccessibleTextRole, f"{name}, {state}")
            item.setSizeHint(QSize(0, 76))
            text.setContentsMargins(16, 12, 16, 12)
            text.setSpacing(2)
            status = label(state, "dim")
            if problem:
                status.setStyleSheet("color: #FF9999")
            title = label(name, "head")
            title.setWordWrap(False)
            title.ensurePolished()
            title.setText(
                title.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, 280)
            )
            text.addWidget(title)
            text.addWidget(status)
            row.setLayout(text)
            row.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.list.addItem(item)
            self.list.setItemWidget(item, row)
        self.list.blockSignals(False)
        self.list.setCurrentRow(chosen)

    # --- list and details

    def reload(self, select=None):
        def find():
            return [
                account
                for module in (core, online, mail_accounts)
                for account in module.list_accounts()
            ]

        self.start(
            find,
            done=lambda found: self.show_list(found, select),
            failed=self.show_error,
        )

    def show_list(self, found, select):
        if self.mode != "Accounts":
            return
        rows = []
        for account in found:
            state = "Connected" if account["online"] else "Not connected"
            is_mail = "out" in account
            empty = is_empty(account)
            if empty:
                state = "Attention: no data received"
            faulty = not empty and is_mail and mail_accounts.problem(account["out"])
            if faulty:
                state = "Attention: check sending"
            rows.append((account, account["name"], state, bool(empty or faulty)))
        self.set_list(
            rows, next((i for i, a in enumerate(found) if a["id"] == select), 0)
        )
        if not found:
            self.fill(
                label("No account yet", "title"),
                label(
                    "Add your Nextcloud, a Google or Microsoft account or a mailbox to"
                    " use it in the KDE programs.",
                    "dim",
                ),
            )

    def show_account(self, account):
        own, service, server = account["own"], account["service"], account["server"]
        nextcloud, empty = service == "Nextcloud", is_empty(account)
        if nextcloud:
            login = urllib.parse.urlsplit(server).netloc or "No address set"
        else:
            login = f"{service}, signed in as {server or 'nobody'}"
        calendars = amount(account["CalDav"], "calendar", "calendars")
        books = amount(account["CardDav"], "address book", "address books")
        mail = amount(account["Mail"], "folder", "folders")
        events = amount(account["CalDavEntries"], "entry", "entries")
        people = amount(account["CardDavEntries"], "entry", "entries")
        messages = amount(account["MailEntries"], "message", "messages")
        why = "the saved password" if nextcloud else "the sign-in"

        def sign_in_again():
            if nextcloud:
                self.ask_server(server, account)
            elif service == "Google":
                self.google(account)
            else:
                self.microsoft(online.microsoft_again, account["id"])

        if own:
            buttons = self.own_buttons(account, "Sign in again", sign_in_again)
        elif empty and nextcloud:
            buttons = (button("Reconnect", lambda: self.ask_server(server), "main"),)
        else:
            buttons = None
        self.fill(
            label(account["name"], "title"),
            label(login, "dim"),
            empty
            and label(
                f"No data has arrived. Usually {why} is no longer valid.", "alert"
            ),
            not empty
            and not account["online"]
            and label(
                "The account is not connected. What you see is what has already"
                " arrived.",
                "alert",
            ),
            not own
            and label(
                "This account was not created here. It is only shown and never"
                " changed.",
                "info",
            ),
            label("What this account provides", "dim"),
            service == "Microsoft"
            and pair(
                "Email", f"{mail}, {messages}\n{seen_in('kmail', 'merkuro-calendar')}"
            ),
            pair(
                "Calendars and tasks",
                f"{calendars}, {events}\n{seen_in('korganizer', 'merkuro-calendar')}",
            ),
            pair(
                "Contacts",
                f"{books}, {people}\n"
                + seen_in("kaddressbook", "kmail", "merkuro-calendar"),
            ),
            buttons,
        )

    def own_buttons(self, account, text, action):
        return (
            button("Synchronize now", lambda: self.synchronize(account)),
            button(text, action),
            button("Remove account", lambda: self.remove(account), "danger"),
        )

    def show_mailbox(self, account):
        own, out = account["own"], account["out"]
        trouble = mail_accounts.problem(out)
        if trouble:
            trouble = f"Sending will probably fail with these settings. {trouble}"
            if not own:
                trouble += (
                    "\nYou can change this in KMail's settings, under Accounts,"
                    " Sending."
                )
        mail = amount(account["folders"], "folder", "folders")
        messages = amount(account["messages"], "message", "messages")

        def door(server):
            safety = mail_accounts.ENCRYPTION.get(server["tls"], "no encryption")
            return f"{server['host']}, port {server['port']} with {safety}"

        self.fill(
            label(account["name"], "title"),
            label(f"Email, signed in as {account['user']}", "dim"),
            not account["folders"]
            and label(
                "No folders have arrived. Usually the saved password is no longer"
                " valid.",
                "alert",
            ),
            trouble and label(trouble, "alert"),
            not own
            and label(
                "This account was not created here. It is only shown and never"
                " changed.",
                "info",
            ),
            label("What this account provides", "dim"),
            pair(
                "Inbox (IMAP)",
                f"{mail}, {messages}\n{door(account['in'])}\n"
                + seen_in("kmail", "merkuro-calendar"),
            ),
            pair(
                "Sending (SMTP)",
                (door(out) if out else "not set up") + "\nused by KMail",
            ),
            own
            and self.own_buttons(
                account, "Change password", lambda: self.ask_password(account)
            ),
        )

    def show_error(self, text):
        self.lock(False)
        back = "Back to the accounts" if self.mode == "Accounts" else "Try again"
        self.fill(
            label("That did not work", "title"),
            label(text, "alert"),
            (button(back, lambda: self.switch(self.mode)),),
        )

    def synchronize(self, account):
        self.wait("Synchronizing", "New data is being fetched.")

        def after(_):
            if "out" in account:
                self.check_mail(account["id"])
            else:
                self.check(account["id"], {kind: account[kind] for kind in core.KINDS})

        self.start(core.synchronize, account["id"], failed=self.show_error, done=after)

    def remove(self, account):
        question = QMessageBox(
            QMessageBox.Icon.Question,
            "Remove account",
            f"Remove {account['name']} from this computer?",
            parent=self,
        )
        is_mail, service = "out" in account, account.get("service")
        if is_mail:
            text = (
                "Mailbox, sending and sender disappear from KMail. All email stays on"
                " the server."
            )
        elif service == "Nextcloud":
            text = (
                "Calendars and contacts disappear from all programs. They stay in your"
                " Nextcloud."
            )
        else:
            text = (
                "All data of this account disappears from the programs. It stays at"
                f" {service}. You can delete the access you granted in your {service}"
                " account afterwards."
            )
        question.setInformativeText(text)
        keep = question.addButton("Keep", QMessageBox.ButtonRole.RejectRole)
        yes = question.addButton("Remove", QMessageBox.ButtonRole.DestructiveRole)
        question.setDefaultButton(keep)
        question.setEscapeButton(keep)
        question.exec()
        if question.clickedButton() is not yes:
            return
        self.wait("Removing the account", "")
        if service == "Nextcloud":
            self.start(
                core.remove, account["id"], done=self.removed, failed=self.show_error
            )
        else:
            module = mail_accounts if is_mail else online
            self.start(
                module.remove,
                account["id"],
                done=lambda _: self.removed(True),
                failed=self.show_error,
            )

    def removed(self, revoked):
        self.lock(False)
        self.reload()
        if not revoked:
            QMessageBox.information(
                self,
                core.APP,
                "The account is removed. Its access on the server could not be deleted."
                " You find it in your Nextcloud under Settings, Security as “Account"
                " Center”, or “Konten-Zentrale” if it is older.",
            )

    # --- programs

    def load_programs(self):
        if self.changes():  # keep what the user has not applied yet
            self.list_programs()
        else:
            self.start(programs.load, done=self.loaded, failed=self.show_error)

    def loaded(self, found):
        self.known, self.saved, self.opened = found
        self.wanted = deepcopy(self.saved)
        self.list_programs()

    def list_programs(self):
        if self.mode == "Programs":
            rows = [
                (p, spec["name"], spec["about"], False)
                for p, spec in programs.PROGRAMS.items()
                if p in self.wanted
            ]
            rows += [
                (p, mail_programs.TARGETS[p], "Email", False)
                for p in mail_programs.installed()
            ]
            self.set_list(rows)

    def show_mail_program(self, program):
        self.fill(
            label(mail_programs.TARGETS[program], "title"),
            label("Looking for the accounts of your mail programs.", "dim"),
        )

        def if_chosen(function, *args):
            item = self.list.currentItem()
            if self.mode != "Programs" or not item:
                return
            if item.data(Qt.ItemDataRole.UserRole) == program:
                function(*args)

        self.start(
            mail_programs.load,
            program,
            done=lambda found: if_chosen(self.show_mail, program, *found),
            failed=lambda text: if_chosen(self.show_error, text),
        )

    def show_program(self, program):
        if program in mail_programs.TARGETS:
            self.show_mail_program(program)
            return
        spec, state = programs.PROGRAMS[program], self.wanted[program]
        mine = {
            number: folder
            for number, folder in self.known.items()
            if folder["kinds"] & set(spec["defaults"])
        }
        rows, boxes, form = [], {}, QFormLayout()

        def show(number, on):
            if on:
                state["visible"].add(number)
            else:
                state["visible"].discard(number)
            self.show_changes()

        def choose(kind, number):
            state["defaults"][kind] = number
            if number is not None:
                # What is created there should also be seen.
                boxes[number].setChecked(True)
            self.show_changes()

        for number, folder in mine.items():
            row, boxes[number] = tick(
                folder["name"],
                folder["source"] + ("" if folder["writable"] else ", read only"),
            )
            boxes[number].setChecked(number in state["visible"])
            boxes[number].toggled.connect(lambda on, number=number: show(number, on))
            rows.append(row)
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(20)
        form.setVerticalSpacing(12)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignVCenter)
        for kind, number in state["defaults"].items():
            select = QComboBox()
            select.setMinimumWidth(340)
            select.addItem("Not set", None)
            for at, folder in mine.items():
                if kind in folder["kinds"] and folder["writable"]:
                    select.addItem(f"{folder['name']}, {folder['source']}", at)
            select.setCurrentIndex(max(0, select.findData(number)))
            select.currentIndexChanged.connect(
                lambda _, select=select, kind=kind: choose(kind, select.currentData())
            )
            name = QLabel(NEW[kind])
            name.setBuddy(select)
            name.setMinimumHeight(44)
            form.addRow(name, select)
        defaults = QWidget()
        defaults.setLayout(form)
        books = programs.CONTACT in spec["defaults"]
        self.fill(
            label(spec["name"], "title"),
            program in self.opened
            and label(
                f"{spec['name']} is open. Close it before you apply changes.", "info"
            ),
            label(
                "Show these address books" if books else "Show these calendars", "head"
            ),
            *rows,
            label("New entries go here", "head"),
            defaults,
            spec["hint"] and label(spec["hint"], "dim"),
        )

    def changes(self):
        """What differs from the stored settings, in words."""
        texts = []
        for program, state in self.wanted.items():
            name, old = programs.PROGRAMS[program]["name"], self.saved[program]
            for number in sorted(state["visible"] ^ old["visible"]):
                verb = "show" if number in state["visible"] else "hide"
                texts.append(f"{name}: {verb} “{self.known[number]['name']}”")
            for kind, number in state["defaults"].items():
                if number == old["defaults"][kind]:
                    continue
                place = "not set"
                if number is not None:
                    place = f"in “{self.known[number]['name']}”"
                texts.append(f"{name}: {NEW[kind]} {place}")
        return texts

    def show_changes(self):
        texts = self.changes()
        if texts:
            self.before = None
            head = amount(len(texts), "change", "changes") + " not applied yet"
            shown = (
                texts if len(texts) <= 5 else texts[:4] + [f"and {len(texts) - 4} more"]
            )
            self.bar_text.setText("\n".join([head, *shown]))
        elif self.before:
            self.bar_text.setText("Applied. The previous settings are backed up.")
        self.bar_back.setText("Discard" if texts else "Undo")
        self.bar_apply.setVisible(bool(texts))
        self.bar.setVisible(bool(texts or self.before))

    def go_back(self):
        """Discard, or undo once the changes have been applied."""
        if self.before:
            self.apply(self.saved | self.before, undo=True)
        else:
            self.wanted = deepcopy(self.saved)
            self.redraw()

    def redraw(self):
        self.show_changes()
        if self.mode == "Programs" and self.list.currentItem():
            self.show_program(self.list.currentItem().data(Qt.ItemDataRole.UserRole))

    def apply(self, wanted, undo=False):
        changed = {
            p: deepcopy(state) for p, state in wanted.items() if state != self.saved[p]
        }
        old = {p: self.saved[p] for p in changed}
        parts = (self.page, self.bar)

        def finish(error=None):
            self.lock(False)
            for part in parts:
                part.setEnabled(True)
            if error:
                QMessageBox.warning(self, core.APP, error)
            else:
                self.saved |= changed
                self.wanted = deepcopy(self.saved)
                self.before = None if undo else old
            self.redraw()

        self.lock(True)
        for part in parts:
            part.setEnabled(False)
        self.start(
            programs.apply, changed, self.known, done=lambda _: finish(), failed=finish
        )

    # --- accounts of other mail programs

    def show_mail(self, program, there, others):
        name, rows, boxes = mail_programs.TARGETS[program], [], []

        def chosen():
            return [account for account, box in zip(others, boxes) if box.isChecked()]

        go = button(
            "Take over selected", lambda: self.take_over(program, chosen()), "main"
        )
        go.setEnabled(False)
        for account in others:
            about = f"from {account['from']}"
            if account["browser"]:
                about += ", signed in through the browser there"
            row, box = tick(account["address"], about)
            box.toggled.connect(lambda: go.setEnabled(bool(chosen())))
            rows.append(row)
            boxes.append(box)
        text = "There are no more accounts there."
        if rows:
            text = (
                "Servers, name and the saved password are taken over after the sign-in"
                " has been checked at the provider. Your email is on the server and"
                f" then also appears in {name}. Nothing changes in the other programs."
            )
        self.fill(
            label(name, "title"),
            mail_programs.is_open(program)
            and label(
                f"{name} is open. Quit it before you take over accounts.", "info"
            ),
            label("Accounts from other mail programs", "head"),
            *rows,
            label(text, "dim"),
            rows and (go,),
            there
            and pair(f"Already in {name}", "\n".join(a["address"] for a in there)),
        )

    def take_over(self, program, accounts, typed=None):
        if mail_programs.is_open(program):
            QMessageBox.warning(
                self,
                core.APP,
                f"{mail_programs.TARGETS[program]} is open. Quit it and click again.",
            )
            return
        self.cancel = threading.Event()  # set when the window is closed
        jobs = [(a, (typed or {}).get(a["address"], "")) for a in accounts]

        def show(number, address):
            self.wait(
                f"Taking over account {number} of {len(accounts)}",
                f"{address}\nThe sign-in is being checked. If KWallet or the keyring"
                " asks, please unlock it.",
            )

        with suppress(TypeError):  # nothing connected yet
            self.progress.disconnect()
        self.progress.connect(show)
        show(1, accounts[0]["address"])
        self.start(
            mail_programs.take_all,
            program,
            jobs,
            self.cancel,
            self.progress.emit,
            done=lambda failed: self.taken(program, len(accounts), failed),
            failed=self.show_error,
        )

    def taken(self, program, count, failed):
        name, parts, fields = mail_programs.TARGETS[program], [], {}
        for account, text in failed:
            fields[account["address"]] = field = self.secret()
            parts += [
                pair(account["address"], text),
                self.form((f"Password for {account['address']}", field)),
            ]
        arrived = "The messages are fetched in the background."
        if program != "kmail":
            arrived = f"You will find them at the next start of {name}."
        good, buttons = count - len(failed), [button("Done", self.redraw)]

        def again():
            typed = {address: field.text() for address, field in fields.items()}
            self.take_over(program, [account for account, _ in failed], typed)

        if failed:
            buttons.insert(0, button("Try again", again, "main"))
        self.lock(False)
        self.fill(
            label("Not everything taken over yet" if failed else "Taken over", "title"),
            good
            and label(
                f"{amount(good, 'account is', 'accounts are')} now in {name}."
                f" {arrived}",
                "info",
            ),
            *parts,
            failed
            and label(
                "If you enter nothing, the saved password is tried again.", "dim"
            ),
            tuple(buttons),
        )

    # --- adding an account

    def wait(self, title, text):
        self.lock(True)
        self.fill(label(title, "title"), label(text, "info") if text else None)

    def step(self, number):
        return label(
            f"Step {number - 1} of 2" if self.renewing else f"Step {number} of 3", "dim"
        )

    def ask_kind(self):
        self.renewing = None
        self.lock(True)
        missing = online.unsupported()
        self.fill(
            self.step(1),
            label("Which account do you want to add?", "title"),
            button(
                "Nextcloud\nCalendars, tasks and contacts", self.ask_server, "choice"
            ),
            "Google" not in missing
            and button(
                "Google\nCalendars, tasks and contacts", self.ask_google, "choice"
            ),
            "Microsoft" not in missing
            and button(
                "Microsoft\nEmail, calendars, tasks and contacts",
                self.ask_microsoft,
                "choice",
            ),
            button("Email\nany mailbox with IMAP", self.ask_address, "choice"),
            missing
            and label(
                f"Your version of KDE cannot sign in to {' and '.join(missing)} yet.",
                "dim",
            ),
            (button("Cancel", self.stop),),
        )

    def ask_server(self, server="", renewing=None):
        self.renewing = renewing
        self.lock(True)
        field = QLineEdit(server.removeprefix("https://"))
        field.setPlaceholderText("cloud.example.org")
        field.setAccessibleName("Address of your Nextcloud")
        field.setMaximumWidth(560)

        def go():
            self.sign_in(field.text())

        field.returnPressed.connect(go)
        self.fill(
            self.step(2),
            label("Sign in again" if renewing else "Connect to Nextcloud", "title"),
            label("Address of your Nextcloud"),
            field,
            label(
                "You sign in on the page of your Nextcloud in the browser. The Account"
                " Center never sees your password. It gets an access of its own, which"
                " you can revoke in Nextcloud at any time.",
                "dim",
            ),
            (
                button("Sign in with the browser", go, "main"),
                button("Cancel", self.stop),
            ),
        )
        field.setFocus()

    def sign_in(self, text):
        try:
            server = core.clean_url(text)
        except core.AccountError as error:
            QMessageBox.warning(self, core.APP, str(error))
            return
        self.cancel = threading.Event()
        self.waiting("Contacting Nextcloud.")
        cancel = self.cancel
        self.start(
            core.login_start,
            server,
            failed=self.unless(cancel, self.show_error),
            done=self.unless(cancel, lambda flow: self.confirm(cancel, *flow)),
        )

    def unless(self, cancel, function):
        return lambda value: None if cancel.is_set() else function(value)

    def waiting(self, text):
        self.fill(
            self.step(2),
            label("Connect to Nextcloud", "title"),
            label(text, "info"),
            (button("Cancel", self.stop),),
        )

    def confirm(self, cancel, page, endpoint, token):
        QDesktopServices.openUrl(QUrl(page))
        self.waiting(
            "The browser is open. Confirm the access there, then it continues here by"
            " itself."
        )
        self.start(
            core.login_wait,
            endpoint,
            token,
            cancel,
            failed=self.unless(cancel, self.show_error),
            done=lambda access: self.signed_in(cancel, access),
        )

    def signed_in(self, cancel, access):
        if not access:
            return
        if cancel.is_set():  # confirmed in the very moment of cancelling
            self.start(core.revoke, *access, done=lambda _: None, failed=lambda _: None)
            return
        self.access = access
        self.waiting("Signed in. Looking for calendars and contacts.")
        self.start(
            core.discover,
            *access,
            done=self.unless(cancel, self.choose),
            failed=self.unless(cancel, self.give_up),
        )
        self.activateWindow()

    def give_up(self, text):
        self.drop_access()
        self.show_error(text)

    def choose(self, found):
        calendars = amount(found["CalDav"], "calendar", "calendars")
        books = amount(found["CardDav"], "address book", "address books")
        boxes = {
            "CalDav": QCheckBox(f"Calendars and tasks: {calendars}"),
            "CardDav": QCheckBox(f"Contacts: {books}"),
        }

        def chosen():
            return {kind: found[kind] for kind, box in boxes.items() if box.isChecked()}

        go = button("Set up account", lambda: self.create(chosen()), "main")
        for kind, box in boxes.items():
            box.setChecked(found[kind] > 0)
            box.toggled.connect(lambda: go.setEnabled(bool(chosen())))
        go.setEnabled(any(found.values()))
        self.fill(
            self.step(3),
            label("This was found", "title"),
            *boxes.values(),
            (go, button("Cancel", self.stop)),
        )

    def create(self, expected):
        access, self.access = self.access, None
        self.wait(
            "Setting up the account",
            "If KWallet asks, please unlock it. The access is saved there.",
        )
        old = self.renewing
        work = (core.renew, old["id"]) if old else (core.create,)

        def failed(text):
            # After signing in again KWallet may already hold the new access.
            self.access = None if old else access
            self.give_up(text)

        self.start(
            *work,
            *access,
            list(expected),
            done=lambda account: self.check(account, expected),
            failed=failed,
        )

    def check(self, account, expected):
        self.wait("Fetching data", "This can take one or two minutes the first time.")
        self.start(
            core.wait_for_data,
            account,
            expected,
            done=lambda got: self.finished(account, expected, got),
            failed=self.show_error,
        )

    def finished(self, account, expected, got):
        self.lock(False)
        self.reload(account)
        if any(got[kind] < count for kind, count in expected.items()):
            QMessageBox.warning(
                self,
                core.APP,
                "The account is created, but not everything has arrived yet. Try"
                " “Synchronize now” in a few minutes.",
            )

    # --- adding Google and Microsoft

    def ask_google(self):
        self.fill(
            self.step(2),
            label("Connect to Google", "title"),
            label("A window of KDE does the sign-in. This is how it continues there:"),
            label(
                "1. Click the button next to the account name and sign in to Google in"
                " the browser.\n2. Back in the window, tick the calendars and task"
                " lists you want.\n3. Close the window with “OK”.",
                "info",
            ),
            label(
                "The Account Center never sees your password. You set up email from"
                " Google under “Email”, with an app password from your Google account.",
                "dim",
            ),
            (
                button("Open sign-in window", self.google, "main"),
                button("Cancel", self.stop),
            ),
        )

    def google(self, account=None):
        self.cancel = cancel = threading.Event()
        self.lock(True)
        self.fill(
            None if account else self.step(3),
            label("Sign in to Google", "title"),
            label(
                "KDE's window opens in a moment. Click the button next to the account"
                " name, sign in with the browser and close the window with “OK”. Then"
                " it continues here by itself.",
                "info",
            ),
            (button("Cancel", self.give_up_online),),
        )
        self.start(
            online.google,
            cancel,
            account and account["id"],
            done=self.signed_in_online,
            failed=self.show_error,
        )

    def ask_microsoft(self, typed=("", "", ""), trouble=""):
        name, address, client = (
            QLineEdit(typed[0] or mail_accounts.default_name()),
            QLineEdit(typed[1]),
            QLineEdit(typed[2]),
        )
        address.setPlaceholderText("anna@outlook.com")
        client.setPlaceholderText("12345678-aaaa-bbbb-cccc-1234567890ab")

        def go():
            person = name.text().strip(), address.text().strip(), client.text().strip()
            self.microsoft(
                online.microsoft,
                *person,
                failed=lambda text: self.ask_microsoft(person, text),
            )

        for field in (name, address, client):
            field.returnPressed.connect(go)
        self.fill(
            self.step(2),
            label("Connect to Microsoft", "title"),
            trouble and label(trouble, "alert"),
            mail_accounts.is_open()
            and label("KMail is open. Close it before you set up the account.", "info"),
            label(
                "KDE has no approval of its own at Microsoft. So you create an app"
                " registration yourself, once and free of charge, and enter its number"
                " here. With a company account, your IT department may have to"
                " approve it."
            ),
            (
                button(
                    "Open guide", lambda: QDesktopServices.openUrl(QUrl(online.GUIDE))
                ),
            ),
            self.form(
                ("Your name as recipients see it", name),
                ("Email address", address),
                ("Application (client) ID of your app registration", client),
            ),
            label(
                "The browser then opens for the sign-in at Microsoft. The Account"
                " Center never sees your password.",
                "dim",
            ),
            (
                button("Sign in with the browser", go, "main"),
                button("Cancel", self.stop),
            ),
        )
        (address if name.text() else name).setFocus()

    def microsoft(self, function, *args, failed=None):
        """Run one of the two sign-ins at Microsoft."""
        self.cancel = cancel = threading.Event()
        self.lock(True)
        self.fill(
            failed and self.step(3),
            label("Sign in to Microsoft", "title"),
            label(
                "The browser opens in a moment. Sign in there and allow the access,"
                " then it continues here by itself. If KWallet asks, please unlock it.",
                "info",
            ),
            (button("Cancel", self.give_up_online),),
        )
        self.start(
            function,
            cancel,
            *args,
            done=self.signed_in_online,
            failed=failed or self.show_error,
        )

    def give_up_online(self):
        self.cancel.set()
        self.wait("Cancelling the sign-in", "")

    def signed_in_online(self, account):
        if account:
            self.activateWindow()
            self.check(account, online.expected(account))
        else:  # cancelled, and an unfinished account is gone by now
            self.lock(False)
            self.reload()

    # --- adding a mailbox

    def form(self, *rows):
        """Input fields with their names above them: (name, field)."""
        widget, box = QWidget(), QVBoxLayout()
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(6)
        for name, field in rows:
            title = QLabel(name)
            title.setBuddy(field)
            field.setAccessibleName(name)
            field.setMaximumWidth(560)
            box.addWidget(title)
            box.addWidget(field)
            box.addSpacing(10)
        widget.setLayout(box)
        return widget

    def secret(self):
        field = QLineEdit()
        field.setEchoMode(QLineEdit.EchoMode.Password)
        return field

    def ask_address(self, typed=("", "")):
        name, address, password = (
            QLineEdit(typed[0] or mail_accounts.default_name()),
            QLineEdit(typed[1]),
            self.secret(),
        )
        address.setPlaceholderText("anna@example.org")

        def go():
            person = name.text().strip(), address.text().strip(), password.text()
            try:
                mail_accounts.split_address(person[1])
                if not all(person):
                    raise core.AccountError("Please fill in all three fields.")
            except core.AccountError as error:
                QMessageBox.warning(self, core.APP, str(error))
                return
            self.cancel = cancel = threading.Event()
            self.fill(
                self.step(2),
                label("Connect an email account", "title"),
                label("Looking for the servers of your mailbox.", "info"),
                (button("Cancel", self.stop),),
            )

            def found(servers):
                self.ask_servers(person, servers)

            self.start(
                mail_accounts.discover,
                person[1],
                done=self.unless(cancel, found),
                failed=self.unless(cancel, self.show_error),
            )

        for field in (name, address, password):
            field.returnPressed.connect(go)
        self.fill(
            self.step(2),
            label("Connect an email account", "title"),
            mail_accounts.is_open()
            and label("KMail is open. Close it before you set up the account.", "info"),
            self.form(
                ("Your name as recipients see it", name),
                ("Email address", address),
                ("Password of the mailbox", password),
            ),
            label(
                "Next, the servers are looked up at the provider and in Mozilla's"
                " directory for mail programs. Only the part after the @ is sent for"
                " that. The password is only stored in KWallet.",
                "dim",
            ),
            (button("Continue", go, "main"), button("Cancel", self.stop)),
        )
        (address if name.text() else name).setFocus()

    def ask_servers(self, person, servers, trouble=""):
        """Show what was found before the password goes anywhere.

        Everything can be corrected.
        """
        fields, usual = {}, {"in": 993, "out": 465}
        complete = servers["in"] and servers["out"]
        for way, port in usual.items():
            server = servers[way] or {"host": "", "port": port, "tls": "SSL"}
            host, number, tls = (
                QLineEdit(server["host"]),
                QLineEdit(str(server["port"])),
                QComboBox(),
            )
            host.setPlaceholderText("mail.example.org")
            number.setValidator(QIntValidator(1, 65535, number))
            number.setFixedWidth(90)
            for key, text in mail_accounts.ENCRYPTION.items():
                tls.addItem(text, key)
            tls.setCurrentIndex(max(0, tls.findData(server["tls"])))
            tls.setFixedWidth(150)
            fields[way] = host, number, tls
        user = QLineEdit(servers["user"])

        def go():
            chosen = {"user": user.text().strip()}
            for way, (host, number, tls) in fields.items():
                chosen[way] = {
                    "host": host.text().strip(),
                    "port": int(number.text() or 0),
                    "tls": tls.currentData(),
                }
            self.wait(
                "Setting up the account",
                "Both servers are being checked. If KWallet asks, please unlock it.",
            )
            self.start(
                mail_accounts.create,
                *person[:2],
                person[2],
                chosen,
                done=self.check_mail,
                failed=lambda text: self.ask_servers(person, chosen, text),
            )

        def line(way, title):
            widget, box, row = QWidget(), QVBoxLayout(), QHBoxLayout()
            box.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(12)
            for field, name in zip(fields[way], ("Server", "Port", "Encryption")):
                field.setAccessibleName(f"{title}: {name}")
                row.addWidget(field)
            box.addWidget(label(title, "head"))
            box.addLayout(row)
            widget.setLayout(box)
            return widget

        self.fill(
            self.step(3),
            label(
                "This was found" if complete else "Please complete the servers", "title"
            ),
            trouble and label(trouble, "alert"),
            not complete
            and not trouble
            and label(
                "Not everything could be found for this address. Your provider's help"
                " lists the details under IMAP and SMTP.",
                "info",
            ),
            line("in", "Inbox (IMAP)"),
            line("out", "Sending (SMTP)"),
            self.form(("User name", user)),
            label(
                "Only “Sign in and set up” sends your password, encrypted, to these two"
                " servers.",
                "dim",
            ),
            (
                button("Sign in and set up", go, "main"),
                button("Back", lambda: self.ask_address(person[:2])),
                button("Cancel", self.stop),
            ),
        )

    def ask_password(self, account):
        self.lock(True)
        password = self.secret()

        def go():
            if password.text():
                self.wait("Checking the password", "If KWallet asks, please unlock it.")
                self.start(
                    mail_accounts.renew,
                    account["id"],
                    password.text(),
                    done=self.check_mail,
                    failed=self.show_error,
                )

        password.returnPressed.connect(go)
        self.fill(
            label("Change password", "title"),
            label(account["name"], "dim"),
            self.form(("New password of the mailbox", password)),
            label(
                "It is first checked for receiving and sending and then saved in"
                " KWallet.",
                "dim",
            ),
            (button("Check and save", go, "main"), button("Cancel", self.stop)),
        )
        password.setFocus()

    def check_mail(self, account):
        self.wait(
            "Fetching email",
            "The folders come first. With a large mailbox, the messages keep arriving"
            " in the background.",
        )

        def finished(got):
            self.lock(False)
            self.reload(account)
            if not got["folders"]:
                QMessageBox.warning(
                    self,
                    core.APP,
                    "The account is created, but no folders have arrived yet. Try"
                    " “Synchronize now” in a few minutes.",
                )

        self.start(
            mail_accounts.wait_for_data, account, done=finished, failed=self.show_error
        )

    def stop(self):
        self.cancel.set()
        self.drop_access()
        self.lock(False)
        self.reload()

    def drop_access(self):
        """An access that is not used is deleted on the server again."""
        if self.access:
            access, self.access = self.access, None
            self.start(core.revoke, *access, done=lambda _: None, failed=lambda _: None)

    def closeEvent(self, event):
        if self.changes():
            question = QMessageBox(
                QMessageBox.Icon.Question,
                core.APP,
                "There are changes that have not been applied yet.",
                parent=self,
            )
            stay = question.addButton("Back", QMessageBox.ButtonRole.RejectRole)
            question.addButton("Discard", QMessageBox.ButtonRole.DestructiveRole)
            question.setDefaultButton(stay)
            question.setEscapeButton(stay)
            question.exec()
            if question.clickedButton() is stay:
                event.ignore()
                return
        self.cancel.set()
        self.drop_access()
        self.hide()
        for work in list(self.works):  # never stop halfway through creating an account
            work.wait()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setApplicationName(core.APP)
    app.setDesktopFileName("account-center")  # for the icon in the task bar
    dress(app)
    window = Window()
    window.show()
    sys.exit(app.exec())

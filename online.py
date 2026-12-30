"""Google and Microsoft accounts.

KDE's own account types sign in and fetch the data, this sets them up. No user
interface.
"""

import os
import re
import shutil
import subprocess
import time
from contextlib import suppress

from PyQt6.QtCore import QSettings

import mail_accounts
from core import (
    APP,
    MANAGER,
    WALLET,
    AccountError,
    call,
    contents,
    forget_password,
    new_account,
    open_wallet,
    own_accounts,
    read_password,
    require_own,
    restart,
    save_password,
)
from mail_accounts import read_setting, write_settings
from programs import config_path, split_list

GOOGLE_TYPE, GRAPH_TYPE, SEND_TYPE = (
    "akonadi_google_resource",
    "akonadi_graph_resource",
    "akonadi_graphmta_resource",
)
SERVICES = {GOOGLE_TYPE: "Google", GRAPH_TYPE: "Microsoft"}
BROKEN, NOT_CONFIGURED = 2, 3
GUIDE = (
    "https://github.com/mzilinski/akonadi-microsoft365/blob/main/docs/azure-setup.md"
)


def _set(account, **values):
    write_settings(f"{account}rc", "General", **values)


def _value(account, key):
    return read_setting(f"{account}rc", "General", key)


def _token(account):
    """Folder and key under which KDE keeps the sign-in in KWallet."""
    if account.startswith(GOOGLE_TYPE):
        return "Akonadi Google", _value(account, "Account")
    return GRAPH_TYPE, account


def list_accounts():
    result = []
    for account in call(MANAGER, "agentInstances"):
        service = SERVICES.get(call(MANAGER, "agentInstanceType", account))
        if service:
            works = call(MANAGER, "agentInstanceStatus", account) not in (
                BROKEN,
                NOT_CONFIGURED,
            )
            result.append(
                {
                    "id": account,
                    "name": call(MANAGER, "agentInstanceName", account),
                    "service": service,
                    "own": own_accounts().contains(f"{account}/server"),
                    "server": _value(
                        account, "Account" if service == "Google" else "Email"
                    ),
                    "client": _value(account, "ClientId"),
                    "online": works and call(MANAGER, "agentInstanceOnline", account),
                    **contents(account),
                }
            )
    return result


def unsupported():
    """Return the services that KDE's version on this computer cannot sign in to."""
    needed = {"Google": "akonadiagentconfigdialog", "Microsoft": GRAPH_TYPE}
    return [name for name, command in needed.items() if not shutil.which(command)]


def expected(account):
    """What has to arrive, as wait_for_data() wants it."""
    if account.startswith(GRAPH_TYPE):
        return {"Mail": 1, "CalDav": 1, "CardDav": 1}
    chosen = [
        entry
        for key in ("Calendars", "TaskLists")
        for entry in split_list(_value(account, key))
    ]
    return {"CalDav": len(chosen), "CardDav": 1}


def google(cancel, account=None):
    """Sign in through KDE's own window, for a new account or an own one again.

    Returns its id, None if cancelled.
    """
    new = account is None
    if new:
        account = new_account(GOOGLE_TYPE)
        own_accounts().setValue(f"{account}/server", "google")
        # KDE's default would only fetch changes when asked to.
        _set(account, EnableIntervalCheck="true")
    else:
        require_own(account)
    try:
        window = subprocess.Popen(["akonadiagentconfigdialog", account])
        while window.poll() is None and not cancel.wait(0.3):
            pass
        if window.poll() is None:
            window.terminate()
            window.wait()
        signed_in = bool(_value(account, "Account"))
    except OSError:
        signed_in = False
    if new and not signed_in:
        _delete(account)
    if cancel.is_set():
        return None
    if not signed_in:
        raise AccountError(
            "No Google account was signed in through KDE's window. Nothing has been"
            " set up."
        )
    call(MANAGER, "setAgentInstanceOnline", account, True)
    return account


def _wait_for_sign_in(account, cancel, seconds=1200):
    """The browser is open. Returns False if cancelled."""
    handle, end = open_wallet(), time.monotonic() + seconds
    while not call(WALLET, "hasEntry", handle, *_token(account), APP):
        if call(MANAGER, "agentInstanceStatus", account) == BROKEN:
            raise AccountError(
                "Microsoft did not accept the sign-in. Check the application ID and try"
                " again."
            )
        if time.monotonic() > end:
            raise AccountError("The sign-in was not confirmed in time.")
        if cancel.wait(1):
            return False
    # KDE now lists the folders, but would fetch what is in them only at its next
    # regular check.
    end = time.monotonic() + 30
    while (
        time.monotonic() < end
        and not contents(account)["Mail"]
        and not cancel.wait(0.5)
    ):
        pass
    call(MANAGER, "agentInstanceSynchronize", account)
    return True


def _next(kind):
    """The id Akonadi will give to the next account of this type."""
    settings = QSettings(config_path("akonadi/agentsrc"), QSettings.Format.IniFormat)
    return f"{kind}_{settings.value(f'InstanceCounters/{kind}/InstanceCounter', 0)}"


def microsoft(cancel, name, address, client):
    """Set up receiving, sending and sender.

    KDE then opens the browser for the sign-in. Returns the id, None if cancelled.
    """
    mail_accounts.split_address(address)
    if not name or not re.fullmatch(
        r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", client
    ):
        raise AccountError(
            "Please fill in all three fields. The application ID looks like this:"
            " 12345678-aaaa-bbbb-cccc-1234567890ab."
        )
    if any(
        a["service"] == "Microsoft" and a["server"].lower() == address.lower()
        for a in list_accounts()
    ):
        raise AccountError("This account is already set up.")
    mail_accounts.require_closed()
    own, account = own_accounts(), _next(GRAPH_TYPE)
    if account in call(MANAGER, "agentInstances"):
        raise AccountError("Akonadi could not create the account. Please try again.")
    # This one holds no data, so new_account() would not find it in the database.
    sender = call(MANAGER, "createAgentInstance", SEND_TYPE)
    uoid, transport = mail_accounts.new_numbers()
    try:
        # KDE signs in as soon as the account starts, so this has to be there before.
        _set(account, Email=address, ClientId=client)
        created = new_account(GRAPH_TYPE)
        own.setValue(f"{created}/server", "microsoft")
        own.setValue(f"{created}/sender", sender)
        own.setValue(f"{created}/identity", uoid)
        own.setValue(f"{created}/transport", transport)
        own.sync()
        if created != account:
            _delete(created)
            sender = None
            raise AccountError(
                "Akonadi could not create the account. Please try again."
            )
    except AccountError:
        if sender:
            call(MANAGER, "removeAgentInstance", sender)
        with suppress(FileNotFoundError):
            os.remove(config_path(f"{account}rc"))
        raise
    try:
        _set(sender, MasterResource=account)
        restart(sender, "Agent")
        title = f"Microsoft ({address})"
        call(MANAGER, "setAgentInstanceName", account, title)
        call(MANAGER, "setAgentInstanceName", sender, title)
        mail_accounts.add_sender(
            name,
            address,
            uoid,
            transport,
            name=title,
            identifier=SEND_TYPE,
            host=sender,
        )
        if _wait_for_sign_in(account, cancel):
            return account
    except AccountError:
        _delete(account)
        raise
    _delete(account)


def microsoft_again(cancel, account):
    """Take the old sign-in away, so that KDE opens the browser again.

    It comes back if there is no new one.
    """
    require_own(account)
    old, done = read_password(_token(account)), False

    # Makes KDE look for its sign-in again; a restart would wait until a running one is
    # finished.
    def reconnect():
        for online in (False, True):
            call(MANAGER, "setAgentInstanceOnline", account, online)

    forget_password(_token(account))
    try:
        reconnect()
        done = _wait_for_sign_in(account, cancel)
    finally:
        if old and not done:
            save_password(_token(account), old)
            reconnect()
    return account if done else None


def _delete(account):
    own, token = own_accounts(), _token(account)
    sender, uoid, transport = (
        own.value(f"{account}/{key}") for key in ("sender", "identity", "transport")
    )
    call(MANAGER, "removeAgentInstance", account)
    if sender:
        call(MANAGER, "removeAgentInstance", sender)
        mail_accounts.remove_sender(uoid, transport)
    own.remove(account)
    if token[1]:
        forget_password(token)


def remove(account):
    """Remove an own account with everything that belongs to it.

    What is stored at Google or Microsoft stays.
    """
    require_own(account)
    if account.startswith(GRAPH_TYPE):
        mail_accounts.require_closed()
    _delete(account)

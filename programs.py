"""Which calendars and address books the KDE programs show, and where new entries go.

No user interface.
"""

import os
import re
import shutil
import subprocess
import time

from PyQt6.QtDBus import QDBusConnection

from core import MANAGER, AccountError, call, data_path, query

EVENT, TODO, CONTACT = (
    "application/x-vnd.akonadi.calendar.event",
    "application/x-vnd.akonadi.calendar.todo",
    "text/directory",
)

# Every place is (file, group, key, style). Styles: "path" and "c" are the two ways KDE
# writes a folder in a list, "id" is the bare number. A default can have several places:
# all are written, the first one that is set is read.
PROGRAMS = {
    "korganizer": {
        "name": "KOrganizer",
        "about": "Calendars and tasks",
        "services": ("org.kde.korganizer", "org.kde.kontact"),
        "visible": ("korganizerrc", "GlobalCollectionSelection", "Selection", "path"),
        "defaults": {
            EVENT: [
                ("korganizerrc", "Calendar", "Default Event Calendar Path", "path")
            ],
            TODO: [("korganizerrc", "Calendar", "Default Todo Calendar Path", "path")],
        },
        "hint": "",
    },
    "kaddressbook": {
        "name": "KAddressBook",
        "about": "Contacts",
        "services": ("org.kde.kaddressbook", "org.kde.kontact"),
        "visible": ("kaddressbookrc", "CollectionViewCheckState", "Selection", "c"),
        "defaults": {
            CONTACT: [
                ("kaddressbookrc", "CollectionViewState", "Selection", "c"),
                ("kaddressbookrc", "CollectionViewState", "Current", "c"),
            ]
        },
        "hint": (
            "KAddressBook always puts new contacts into the address book selected last."
            " If you select another one there, that one is used from then on."
        ),
    },
    "merkuro": {
        "name": "Merkuro",
        "about": "Calendars and tasks",
        "services": ("kde.org.merkuro.calendar", "org.kde.merkuro.calendar"),
        "visible": (
            "merkuro.calendarrc",
            "GlobalCollectionSelection",
            "Selection",
            "c",
        ),
        "defaults": {
            EVENT: [
                ("kalendarrc", "Editor", "lastUsedEventCollection", "id"),
                ("merkuro.calendarrc", "Editor", "lastUsedEventCollection", "id"),
            ],
            TODO: [
                ("kalendarrc", "Editor", "lastUsedTodoCollection", "id"),
                ("merkuro.calendarrc", "Editor", "lastUsedTodoCollection", "id"),
            ],
        },
        "hint": (
            "Merkuro remembers the calendar used last. If you create something in"
            " another one there, that one is used from then on."
        ),
    },
}
COMMANDS = {
    "korganizer": "KOrganizer",
    "kaddressbook": "KAddressBook",
    "kmail": "KMail",
    "merkuro-calendar": "Merkuro",
}
ON_THIS_COMPUTER = ("akonadi_ical", "akonadi_contacts_", "akonadi_vcard")


def names(*commands):
    """The names of those programs that are installed, as a user reads them."""
    return [COMMANDS[command] for command in commands if shutil.which(command)]


def installed():
    present = names(*COMMANDS)
    return [program for program, spec in PROGRAMS.items() if spec["name"] in present]


def folders():
    """Return all calendars and address books in Akonadi.

    The result is {id: {name, source, kinds, writable, path}}.
    """
    rows = query(
        """
        SELECT c.id, c.parentId, c.remoteId, c.name, r.name, group_concat(m.name),
               (SELECT value FROM CollectionAttributeTable a
                WHERE a.collectionId = c.id AND a.type = ?),
               (SELECT ifnull(value, x'') FROM CollectionAttributeTable a
                WHERE a.collectionId = c.id AND a.type = ?)
        FROM CollectionTable c
        JOIN ResourceTable r ON r.id = c.resourceId
        LEFT JOIN CollectionMimeTypeRelation x ON x.Collection_id = c.id
        LEFT JOIN MimeTypeTable m ON m.id = x.MimeType_id
        WHERE c.isVirtual = 0
        GROUP BY c.id
        ORDER BY c.id
        """,
        b"ENTITYDISPLAY",
        b"AccessRights",
    )
    parents = {row[0]: (row[1], row[2] or "") for row in rows}
    sources, result = {}, {}
    for number, _, _, name, resource, mimes, display, rights in rows:
        kinds = {EVENT, TODO, CONTACT} & set((mimes or "").split(","))
        if not kinds:
            continue
        if resource not in sources:
            if resource.startswith("akonadi_birthdays"):
                sources[resource] = "from your contacts"
            elif resource.startswith(ON_THIS_COMPUTER):
                sources[resource] = "only on this computer"
            else:
                sources[resource] = call(MANAGER, "agentInstanceName", resource)
        shown = re.match(rb'\("((?:\\.|[^"\\])*)"', display or b"")
        shown = (
            re.sub(rb"\\(.)", rb"\1", shown[1]).decode(errors="replace")
            if shown
            else ""
        )
        # Same rule as Akonadi::EntityTreeModel::stableKeyForCollection: remote ids from
        # below the account down to the folder.
        chain, at = [], number
        while parents.get(at, (None,))[0]:
            chain.insert(0, parents[at][1].replace("%", "%25").replace("/", "%2F"))
            at = parents[at][0]
        result[number] = {
            "name": shown or name,
            "source": sources[resource],
            "kinds": kinds,
            "writable": rights is None or b"c" in rights or b"a" in rights,
            "path": f"r{resource}/{'/'.join(chain)}",
        }
    return result


def run_config_tool(tool, place, *args):
    file, group, key, _ = place
    done = subprocess.run(
        [tool, "--file", file, "--group", group, "--key", key, *args],
        capture_output=True,
        text=True,
    )
    if done.returncode:
        raise AccountError(f"The settings in {file} cannot be accessed.")
    return done.stdout.removesuffix("\n")


def split_list(text):
    return [
        re.sub(r"\\(.)", r"\1", part) for part in re.findall(r"(?:\\.|[^,\\])+", text)
    ]


def _number(entry, known):
    """Return the folder an entry means, in whichever style it is written.

    The result is None if there is no such folder.
    """
    if entry.startswith("r"):
        return next(
            (number for number, folder in known.items() if folder["path"] == entry),
            None,
        )
    digits = entry.removeprefix("c")
    return int(digits) if digits.isdigit() and int(digits) in known else None


def _entry(number, style, known):
    if style == "path":
        return known[number]["path"]
    return f"c{number}" if style == "c" else str(number)


def read(program, known):
    """{"visible": set of folder ids, "defaults": {kind: folder id or None}}"""
    spec, defaults = PROGRAMS[program], {}
    for kind, places in spec["defaults"].items():
        stored = (
            split_list(run_config_tool("kreadconfig6", place)) for place in places
        )
        found = (_number(entries[0], known) for entries in stored if entries)
        defaults[kind] = next((number for number in found if number is not None), None)
    visible = {
        _number(entry, known)
        for entry in split_list(run_config_tool("kreadconfig6", spec["visible"]))
    }
    return {"visible": visible - {None}, "defaults": defaults}


def on_bus(services):
    bus = QDBusConnection.sessionBus().interface()
    return any(bus.isServiceRegistered(service).value() for service in services)


def is_open(program):
    return on_bus(PROGRAMS[program]["services"])


def load():
    known = folders()
    present = installed()
    return (
        known,
        {p: read(p, known) for p in present},
        {p for p in present if is_open(p)},
    )


def config_path(file):
    return os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), file
    )


def back_up(files):
    now = f"{time.strftime('%Y-%m-%d_%H-%M-%S')}_{time.time_ns() % 10**6:06}"
    target = data_path("account-center", "backup", now)
    os.makedirs(target, mode=0o700)
    for file in files:
        if os.path.exists(config_path(file)):
            shutil.copy2(config_path(file), target)


def apply(wanted, known):
    """Write {program: state}.

    Nothing is written while one of the programs is open, because it would overwrite
    it on closing.
    """
    for program in wanted:
        if is_open(program):
            raise AccountError(
                f"{PROGRAMS[program]['name']} is open. Close it and click “Back up and"
                " apply” again."
            )
    specs = [PROGRAMS[program] for program in wanted]
    places = [spec["visible"] for spec in specs]
    places += [
        place
        for spec in specs
        for default in spec["defaults"].values()
        for place in default
    ]
    back_up({place[0] for place in places})
    for program, state in wanted.items():
        spec, now = PROGRAMS[program], read(program, known)
        if state["visible"] != now["visible"]:
            place = spec["visible"]
            # Entries for folders we do not show, such as a whole account, stay as they
            # are.
            stored = split_list(run_config_tool("kreadconfig6", place))
            entries = [
                entry
                for entry in stored
                if _number(entry, known) is None and entry != "x-1"
            ]
            entries += [
                _entry(number, place[3], known) for number in sorted(state["visible"])
            ]
            text = ",".join(re.sub(r"([\\,])", r"\\\1", entry) for entry in entries)
            run_config_tool("kwriteconfig6", place, text)
        for kind, number in state["defaults"].items():
            if number == now["defaults"][kind]:
                continue
            for place in spec["defaults"][kind]:
                value = (
                    "--delete" if number is None else _entry(number, place[3], known)
                )
                run_config_tool("kwriteconfig6", place, value)
        if read(program, known) != state:
            raise AccountError(
                f"The settings of {spec['name']} could not be saved completely."
            )

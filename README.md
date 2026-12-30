# Account Center

One window to set up online accounts for the KDE programs (KOrganizer, KAddressBook,
KMail, Merkuro).

- **Accounts:**
  - *Nextcloud* with calendars, tasks and contacts.
  - *Email* with IMAP and SMTP. The servers are found from the address and the sign-in is
    checked, then mailbox, sending and sender are created.
  - *Google* with calendars, tasks and contacts. A window of KDE does the sign-in.
  - *Microsoft* with email, calendars, tasks and contacts. You need an app registration of
    your own, which is free; the window links to the guide.
  - Accounts created elsewhere are only shown.
- **Programs:** Which calendars and address books KOrganizer, KAddressBook and Merkuro show,
  and where new entries go. Only installed programs are offered. Settings are only written
  while the program is closed. The previous files are kept in
  `~/.local/share/account-center/backup/`.
- **Mail programs** (under Programs: KMail, Mailspring and Geary): Take over email
  accounts from Thunderbird, KMail, Mailspring and Geary one by one, with servers, name
  and saved password. The sign-in is checked first, and the program they come from stays
  unchanged. Not taken over are POP3 accounts, local folders, signatures, further
  senders of an account and sign-ins through the browser (Google, Microsoft). For
  Google, an app password works instead. Geary keeps its passwords in the GNOME keyring,
  not in KWallet.

## Install

The packages are under [Releases](https://github.com/lindesbs/PIMMan/releases). They add
"Account Center" to the menu and the command `account-center`.

| System | Command |
| --- | --- |
| Arch, CachyOS, Manjaro | `sudo pacman -U account-center-*.pkg.tar.zst` |
| Debian 13 or newer | `sudo apt install ./account-center_*.deb` |
| Fedora, Red Hat 10 with EPEL and CRB | `sudo dnf install ./account-center-*.rpm` |
| Others with KDE PIM 6 | `chmod +x account-center-*.AppImage`, then start it |

- On Arch, `makepkg -si` with the `PKGBUILD` of the release builds the package yourself.
- The AppImage contains Python and Qt, but not the KDE programs. KDE PIM (Akonadi and
  kdepim-runtime), KWallet and NSS have to be installed, and libsecret for Geary.
- Google and Microsoft need parts of KDE that older versions do not have, for example the
  one in Debian 13. They are only offered where KDE supports them.

## Run from source

```bash
git clone https://github.com/lindesbs/PIMMan.git
cd PIMMan
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python main_window.py
```

The KDE parts have to be installed as for the AppImage. If the system's own PyQt6 and
cryptography are installed, `python3 main_window.py` is enough.

## Test

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python test_account_center.py
```

This takes about two minutes and runs a separate Akonadi and the real programs in
throw-away folders; your accounts and settings are not touched. Add the name of a part,
such as `geary`, to run only that one. The test needs KMail, KOrganizer, KAddressBook,
kwin, openssl and bubblewrap, and gnome-keyring for Geary. Mailspring and Geary are only
tested if they are installed.

## Release

Raise `pkgver` in [PKGBUILD](PKGBUILD) and push to `main`. GitHub then builds the packages
for Arch, Debian and Red Hat and the AppImage, installs and starts each of them, and
publishes the release. Pushes without a new version are only built and tried.

`make arch`, `make deb`, `make rpm` and `make appimage` build a package in `dist/`.

## Code

| File | Content |
| --- | --- |
| `main_window.py` | the window |
| `core.py` | Nextcloud, KWallet and Akonadi |
| `mail_accounts.py` | email accounts |
| `online.py` | Google and Microsoft |
| `programs.py` | settings of the KDE programs |
| `mail_programs.py` | accounts of other mail programs |
| `test_account_center.py` | the test |
| `packaging/`, `Makefile`, `PKGBUILD` | the packages |

The code follows PEP 8 and is formatted with `black` (default settings).

`~/.config/account-center/accounts.conf` lists the accounts created here, without
passwords. Only these accounts are ever changed. Passwords and sign-ins are only stored in
KWallet; passwords taken over into Mailspring or Geary are stored where those programs
keep them.

## License

[GPL-3.0-or-later](LICENSE)

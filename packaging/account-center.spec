# Built with "make rpm", which passes app_version and app_source.
Name:           account-center
Version:        %{app_version}
Release:        1
Summary:        Set up online accounts for the KDE programs
License:        GPL-3.0-or-later
URL:            https://github.com/lindesbs/PIMMan
BuildArch:      noarch
BuildRequires:  make
Requires:       akonadi-server kdepim-runtime kf6-kconfig kf6-kwallet nss
Requires:       python3 python3-cryptography python3-pyqt6-base qt6-qtsvg
Recommends:     libsecret

%description
One window to set up Nextcloud, Google, Microsoft and email accounts and to choose
which calendars and address books KOrganizer, KAddressBook and KMail use.

%install
make -C %{app_source} DESTDIR=%{buildroot} install

%files
%{_bindir}/account-center
%{_datadir}/account-center/
%{_datadir}/applications/account-center.desktop
%{_datadir}/icons/hicolor/scalable/apps/account-center.svg
%doc %{_datadir}/doc/account-center/
%license %{_datadir}/licenses/account-center/

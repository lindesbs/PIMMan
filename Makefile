# Builds the packages into dist/. The version is the one in PKGBUILD.
#   make arch | deb | rpm | appimage
NAME := account-center
VERSION := $(shell sed -n 's/^pkgver=//p' PKGBUILD)
ARCHIVE := $(NAME)-$(VERSION).tar.gz
SHARE = $(DESTDIR)/usr/share
SOURCES := core.py mail_accounts.py mail_programs.py main_window.py online.py programs.py

APPIMAGETOOL := https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage
APPIMAGETOOL_SUM := ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0
RUNTIME := https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64
RUNTIME_SUM := 2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d

.PHONY: install arch deb rpm appimage

install:
	install -Dm644 -t $(SHARE)/$(NAME) $(SOURCES) arrow.svg check.svg
	install -Dm755 packaging/account-center $(DESTDIR)/usr/bin/$(NAME)
	install -Dm644 -t $(SHARE)/applications packaging/account-center.desktop
	install -Dm644 -t $(SHARE)/icons/hicolor/scalable/apps packaging/account-center.svg
	install -Dm644 -t $(SHARE)/doc/$(NAME) README.md
	install -Dm644 -t $(SHARE)/licenses/$(NAME) LICENSE

# Also puts the source archive that PKGBUILD downloads into dist/, and a PKGBUILD that
# knows its checksum.
arch:
	mkdir -p dist
	git archive --prefix=$(NAME)-$(VERSION)/ -o dist/$(ARCHIVE) HEAD
	sum=$$(sha256sum dist/$(ARCHIVE) | cut -d' ' -f1) && \
		sed "s/^sha256sums=.*/sha256sums=($$sum)/" PKGBUILD > dist/PKGBUILD
	cd dist && BUILDDIR=$(CURDIR)/build SRCDEST=$(CURDIR)/dist PKGDEST=$(CURDIR)/dist \
		makepkg --nodeps --force

deb:
	mkdir -p build/deb/DEBIAN dist
	$(MAKE) install DESTDIR=build/deb
	sed 's/@VERSION@/$(VERSION)/' packaging/debian-control > build/deb/DEBIAN/control
	dpkg-deb --root-owner-group --build build/deb dist/$(NAME)_$(VERSION)_all.deb

rpm:
	mkdir -p dist
	rpmbuild -bb --define "_topdir $(CURDIR)/build/rpm" \
		--define "app_version $(VERSION)" --define "app_source $(CURDIR)" \
		packaging/account-center.spec
	cp build/rpm/RPMS/noarch/$(NAME)-$(VERSION)-*.rpm dist

# Contains Python, Qt and the Python packages, but not KDE PIM.
appimage: export UV_PYTHON_INSTALL_DIR = $(CURDIR)/build/python
appimage:
	mkdir -p build/AppDir/python dist
	$(MAKE) install DESTDIR=build/AppDir
	uv python install 3.14
	cp -a "$$(dirname "$$(readlink -f "$$(uv python find --managed-python 3.14)")")/../." \
		build/AppDir/python
	build/AppDir/python/bin/python3 -m pip install --break-system-packages \
		--no-cache-dir -r requirements.txt
	install -m755 packaging/AppRun build/AppDir/AppRun
	cp packaging/account-center.desktop packaging/account-center.svg build/AppDir
	curl -fsSL -o build/appimagetool $(APPIMAGETOOL)
	curl -fsSL -o build/runtime $(RUNTIME)
	echo "$(APPIMAGETOOL_SUM)  build/appimagetool" | sha256sum -c
	echo "$(RUNTIME_SUM)  build/runtime" | sha256sum -c
	chmod +x build/appimagetool
	ARCH=x86_64 APPIMAGE_EXTRACT_AND_RUN=1 build/appimagetool \
		--runtime-file build/runtime build/AppDir \
		dist/$(NAME)-$(VERSION)-x86_64.AppImage

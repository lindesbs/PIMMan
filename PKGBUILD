# Maintainer: lindesbs <62198+lindesbs@users.noreply.github.com>
# A new pkgver on the main branch makes GitHub publish a new release, see README.md.
pkgname=account-center
pkgver=0.1.0
pkgrel=1
pkgdesc="Set up online accounts for the KDE programs in one window"
arch=(any)
url="https://github.com/lindesbs/PIMMan"
license=(GPL-3.0-or-later)
depends=(akonadi kconfig kdepim-runtime kwallet nss python python-cryptography
         python-pyqt6 qt6-svg)
optdepends=('kmail: email'
            'korganizer: calendars and tasks'
            'kaddressbook: contacts'
            'libsecret: passwords of Geary')
source=("$url/releases/download/v$pkgver/$pkgname-$pkgver.tar.gz")
sha256sums=(SKIP) # the PKGBUILD of a release has the real one

package() {
  make -C "$pkgname-$pkgver" DESTDIR="$pkgdir" install
}

# Maintainer: rabbit <542340109@qq.com>
pkgname=claude-code-workbuddy
pkgver=0.3.0
pkgrel=1
pkgdesc="Run Claude Code against WorkBuddy AI through a local Anthropic/OpenAI bridge"
arch=('any')
url="https://github.com/chengdh/claude-code-workbuddy"
license=('MIT')
depends=('python')
optdepends=('claude-code: the Claude Code CLI this bridge serves')
install="$pkgname.install"
source=()
sha256sums=()

package() {
  install -Dm755 "$startdir/src/wb_bridge.py" "$pkgdir/usr/lib/claude-code-workbuddy/wb_bridge.py"
  install -Dm755 "$startdir/src/wbctl.py"     "$pkgdir/usr/bin/wbctl"
  install -Dm755 "$startdir/bin/claude-wb"    "$pkgdir/usr/bin/claude-wb"
  install -Dm644 "$startdir/systemd/wb-bridge.service" \
    "$pkgdir/usr/lib/systemd/user/wb-bridge.service"
  install -Dm644 "$startdir/README.md" "$pkgdir/usr/share/doc/$pkgname/README.md"
  install -Dm644 "$startdir/LICENSE"   "$pkgdir/usr/share/licenses/$pkgname/LICENSE"
}

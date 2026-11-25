#!/usr/bin/env bash
# Downloads cake-autorate (GPL-2.0, https://github.com/lynxthecat/cake-autorate) into third_party/
# for the head-to-head test. It is NOT copied into this repository: it is fetched at a pinned
# commit and run as a separate program, so VeriQoS's own licence is unaffected.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
COMMIT=${CAKE_AUTORATE_COMMIT:-2ebb98c0b198f01994c9f04ca03bff3c5c9ff2a2}   # master on 2026-10-29
DEST="$HERE/third_party/cake-autorate"
mkdir -p "$HERE/third_party"
rm -rf "$DEST" "$DEST.tmp"
curl -fsSL "https://github.com/lynxthecat/cake-autorate/archive/$COMMIT.tar.gz" -o "$HERE/third_party/ca.tgz"
mkdir -p "$DEST.tmp" && tar -xzf "$HERE/third_party/ca.tgz" -C "$DEST.tmp" --strip-components=1
mv "$DEST.tmp" "$DEST"; rm -f "$HERE/third_party/ca.tgz"
echo "$COMMIT" > "$DEST/VERIQOS_PINNED_COMMIT"
command -v fping >/dev/null || echo "NOTE: cake-autorate also needs fping:  sudo apt-get install -y fping"
echo "cake-autorate ready in $DEST (commit ${COMMIT:0:12}, licence GPL-2.0, see $DEST/LICENCE.md)"

#!/bin/bash
# macOS arm64 loopback kit only. The experimental provider stays opt-in.
set -euo pipefail
version=1.6.1
build=5833254750781440
sha256=9308bbf606a651a87bce3aa554c29aad4f4e3f7cec3af0c1b1099a7446dfccaf
test "$(uname -m)" = arm64
dir="$(mktemp -d "$RUNNER_TEMP/agy.XXXXXXXX")"
curl --fail --silent --show-error --retry 3 --max-time 120 \
  "https://storage.googleapis.com/antigravity-public/antigravity-cli/$version-$build/darwin-arm/cli_mac_arm64.tar.gz" \
  -o "$dir/cli.tar.gz"
echo "$sha256  $dir/cli.tar.gz" | shasum -a 256 -c -
tar -xOzf "$dir/cli.tar.gz" antigravity > "$dir/agy"
chmod 700 "$dir/agy"
test "$(HOME="$dir" "$dir/agy" --version)" = "$version"
echo "LEARNINGOS_GEMINI_BIN=$dir/agy" >> "$GITHUB_ENV"

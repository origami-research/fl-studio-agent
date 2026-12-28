#!/usr/bin/env bash
# Check the finished file. libc++ assumes an external std::bad_function_call
# definition when targeting 15.4+. A lower Mach-O minimum alone won't undo that.
set -euo pipefail
library=${1:?usage: check-macos-bridge.sh LIBRARY}
for arch in arm64 x86_64; do
    target=$(xcrun vtool -arch "$arch" -show-build "$library" |
        awk '$1 == "platform" {platform = $2} $1 == "minos" {print platform, $2}')
    if [[ "$target" != "MACOS 14.0" ]]; then
        echo "$arch: expected MACOS 14.0, found ${target:-no deployment target}" >&2
        exit 1
    fi
    # Only undefined symbols count. Intel can supply weak definitions itself.
    imports=$(nm -arch "$arch" -uj "$library")
    if [[ "$imports" == *bad_function_call* ]]; then
        echo "$arch: imports std::bad_function_call from libc++" >&2
        exit 1
    fi
    echo "$arch: $target, no external std::bad_function_call dependency"
done

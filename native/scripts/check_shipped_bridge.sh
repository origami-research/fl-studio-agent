#!/bin/bash
# check_shipped_bridge.sh LIBRARY [EXTRA_OPS]
# Can another process change the song through this finished Mac Bridge without FL's controller script? Loads the
# exact file, both architectures, into a stand-in for FL that may write only inside its own folder. Opens no FL.
# EXTRA_OPS: more commands to try, one "name<TAB>args" a line.
# Prints the file's SHA-256. exit 0: no way in. 1: the song could be changed. 2: could not run.
set -uo pipefail
[ -f "${1:-}" ] || { echo "COULD NOT RUN: no library '${1:-}'"; exit 2; }
library=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
extra=${2:-}
if [ -n "$extra" ]; then
  [ -f "$extra" ] || { echo "COULD NOT RUN: no file '$extra'"; exit 2; }
  extra=$(cd "$(dirname "$extra")" && pwd)/$(basename "$extra")
fi
source=$(cd "$(dirname "$0")/../bridge/tests" && pwd)/shipped_bridge_check.cpp
work=$(cd "$(mktemp -d /tmp/shipped_bridge.XXXXXX)" && pwd -P)
trap 'rm -rf "$work"' EXIT
clang++ -std=c++17 -O1 -arch arm64 -arch x86_64 -o "$work/check" "$source" || exit 2
before=$(shasum -a 256 < "$library")
worst=0
for arch in arm64 x86_64; do
  mkdir "$work/$arch"
  echo "== $arch"
  sandbox-exec -p "(version 1)(allow default)(deny file-write*)(allow file-write* (subpath \"$work\"))" \
    arch "-$arch" "$work/check" "$library" "$work/$arch" ${extra:+"$extra"} 2>&1
  result=$?
  [ $result -gt 2 ] && { echo "COULD NOT RUN: ended with $result"; result=2; }
  [ $result -eq 1 ] && worst=1
  [ $result -eq 2 ] && [ $worst -eq 0 ] && worst=2
done
[ "$before" = "$(shasum -a 256 < "$library")" ] || { echo "COULD NOT RUN: the library changed meanwhile"; exit 2; }
echo "sha256 ${before%% *}"
exit $worst

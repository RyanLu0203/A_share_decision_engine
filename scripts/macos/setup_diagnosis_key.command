#!/bin/zsh
# Build a native password dialog. The secret is never a shell argument or a file.
emulate -L zsh
set -eu
umask 077
case "$#" in
  0) ;;
  1) [[ "$1" == --self-test || "$1" == --status ]] || exit 2 ;;
  *) exit 2 ;;
esac
private_dir=$(/usr/bin/mktemp -d "${TMPDIR:-/tmp}/ashare-dialog.XXXXXXXX")
trap '/bin/rm -f "$private_dir/AShareKey"; /bin/rmdir "$private_dir"' EXIT
/usr/bin/xcrun clang -fobjc-arc -framework Cocoa -framework Security \
  "${0:A:h}/diagnosis_key.m" -o "$private_dir/AShareKey"
"$private_dir/AShareKey" "$@"

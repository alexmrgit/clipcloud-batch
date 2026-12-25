#!/bin/bash
# A disk image with the app and a link to Applications:  packaging/dmg.sh "dist/ClipCloud Batch.app" out.dmg
set -euo pipefail
dir=$(mktemp -d)
cp -R "$1" "$dir/"
ln -s /Applications "$dir/Applications"
for try in 1 2 3; do          # hdiutil sometimes answers "Resource busy"
  hdiutil create -volname "ClipCloud Batch" -srcfolder "$dir" -ov -format UDZO "$2" && break
  [ "$try" = 3 ] && exit 1
  sleep 5
done
rm -rf "$dir"

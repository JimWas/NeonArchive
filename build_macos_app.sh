#!/bin/zsh
# Build a self-contained macOS .app with PyInstaller.
set -euo pipefail
cd "${0:A:h}" || exit 1

if [[ ! -x .venv/bin/python ]]; then
  echo 'Creating the Python environment…'
  python3 -m venv .venv
fi

.venv/bin/python -c 'import PySide6, requests, bs4, PyInstaller' 2>/dev/null || \
  .venv/bin/python -m pip install -r requirements.txt -r requirements-build.txt

rm -rf build dist

.venv/bin/python -m PyInstaller \
  --noconfirm --clean --windowed \
  --name 'Neon Archive' \
  --osx-bundle-identifier com.jimwas.neonarchive \
  --add-data 'Nasalization.otf:.' \
  app.py

# Ad-hoc signature keeps the local bundle internally consistent. It is not a
# Developer ID signature and does not satisfy Gatekeeper for distribution.
codesign --force --deep --sign - 'dist/Neon Archive.app'

ZIP="dist/Neon-Archive-macOS-$(uname -m).zip"
ditto -c -k --keepParent 'dist/Neon Archive.app' "$ZIP"

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
ditto 'dist/Neon Archive.app' "$STAGE/Neon Archive.app"
ln -s /Applications "$STAGE/Applications"
DMG="dist/Neon-Archive-macOS-$(uname -m).dmg"
hdiutil create -quiet -volname 'Neon Archive' -srcfolder "$STAGE" -ov -format UDZO "$DMG"

echo
echo "Built: dist/Neon Archive.app"
echo "Zip:   $ZIP"
echo "DMG:   $DMG"
echo 'Open it with: open "dist/Neon Archive.app"'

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

echo
echo "Built: dist/Neon Archive.app"
echo "Zip:   $ZIP"
echo 'Open it with: open "dist/Neon Archive.app"'

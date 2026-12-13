#!/bin/zsh
# Headless BB-8 Builders forum archive. Override with BB8_COOKIES / BB8_OUTPUT.
cd "${0:A:h}" || exit 1

COOKIES="${BB8_COOKIES:-$HOME/Downloads/BB8Builders.json}"
OUTPUT="${BB8_OUTPUT:-$HOME/Downloads/BB8Builders-Forum-Archive}"

if [[ ! -x .venv/bin/python ]]; then
  echo 'First-time setup: creating the Python environment…'
  python3 -m venv .venv || exit 1
fi
.venv/bin/python -c 'import requests, bs4' 2>/dev/null || .venv/bin/python -m pip install -r requirements.txt || exit 1

exec .venv/bin/python vbulletin.py \
  --url 'https://bb8builders.club/forum/' \
  --cookies "$COOKIES" \
  --output "$OUTPUT" \
  --delay "${BB8_DELAY:-0.25}" \
  "$@"

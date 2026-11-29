#!/usr/bin/env bash
# spider 用の Chrome（リモートデバッグ 9222・専用プロファイル）を起動する。
# このターミナルは開いたままにする（閉じると Chrome も終わる）。
set -euo pipefail

if curl -fs http://localhost:9222/json/version >/dev/null; then
  echo "spider 用の Chrome はすでに起動しています（9222）"
  exit 0
fi

exec "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --remote-debugging-port=9222 --user-data-dir="$HOME/.pickup-chrome"

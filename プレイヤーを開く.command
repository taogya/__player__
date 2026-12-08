#!/bin/bash
# USB Music Player を起動します（このウィンドウを閉じると停止します）
cd "$(dirname "$0")" || exit 1
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

PORT=8765
URL="http://127.0.0.1:${PORT}/__player__/player.html"

# すでに起動していれば開くだけ
if curl -s -m 1 "http://127.0.0.1:${PORT}/api/ping" | grep -q usbplayer; then
  open -a "Google Chrome" "$URL" 2>/dev/null || open "$URL"
  echo "プレイヤーはすでに起動しています。Chromeで開きました。"
  sleep 2
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 が見つかりません。ターミナルで xcode-select --install を実行してください。"
  read -n 1 -s -r -p "何かキーを押すと閉じます"
  exit 1
fi

python3 server.py --port "$PORT" --open "$URL"
STATUS=$?
if [ $STATUS -ne 0 ]; then
  echo ""
  read -n 1 -s -r -p "何かキーを押すと閉じます"
fi

#!/bin/bash
# Claude Desktop からこのアプリを操作できるようにする設定を、自動で書き込みます。
# ダブルクリックするだけで終わります（設定ファイルを手で編集する必要はありません）。
set -e
cd "$(dirname "$0")"

echo "Claude Desktop の設定にこのアプリを登録します。"
echo "アプリのフォルダ: $(pwd)"
echo

if [ ! -d ".venv" ]; then
  echo "⚠️ まだ初回セットアップが済んでいません。"
  echo "   先に run.command をダブルクリックしてアプリを一度起動してください。"
  read -r -p "Enterキーで閉じます..." _
  exit 1
fi

./.venv/bin/python - "$@" <<'PY'
import json
import os
import shutil
import sys

# run.command と同じで、このスクリプトはアプリのフォルダで動いている
APP = os.getcwd()
PYBIN = os.path.join(APP, ".venv", "bin", "python")
SERVER = os.path.join(APP, "mcp_server.py")
CFG = os.path.join(os.path.expanduser("~"), "Library", "Application Support",
                   "Claude", "claude_desktop_config.json")
READ_ONLY = "--read-only" in sys.argv[1:]

if not os.path.exists(SERVER):
    sys.exit(f"mcp_server.py が見当たりません（{APP}）。")

if not os.path.isdir(os.path.dirname(CFG)):
    print("Claude Desktop が見つかりませんでした。")
    print("  https://claude.ai/download から入れて、一度起動してから、")
    print("  もう一度このファイルをダブルクリックしてください。")
    sys.exit(1)

cfg = {}
if os.path.exists(CFG):
    try:
        with open(CFG) as f:
            cfg = json.load(f)
    except ValueError:
        sys.exit(f"設定ファイルが読めません（壊れている可能性があります）：\n  {CFG}")
    shutil.copy2(CFG, CFG + ".bak")          # 元に戻せるように控えを取る
    print(f"いまの設定を控えました: {CFG}.bak")

args = [SERVER] + (["--read-only"] if READ_ONLY else [])
servers = cfg.setdefault("mcpServers", {})
before = servers.get("fund-timing")
servers["fund-timing"] = {"command": PYBIN, "args": args}

with open(CFG, "w") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)

print("書き込みました:", CFG)
print(json.dumps({"fund-timing": servers["fund-timing"]},
                 ensure_ascii=False, indent=2))
if before == servers["fund-timing"]:
    print("\n（内容は以前と同じです）")
if READ_ONLY:
    print("\n読み取り専用で登録しました（記録の変更・更新はできません）。")
others = [k for k in servers if k != "fund-timing"]
if others:
    print("\nほかの登録はそのまま残してあります:", "、".join(others))
PY

echo
echo "────────────────────────────────────────"
echo "あと2つだけ："
echo "  1. アプリを起動しておく（run.command をダブルクリック）"
echo "  2. Claude Desktop を再起動する（終了してから開き直す）"
echo
echo "そのあと Claude に「いま売り時の銘柄は？」と聞いてみてください。"
echo "────────────────────────────────────────"
read -r -p "Enterキーで閉じます..." _

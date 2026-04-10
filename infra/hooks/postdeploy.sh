#!/bin/bash
# postdeploy.sh — 初回デプロイ時のみ今日から1か月分のシフトを初期化する
# azd up 完了後に自動実行される。冪等: Blob マーカーが存在すれば何もしない。

set -e

echo "=== postdeploy: シフト初期化チェック開始 ==="

# Function App 名を azd env から取得
FUNC_NAME=$(azd env get-value AZURE_FUNCTION_NAME 2>/dev/null || true)
if [ -z "$FUNC_NAME" ]; then
  echo "警告: AZURE_FUNCTION_NAME が取得できませんでした。スキップします。"
  exit 0
fi

# リソースグループを az CLI から取得
RG=$(az functionapp list --query "[?name=='${FUNC_NAME}'].resourceGroup" -o tsv 2>/dev/null || true)
if [ -z "$RG" ]; then
  echo "警告: Function App '${FUNC_NAME}' のリソースグループが取得できませんでした。スキップします。"
  exit 0
fi

# ホスト名を取得
HOST=$(az functionapp show --name "$FUNC_NAME" --resource-group "$RG" \
  --query properties.defaultHostName -o tsv 2>/dev/null | tr -d '\r' || true)
if [ -z "$HOST" ]; then
  echo "警告: Function App のホスト名が取得できませんでした。スキップします。"
  exit 0
fi

BASE_URL="https://${HOST}"
echo "  Function App URL: ${BASE_URL}"

# chat 関数キーを取得（cold start 対応: 最大 30 秒リトライ）
FUNCTION_KEY=""
for i in 1 2 3 4 5 6; do
  FUNCTION_KEY=$(az functionapp function keys list \
    --name "$FUNC_NAME" \
    --resource-group "$RG" \
    --function-name chat \
    --query default -o tsv 2>/dev/null || true)
  if [ -n "$FUNCTION_KEY" ]; then
    break
  fi
  echo "  関数キー取得を再試行します... (${i}/6)"
  sleep 5
done

if [ -z "$FUNCTION_KEY" ]; then
  echo "警告: chat 関数キーが取得できませんでした。スキップします。"
  exit 0
fi

echo "  関数キー取得完了。初期化プロンプトを送信します..."

# /agent/chat へ初期化プロンプトを送信
# initialize_if_needed が Blob マーカーを確認し、初回のみシフト生成を実行する
HTTP_STATUS=$(curl -s -o /tmp/postdeploy_response.json -w "%{http_code}" \
  -X POST "${BASE_URL}/agent/chat?code=${FUNCTION_KEY}" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "initialize_if_needed を実行してください。今日から1か月分のシフトが未作成であれば均等シフトを生成してください。"}' \
  --max-time 120)

if [ "$HTTP_STATUS" != "200" ]; then
  echo "エラー: /agent/chat が HTTP ${HTTP_STATUS} を返しました。"
  cat /tmp/postdeploy_response.json 2>/dev/null || true
  exit 1
fi

echo "=== 初期化応答 ==="
cat /tmp/postdeploy_response.json | python3 -c "
import sys, json
try:
    data = json.load(sys.stdin)
    print(data.get('response', '(応答なし)'))
except Exception:
    sys.stdin.read()
" 2>/dev/null || cat /tmp/postdeploy_response.json

echo ""
echo "=== postdeploy: 完了 ==="

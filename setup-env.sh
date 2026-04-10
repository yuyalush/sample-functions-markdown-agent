#!/bin/bash
# setup-env.sh — デプロイ済みの Function App から接続情報を取得し .env に書き出す
# 使い方: ./setup-env.sh && source .env

set -e

echo "=== Azure Function App 接続情報のセットアップ ==="

# Function App 名を azd env から取得
FUNC_NAME=$(azd env get-value AZURE_FUNCTION_NAME 2>/dev/null || true)
if [ -z "$FUNC_NAME" ]; then
  echo "エラー: AZURE_FUNCTION_NAME が取得できません。'azd up' が完了しているか確認してください。"
  exit 1
fi
echo "  Function App: ${FUNC_NAME}"

# リソースグループを取得
RG=$(az functionapp list --query "[?name=='${FUNC_NAME}'].resourceGroup" -o tsv 2>/dev/null | tr -d '\r' || true)
if [ -z "$RG" ]; then
  echo "エラー: Function App '${FUNC_NAME}' のリソースグループが取得できません。"
  exit 1
fi
echo "  リソースグループ: ${RG}"

# ベース URL を取得
HOST=$(az functionapp show \
  --name "${FUNC_NAME}" \
  --resource-group "${RG}" \
  --query properties.defaultHostName -o tsv 2>/dev/null | tr -d '\r' || true)
if [ -z "$HOST" ]; then
  echo "エラー: Function App のホスト名が取得できません。"
  exit 1
fi
BASE_URL="https://${HOST}"
echo "  ベース URL: ${BASE_URL}"

# chat 関数キーを取得
FUNCTION_KEY=$(az functionapp function keys list \
  --name "${FUNC_NAME}" \
  --resource-group "${RG}" \
  --function-name chat \
  --query default -o tsv 2>/dev/null | tr -d '\r' || true)
if [ -z "$FUNCTION_KEY" ]; then
  echo "エラー: chat 関数キーが取得できません。デプロイが完了しているか確認してください。"
  exit 1
fi
echo "  chat 関数キー: 取得完了"

# MCP 拡張システムキーを取得
MCP_KEY=$(az functionapp keys list \
  --name "${FUNC_NAME}" \
  --resource-group "${RG}" \
  --query systemKeys.mcp_extension -o tsv 2>/dev/null | tr -d '\r' || true)
if [ -n "$MCP_KEY" ]; then
  echo "  MCP 拡張キー: 取得完了"
else
  echo "  MCP 拡張キー: 取得できませんでした（MCP を使用しない場合は無視してください）"
fi

# .env ファイルに書き出す
cat > .env <<EOF
BASE_URL=${BASE_URL}
FUNCTION_KEY=${FUNCTION_KEY}
MCP_KEY=${MCP_KEY}
EOF

echo ""
echo ".env を書き出しました。以下のコマンドで読み込んでください:"
echo "  source .env"
echo ""
echo "チャット API 動作確認例:"
echo "  source .env && curl -s -X POST \"\$BASE_URL/agent/chat?code=\$FUNCTION_KEY\" \\"
echo "    -H 'Content-Type: application/json' \\"
echo "    -d '{\"prompt\": \"内科の今月のシフトを教えてください\"}' | python3 -m json.tool"

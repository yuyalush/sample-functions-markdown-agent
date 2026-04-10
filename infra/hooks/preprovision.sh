#!/bin/bash
# preprovision.sh — Bicep デプロイ前に必要な Azure リソースプロバイダーを登録する
#
# Application Insights の スマート検出（Failure Anomalies）アラートルールは
# Microsoft.AlertsManagement プロバイダーを必要とする。
# このプロバイダーが未登録の場合 MissingSubscriptionRegistration エラーが発生する。

set -e

echo "=== preprovision: リソースプロバイダーの登録確認 ==="

PROVIDERS=(
  "Microsoft.AlertsManagement"
  "Microsoft.Insights"
  "Microsoft.OperationalInsights"
  "Microsoft.Web"
  "Microsoft.Storage"
)

for PROVIDER in "${PROVIDERS[@]}"; do
  STATE=$(az provider show --namespace "$PROVIDER" --query "registrationState" -o tsv 2>/dev/null || echo "NotFound")
  if [ "$STATE" = "Registered" ]; then
    echo "  ${PROVIDER}: 登録済み"
  else
    echo "  ${PROVIDER}: 登録中... (現在の状態: ${STATE})"
    az provider register --namespace "$PROVIDER"
  fi
done

# Microsoft.AlertsManagement は登録完了まで待機する（スマート検出アラートの作成に必要）
echo ""
echo "  Microsoft.AlertsManagement の登録完了を待機しています..."
az provider register --namespace "Microsoft.AlertsManagement" --wait
echo "  Microsoft.AlertsManagement: 登録完了"

echo "=== preprovision: 完了 ==="

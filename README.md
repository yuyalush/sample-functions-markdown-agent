# 医療機関シフト管理エージェント（実験的プロジェクト）

> **⚠️ 実験的プロジェクト**  
> このリポジトリは実験的な取り組みです。エージェントランタイム・デプロイモデル・API はいずれも開発途上であり、予告なく変更される可能性があります。本番環境での利用は推奨しません。

## 概要

このプロジェクトは、**Azure Functions 上で動作する医療機関向けの看護師シフト管理 AI エージェント**です。

[Azure-Samples/functions-markdown-agent](https://github.com/Azure-Samples/functions-markdown-agent) が提供する実験的なランタイムをベースに構築しており、`AGENTS.md` に記述したマークダウンベースのエージェント定義をそのまま Azure Functions にデプロイできる仕組みを活用しています。

エージェントは Azure Blob Storage に保存されたシフトデータを読み書きし、以下の業務を自動化します：

- 診療科・スタッフの設定管理
- 月次シフトの自動生成・調整
- 看護師の休暇リクエスト受付と代替配置
- 毎週水曜深夜の自動シフト生成（タイマートリガー）

## アーキテクチャ

```
src/                        # エージェント定義（クラウド非依存）
├── AGENTS.md              # エージェント指示・タイマートリガー定義
├── requirements.txt       # Python 依存ライブラリ
└── tools/
    └── shift_manager.py   # シフト管理ツール（Azure Blob Storage と連携）

infra/                      # Azure インフラ定義
├── main.bicep             # Azure リソース（Functions, Storage, App Insights 等）
└── assets/                # Functions ランタイム（変更不要）
    ├── function_app.py
    ├── copilot_shim/
    └── public/index.html  # 内蔵チャット UI
```

**使用サービス：**

| サービス | 用途 |
|---------|------|
| Azure Functions (Flex Consumption) | エージェントのホスティング |
| Azure Blob Storage | シフトデータの永続化 |
| Azure Files | Copilot セッション状態の永続化 |
| Azure Application Insights | ログ・テレメトリ |
| GitHub Copilot SDK | LLM ランタイム |

## デプロイ手順

### 前提条件

- [Azure Developer CLI (`azd`)](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd) がインストール済み
- [Azure CLI (`az`)](https://learn.microsoft.com/cli/azure/install-azure-cli) がインストール済み
- Azure サブスクリプションへのアクセス権
- GitHub アカウント（GitHub Copilot のサブスクリプションが必要）

### GitHub Personal Access Token の作成

1. https://github.com/settings/personal-access-tokens/new を開く
2. **Permissions** → **+ Add permissions** → **Copilot Requests（Read-only）** を選択
3. トークンを生成して控えておく

### デプロイ実行

```bash
git clone https://github.com/yuyalush/sample-functions-markdown-agent.git
cd sample-functions-markdown-agent

azd up
```

デプロイ中に以下を入力します：

| 項目 | 説明 |
|-----|------|
| Azure Location | デプロイ先リージョン（例: `japaneast`） |
| GitHub Token | 上記で作成した PAT |
| Model Selection | 使用モデル（例: `github:gpt-4.1` / `foundry:gpt-4.1-mini`） |
| VNet Enabled | VNet 統合を使用するか（通常は `false`） |

### 接続情報の取得

デプロイ完了後、以下のコマンドで接続情報を `.env` に書き出します：

```bash
./setup-env.sh
source .env
```

## 試し方

### 1. チャット UI（ブラウザ）

デプロイ後、Azure ポータルまたは `azd` の出力から Function App の URL を確認してアクセスします。

```
https://<your-app>.azurewebsites.net/
```

初回アクセス時にダイアログが表示されます：

- **Base URL**: `https://<your-app>.azurewebsites.net`
- **Key**: ホストキー（`setup-env.sh` 実行後は `$FUNCTION_KEY` に入っています）

キーの取得方法：

```bash
az functionapp keys list \
  --name <your-app> \
  --resource-group <your-rg> \
  --query functionKeys.default -o tsv
```

設定後、日本語でシフトについて話しかけてみてください：

> 「内科の今月のシフトを教えてください」  
> 「山田花子さんの来週の勤務予定は？」  
> 「鈴木一郎さんが4月15日に有給を申請しました」

### 2. REST API（curl）

```bash
source .env

# 標準レスポンス（JSON）
curl -s -X POST "$BASE_URL/agent/chat?code=$FUNCTION_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "内科の今月のシフトを教えてください"}' \
  | python3 -m json.tool
```

マルチターン会話（セッション継続）：

```bash
source .env

# 1ターン目：session_id を取得
SESSION_ID=$(curl -s -X POST "$BASE_URL/agent/chat?code=$FUNCTION_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "内科の今月のシフトを教えてください"}' \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['session_id'])")

# 2ターン目：同じセッションで継続
curl -s -X POST "$BASE_URL/agent/chat?code=$FUNCTION_KEY" \
  -H "Content-Type: application/json" \
  -H "x-ms-session-id: $SESSION_ID" \
  -d '{"prompt": "その中で今週末に出勤予定のスタッフは誰ですか？"}' \
  | python3 -m json.tool
```

ストリーミング（SSE）：

```bash
curl -N -X POST "$BASE_URL/agent/chatstream?code=$FUNCTION_KEY" \
  -H "Content-Type: application/json" \
  -H "Accept: text/event-stream" \
  -d '{"prompt": "今月の外科シフトを3行で要約してください"}'
```

### 3. VS Code REST Client（`.http` ファイル）

`test/test.cloud.http` を VS Code の [REST Client 拡張](https://marketplace.visualstudio.com/items?itemName=humao.rest-client) で開き、実行できます。

事前に `.env` を用意してください：

```
BASE_URL=https://<your-app>.azurewebsites.net
FUNCTION_KEY=<your-host-key>
```

### 4. MCP サーバーとして利用

VS Code の `mcp.json` に以下を追加すると、Copilot Chat からエージェントをツールとして呼び出せます：

```json
{
  "inputs": [
    {
      "type": "promptString",
      "id": "mcp-key",
      "description": "Azure Functions MCP Extension System Key",
      "password": true
    }
  ],
  "servers": {
    "shift-agent": {
      "type": "http",
      "url": "https://<your-app>.azurewebsites.net/runtime/webhooks/mcp",
      "headers": {
        "x-functions-key": "${input:mcp-key}"
      }
    }
  }
}
```

MCP キーの取得：

```bash
source .env
echo $MCP_KEY
```

## タイマートリガー

`src/AGENTS.md` のフロントマターに定義されており、**毎週水曜日の深夜 0:00（JST）** に自動実行されます。

実行内容：現在日から 1 か月先までで未作成のシフトを全診療科分自動生成します。

ログは Azure Application Insights の `traces` テーブルで確認できます：

```bash
az monitor app-insights query \
  --app appi-<suffix> \
  --resource-group <your-rg> \
  --analytics-query "traces | where operation_Name == 'weeklyShiftGenerator' | order by timestamp desc | take 10" \
  -o json
```

## 既知の制約

- **Python ツール（`src/tools/`）はローカルでは動作しません。** Azure Functions へのデプロイ後のみ有効です。
- **`azd up` を使ってください。** `azd provision` と `azd deploy` を別々に実行するとパッケージングフックが正しく動作しません。
- **Windows は未対応です。** パッケージングフックはシェルスクリプトです。WSL を使用してください。
- このプロジェクトが依存する GitHub Copilot SDK のエージェントランタイムは実験的機能です。将来のバージョンで互換性が破壊される可能性があります。

## ライセンス

[LICENSE.md](LICENSE.md) を参照してください。

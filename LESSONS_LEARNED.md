# Azure Functions Flex Consumption デプロイ — 教訓集

> **プロジェクト**: functions-markdown-agent (Python 3.12 + GitHub Copilot SDK)  
> **インフラ**: Azure Functions Flex Consumption (FC1), Bicep, AZD  
> **期間**: 2026年4月  
> **概要**: 初回デプロイから完全動作まで、多数の障害を段階的に解決した記録

---

## 目次

1. [最大の教訓: Azure Files マウントと Shared Key ポリシー](#1-最大の教訓-azure-files-マウントと-shared-key-ポリシー)
2. [ストレージ認証: allowSharedKeyAccess ポリシーの罠](#2-ストレージ認証-allowsharedkeyaccess-ポリシーの罠)
3. [Flex Consumption 固有の注意点](#3-flex-consumption-固有の注意点)
4. [Copilot SDK ネイティブバイナリのパッケージング](#4-copilot-sdk-ネイティブバイナリのパッケージング)
5. [WSL / az CLI 環境の落とし穴](#5-wsl--az-cli-環境の落とし穴)
6. [Bicep テンプレートの落とし穴](#6-bicep-テンプレートの落とし穴)
7. [AZD ワークフローの注意点](#7-azd-ワークフローの注意点)
8. [Extension Bundle: Stable vs Preview](#8-extension-bundle-stable-vs-preview)
9. [デバッグ手法の教訓](#9-デバッグ手法の教訓)
10. [チェックリスト](#10-デプロイ前チェックリスト)

---

## 1. 最大の教訓: Azure Files マウントと Shared Key ポリシー

### 問題

Function App のホストランタイムが `InternalServerError` を返し続け、**一切のログやテレメトリが記録されない**状態が発生。App Insights にもログにもゼロレコード。

### 根本原因

`infra/app/api.bicep` の Azure Files ストレージマウント定義:

```bicep
// これが原因
accessKey: stg.listKeys().keys[0].value
```

ストレージアカウントには Azure Policy により `allowSharedKeyAccess: false` が強制されていた。Azure Files マウントは **Shared Key 認証のみ対応** (マネージド ID 非対応) のため、マウントが失敗 → **ホストがテレメトリ初期化より前にクラッシュ**。

### なぜ発見が困難だったか

- ホストがログ出力を開始する**前**にクラッシュするため、App Insights・診断ログ・FunctionAppLogs のすべてが空
- `az functionapp show` では `state: Running` と表示される（プラットフォームレベルでは正常）
- エラーメッセージが汎用的な `InternalServerError` のみで、ストレージマウント失敗を示す情報なし

### 解決策

```bicep
// main.bicep
var sessionShareName = ''  // マウントを無効化

// fileServices を条件付きに
fileServices: empty(sessionShareName) ? {} : {
  shares: [{ name: sessionShareName, shareQuota: 1 }]
}
```

### 教訓

> **Azure Files マウントはマネージド ID 認証をサポートしない。`allowSharedKeyAccess: false` ポリシーが適用された環境では使用不可。**
>
> ホスト起動前のクラッシュは、あらゆるログ基盤の盲点になる。「ログがゼロ」はそれ自体が重要なシグナル。

---

## 2. ストレージ認証: allowSharedKeyAccess ポリシーの罠

### 発見した挙動

| 操作 | 結果 |
|------|------|
| `az storage account update --allow-shared-key-access true` | **サイレントに失敗**（エラーなし、しかし値は変わらない） |
| Azure Portal から変更 | ポリシーによりブロック |
| REST API で直接変更 | ポリシーによりブロック |

### 影響範囲

- ストレージ接続文字列 (`DefaultEndpointsProtocol=...;AccountKey=...`) が使用不可
- `AzureWebJobsStorage` に接続文字列を設定できない → **サービス URI + マネージド ID** が必須
- Azure Files マウント（`stg.listKeys()` 依存）が完全に機能しない

### 教訓

> **エンタープライズ環境では `allowSharedKeyAccess` ポリシーの有無を最初に確認すること。**
>
> `az storage account update` がエラーなく成功しても、ポリシーにより実際には変更されていないケースがある。`az storage account show --query allowSharedKeyAccess` で必ず事後確認。

---

## 3. Flex Consumption 固有の注意点

### Microsoft.App リソースプロバイダー

Flex Consumption は内部的に Azure Container Apps インフラを使用するため、`Microsoft.App` リソースプロバイダーの登録が必須。未登録だとプロビジョニングが失敗する。

```bash
# preprovision フックで自動登録
az provider register --namespace Microsoft.App --wait
```

### ストレージサービスの RBAC

Flex Consumption は **Blob だけでなく Queue と Table も使用する**。

```bicep
// すべて true にする必要あり
enableQueue: true  // Durable Functions, MCP trigger, ホスト内部処理
enableTable: true  // Durable Functions, OpenAI trigger/binding
```

これらが `false` の場合、対応する `AzureWebJobsStorage__*ServiceUri` アプリ設定と RBAC ロール割り当てが省略され、ホストが正常に動作しない。

### デプロイパッケージサイズ

Flex Consumption のデプロイパッケージ上限は **250MB**。Copilot SDK のネイティブバイナリ (135MB) を含むと ~247MB でギリギリ。

### 教訓

> **Flex Consumption は通常の Azure Functions と異なる前提条件がある。特に `Microsoft.App` プロバイダー登録と、Blob/Queue/Table の3サービスすべてへの RBAC 設定を忘れないこと。**

---

## 4. Copilot SDK ネイティブバイナリのパッケージング

### 問題の連鎖

1. **`npm install --no-optional`** → ネイティブバイナリ (`@github/copilot-linux-x64`) がスキップされる
2. **`.funcignore` に `node_modules/`** → パッケージ ZIP からバイナリが除外される
3. **実行権限の欠落** → ZIP 展開後にバイナリの実行権限 (`+x`) が失われる

### 解決策

```bash
# prepackage.sh — 正しい npm install
npm install --os=linux --cpu=x64  # --no-optional は使わない

# .funcignore — node_modules を除外しない
# node_modules/  ← この行を削除
package-lock.json
```

```python
# cli_path.py — 実行権限を動的に付与
def _ensure_executable(path: str) -> str:
    current = os.stat(path).st_mode
    if not (current & stat.S_IXUSR):
        os.chmod(path, current | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path
```

### 教訓

> **ネイティブバイナリを含む npm パッケージでは `--no-optional` を絶対に使わない。ZIP パッケージングでは実行権限が失われることを前提に、ランタイムで権限を付与するコードを入れる。**

---

## 5. WSL / az CLI 環境の落とし穴

### キャリッジリターン (`\r`) 汚染

WSL 上の `az` CLI は出力に `\r` (CR) を含む。シェル変数に格納すると後続コマンドが予期せず壊れる。

```bash
# NG: 変数に \r が混入
RG=$(az functionapp list --query "[0].resourceGroup" -o tsv)

# OK: tr で除去
RG=$(az functionapp list --query "[0].resourceGroup" -o tsv | tr -d '\r')
```

### `--query` パスの不一致

```bash
# NG: 空文字列を返す
az functionapp show --query defaultHostName

# OK: properties プレフィックスが必要
az functionapp show --query properties.defaultHostName
```

### `az rest` の HTML 混入

`az rest` のレスポンスに HTML エラーページが付与されることがある。JSON パースが壊れるため、`jq` でのパース前にバリデーションが必要。

### 教訓

> **WSL 環境のシェルスクリプトでは、すべての `az` CLI 出力に `| tr -d '\r'` を付与すること。`--query` パスは `properties.` プレフィックスの要否をドキュメントだけでなく実際の出力で確認すること。**

---

## 6. Bicep テンプレートの落とし穴

### 空文字列によるバリデーションエラー

```bicep
// NG: sessionShareName が空文字列だと、空の名前でリソースが作成されようとする
fileServices: {
  shares: [{ name: sessionShareName, shareQuota: 1 }]  // name: '' → エラー
}

// OK: 条件分岐で空オブジェクトを返す
fileServices: empty(sessionShareName) ? {} : {
  shares: [{ name: sessionShareName, shareQuota: 1 }]
}
```

### フラグが複数の場所に影響する

`enableQueue` / `enableTable` フラグは以下の **両方** を制御していた:

1. Function App のアプリ設定 (`AzureWebJobsStorage__queueServiceUri` 等)
2. マネージド ID の RBAC ロール割り当て (`Storage Queue Data Contributor` 等)

片方だけの意図で `false` にすると、もう片方も無効になり障害になる。

### 教訓

> **Bicep の変数やパラメータが複数のリソース定義に波及する場合、影響範囲をすべて把握してから変更する。空文字列の取り扱いには必ず条件分岐を入れる。**

---

## 7. AZD ワークフローの注意点

### `azd deploy` 単体では動かない

このプロジェクトでは `postpackage` フックが `infra/tmp/` を削除するため、`azd package` → `azd deploy` の間にソースが消える。**常に `azd up` を使う**。

### `azd down` は環境変数もクリアする

```bash
azd down --force --purge --no-prompt
# ↑ この後、以下をすべて再設定する必要がある
azd env set AZURE_LOCATION japaneast
azd env set GITHUB_TOKEN "ghp_..."
azd env set MODEL_SELECTION "github:gpt-5.2"
azd env set VNET_ENABLED false
```

### 教訓

> **`azd down` 後の再デプロイでは環境変数の再設定を忘れないこと。Hook の副作用により `azd deploy` 単体が動かないケースがあるので、`azd up` をデフォルトで使う。**

---

## 8. Extension Bundle: Stable vs Preview

### MCP トリガーには Preview が必須

`@app.mcp_tool_trigger` デコレータは Stable バンドルに含まれていない。

```json
// host.json — Preview バンドルが必要
{
  "extensionBundle": {
    "id": "Microsoft.Azure.Functions.ExtensionBundle.Preview",
    "version": "[4.*, 5.0.0)"
  }
}
```

Stable バンドル (`Microsoft.Azure.Functions.ExtensionBundle`) を使うと、トリガータイプが認識されずホストが起動しない。

### 教訓

> **新しいトリガータイプ (MCP, OpenAI 等) を使う場合は Preview Extension Bundle が必須かどうかをまず確認する。**

---

## 9. デバッグ手法の教訓

### 「ログがゼロ」はそれ自体が重要なシグナル

今回の最大の障害では、App Insights・FunctionAppLogs・診断ログのすべてがゼロだった。これは「ログの設定が間違っている」のではなく、**ホストがログ初期化前にクラッシュしている**ことを意味する。

### 「最小構成で再現するか」テストは強力

アプリコードをすべて除去し、Health エンドポイントのみの最小関数をデプロイしても同じエラーが出たことで、**問題がコードではなくインフラにある**と確定できた。

### REST API での直接操作が突破口

Azure Portal や CLI からは見えない設定でも、REST API (`az rest --method PUT`) で直接操作することで原因の切り分けができた。ストレージマウントの削除も REST API で行い、ホスト起動を確認できた。

### 失敗したアプローチを記録する価値

以下はすべて効果がなかった修正だが、**除外できた原因** として価値がある:

| 試行 | 結果 | 除外できた仮説 |
|------|------|----------------|
| npm install 修正 | × | Copilot バイナリ不在が原因ではない |
| Extension Bundle 変更 | × | トリガー認識エラーが原因ではない |
| 最小関数デプロイ | × | アプリコードが原因ではない |
| RBAC ロール追加 | × | 権限不足が原因ではない |
| Microsoft.App 登録 | × | プロバイダー未登録が原因ではない |
| 接続文字列への切り替え | × | サービス URI 設定が原因ではない |
| App Insights 設定削除 | × | テレメトリ設定が原因ではない |
| **ストレージマウント削除** | ✅ | **Azure Files マウント失敗が根本原因** |

### 教訓

> **デバッグでは「何を除外できたか」を意識的に記録すること。システマティックな切り分け（最小構成テスト、REST API 直接操作、一つずつ設定を変えるアプローチ）が最終的に根本原因に到達する最短ルートになる。**

---

## 10. デプロイ前チェックリスト

今回の経験を元にした、同様のプロジェクトのデプロイ前チェックリスト:

### インフラ確認
- [ ] `allowSharedKeyAccess` ポリシーの確認 → `true` でなければ Azure Files マウント不可
- [ ] `Microsoft.App` リソースプロバイダーが登録済みか
- [ ] ストレージの `enableQueue` / `enableTable` / `enableFiles` が用途に合っているか
- [ ] RBAC ロール (Blob Data Owner, Queue Data Contributor, Table Data Contributor) が割り当て済みか

### パッケージング確認
- [ ] `npm install` で `--no-optional` を使っていないか
- [ ] `.funcignore` にバイナリを含むディレクトリが除外されていないか
- [ ] ネイティブバイナリの実行権限がランタイムで付与されるか
- [ ] パッケージサイズが 250MB 以内か

### Extension Bundle 確認
- [ ] 使用するトリガータイプ (MCP, OpenAI 等) が Stable に含まれるか、Preview が必要か

### シェルスクリプト確認
- [ ] `az` CLI 出力に `| tr -d '\r'` を付与しているか
- [ ] `--query` パスが `properties.` プレフィックスを含むか実機で確認したか
- [ ] `azd down` 後に必要な環境変数を再設定する手順があるか

### Bicep 確認
- [ ] 空文字列パラメータによるリソース名エラーの可能性がないか
- [ ] フラグ変数の影響範囲（アプリ設定 + RBAC の両方）を把握しているか

---

## 参考: 環境情報

| 項目 | 値 |
|------|-----|
| Azure Functions プラン | Flex Consumption (FC1) |
| Python バージョン | 3.12 |
| AZD バージョン | 1.23.14 |
| リージョン | Japan East |
| Extension Bundle | Preview `[4.*, 5.0.0)` |
| Copilot SDK | `@github/copilot` 1.0.13 + `github-copilot-sdk` 0.2.0 |
| デプロイパッケージサイズ | ~247MB |

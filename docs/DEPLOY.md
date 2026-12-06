# 第5段: 通しの配備・観測・実測と運用注記

本書は `sigil-lantern-stream`（Toro）を周辺部品と接続して運用するための配備手順、実測に基づく制約・資源予算、運用上の注記、および依存部品の既知の契約ギャップを記録する。

## 1. 配備構成と起動順序

主経路は `atlas-dns` → `shield-tls` → `aegis-waf` → `sigix` → `toro` とし、変換系（`toro-herald`・ワーカー）と観測収集（`argus-observe`）はループバックまたは内部ネットワークに閉じる。

起動順序は次のとおり。

1. **`argus-observe`**: 観測収集口をループバックで待受する。
2. **`toro`**（および必要に応じ `toro-herald`・ワーカー）: `TORO_ARGUS_PORT` に収集口のポートを指定して起動する。`TORO_ARGUS_PORT` が未設定または `0` の場合は送出を無効化する。収集口が停止していても Toro 本体の処理は継続する。
3. **`sigix`**: `/media/` を `$TORO_DATA/public` の静的配信（`.m3u8` / `.mp4` / `.m4s` の MIME と `Cache-Control: no-store`）、`/assets/` を `hls.min.js` の静的配信、`/` を Toro の公開待受（`TORO_PORT`）への転送として起動する。`aegis-waf` から PROXY protocol v2 を受けるため、設定に `"proxy_protocol": true` と `"trusted_proxies"` を書く（対応版の `sigix` が前提。§5 参照）。
4. **`aegis-waf`**: 後段に `sigix` を指定して起動する。既定の本文上限は 1 MiB。
5. **`shield-tls`**: TLS 終端として `aegis-waf` の前段に配置する。
6. **`atlas-dns`**: サービス名の名前解決を提供する。

### 主要環境変数（Toro）

| 環境変数 | 説明 | 既定値 |
| --- | --- | --- |
| `TORO_DATA` | 運用者専用データディレクトリ（公開ルート外、`0700`） | 必須 |
| `TORO_ORIGIN` | 同一オリジンの HTTPS URL（末尾スラッシュなし） | 必須 |
| `TORO_PORT` | 公開 API・画面のループバック待受ポート | `3000` |
| `TORO_WORKER_PORT` | 変換ワーカー用のループバック待受ポート（公開経路に出さない） | `3001` |
| `TORO_ARGUS_PORT` | `argus-observe` 収集口のループバックポート（`0` で無効） | `0` |
| `TORO_APP_BYTES` | アプリの原本受入上限 | `1048576`（1 MiB） |
| `TORO_INGRESS_BYTES` | 入口全区間を通せる実効上限の最小値 | `1048576`（1 MiB） |
| `TORO_DISK_BYTES` | `private` 領域の原本・受信データ上限 | `67108864`（64 MiB） |
| `TORO_HLS_RESPONSE_BYTES` | HLS 出力時の入口実効応答上限（設定すると新規変換が HLS になる） | 無効 |
| `TORO_HLS_GRACE_SECONDS` | 公開切替時の旧配信コピー回収猶予（1〜86,400 秒） | `60` |
| `TORO_WORK_SECONDS` | 変換世代の処理期限（1〜86,400 秒） | `3600` |
| `TORO_POSTERS` | 投稿を許可する Rune 主体（改行区切り） | 空（投稿不可） |
| `TORO_WORKER_KEY` / `TORO_OPERATOR_KEY` | ワーカー・運用者用の 64 桁小文字 hex 鍵 | 第3段以降で必須 |

## 2. 通し確認手順

隣接ディレクトリに依存リポジトリ（`sigil-db`、`sigil-rune-auth`、`sigil-stash-kv`、`sigil-container`、`sigil-herald-queue`、`sigil-argus-observe`、`sigil-atlas-dns`、`sigil-shield-tls`、`sigil-aegis-waf`、`sigix`）がある Linux x86-64 環境（`ffmpeg` 導入済み）で次を実行する。

```sh
SIGIL=/path/to/sigil ./tests/stage5.sh
```

再実行の前提:

- `SIGIL` は実行ファイルのパスを明示する（既定の探索先は開発機固有）。
- `SIGIL_CONTAINER` は、ピン留めのコミットと一致する `sigil-container` を指す。隣接ディレクトリの `sigil-container` が別のコミットだと `scripts/build-stage2.sh` が期待と実際のコミットを示して止まる。未作成のディレクトリ（例: `SIGIL_CONTAINER=/tmp/stage5-sigil-container-pinned`）を指すと、ピン留めのコミットを自動で取得する。
- UDP のループバック送信が許可されていること。許可されない環境（サンドボックスの EPERM など）では `tests/stage5.sh` は開始直後に理由を示して終了コード 3 で止まる。これは `atlas-dns` の不具合ではなく環境の制限である。

```sh
SIGIL=/path/to/sigil SIGIL_CONTAINER=/tmp/stage5-sigil-container-pinned ./tests/stage5.sh
```

`tests/stage5.sh` は Toro と周辺部品をビルドし、`tests/stage5.py` で以下を検証する。

- `argus-observe` への構造化ログ・メトリクス送出（および収集口停止時の継続動作）
- 入口経路を通じた投稿・変換・公開・再生と、異常系（1 動画の配信ディレクトリ異常時の分離）
- 8 並列再生の応答時間・メモリ・ディスク使用量の計測

## 3. 実測に基づく受入上限・同時数・資源予算

Linux x86-64 環境での実測結果に基づき、現行構成の上限と予算を次のとおり定める。

### 受入上限と変換実測

- **アップロード実効上限**: 入口実効本文上限（`aegis-waf` 既定 **1 MiB**）と `TORO_APP_BYTES` の小さい方が実効上限となる。
- **変換時間と尺の実用上限**: `320x180 2s`、`640x360 6s`、`1280x720 6s`（通常映像および高動きノイズ映像）を実測した結果、ワーカーの実行制限 `signal.alarm(60)` の下では、**高動きの 720p 映像は約 25〜30 秒が実用上限**となる。
- **セグメント上限と scratch 容量**: 高動き 720p の 6 秒動画における最大セグメント実測は **716,842 B**（`sigix` 既定応答上限 1,048,576 B の約 68%）、HLS 一式合計は **2.59 MiB** で、OCI scratch 上限 64 MiB の範囲内に収まった。

### 同時数と資源予算

- **8 並列再生実測**（24 リクエスト、全件 HTTP 200）:
  - レイテンシ: **p50 20.59 ms / p95 26.51 ms / max 26.95 ms**
  - メモリ: **RSS 3,596 KiB / HWM 3,768 KiB**
  - ディスク使用量（試験データ一式）: **1.11 MiB**
- Toro 本体は同時に 1 接続を処理する単一ループ構成のため、高並列の静的セグメント配信は `sigix` が担う前提で配備する。

## 4. 運用注記

- **1 動画の配信ディレクトリ異常の分離（P2-2）**: 特定の公開動画の配信ディレクトリに異常（欠損・破損等）が生じても、他の公開動画の再生やカタログ・管理 API などサービス全体は停止しないことを確認済み。異常のある動画は再公開または公開停止で復旧する。
- **旧配信コピーの回収猶予（P2-5）**: `TORO_HLS_GRACE_SECONDS` の既定値（60 秒）は一般的な動画長より短い。公開切替の直前に視聴を開始した長い動画は、猶予経過後に旧世代セグメントが回収されて途中で 404 になる可能性がある。切替頻度の高い運用では、動画長に応じて猶予を延長するか、切替時の再読み込みを前提とする。
- **HLS の無効化手順（P2-6）**: `TORO_HLS_RESPONSE_BYTES` を `0`（または未設定）に戻して HLS を無効化する場合は、処理中のプロファイル 2（HLS）ジョブが存在しないタイミングで実施する。
- **動画数増加時の起動・公開切替コスト（P2-9）**: Toro は起動時に全公開動画の再検証を行い、公開切替時には配信コピーを直列にコピーする。公開動画数が増加すると起動時間と切替時の所要時間が線形に伸びるため、大規模運用時は起動タイムアウトとディスク I/O に余裕を持たせる。

## 5. 依存部品の契約ギャップ（既知の制限）

第5段の通し確認で判明した、依存部品側の未実装・未対応項目は次のとおり。

1. **`sigil-shield-tls`**: 常駐で後段へ中継する CLI が未実装（試験では既存の相互運用サーバー `stage7_interop_server.sigil` を使用）。
2. **`sigix`**: PROXY protocol v2 は対応済み（`sigix` の PR #10、main の `d79db53` で確認）。設定の最上位に `"proxy_protocol": true` と `"trusted_proxies": ["127.0.0.1"]` を書くと、`aegis-waf` からの PROXY v2 付きの接続を直接受け付け、橋渡しは要らない。有効にした待ち受けは PROXY v2 の接続だけを受けるので、疎通確認の要求にも前置きが要る。対応前の版（`7661456` など）では動かない。
3. **`sigil-argus-observe`**: 独立した収集 CLI ラッパーが未提供（試験では `sigil-aegis-waf/tests/argus_collector.sigil` をビルドして収集口として使用）。

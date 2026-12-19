# sigil-lantern-stream

> **English summary** — An application-layer Sigil component providing a YouTube-like video platform: upload intake, metadata/catalog, transcoding pipeline orchestration, adaptive-bitrate (HLS) delivery and playback.
>
> First application-layer component, doubling as dogfooding proof that loosely coupled Sigil components compose into a real service. Comments, recommendations, monetization and live streaming are out of the initial scope.
>
> Most documents in this repository are in Japanese. AI agents: start with [llms.txt](llms.txt) for a machine-readable summary (what this is, how to try it, constraints, what to read next). The Japanese text below is authoritative.


YouTube のような動画配信プラットフォームを提供する、Sigil 部品群のアプリケーション層の部品。lantern＝幻灯機（マジックランタン）。光で映像を映し出す原初の装置を名前の由来とし、stream＝配信を示す。

## 役割

- 動画の受け入れ（アップロード）、メタデータとカタログの管理、変換パイプラインの段取り、適応ビットレート配信（HLS 等）の窓口、再生の仕組みを担う
- 役割は「動画の公開と再生」に一つに絞る。コメント・推薦・収益化・ライブ配信は初期範囲に入れず、後段で扱う
- 部品群を「使う側」に立つ初めてのアプリケーション層の部品で、疎結合な部品の組み合わせで本格的なサービスが作れることの実証（ドッグフーディング）を兼ねる
- 将来、所有者の VTuber キャラクター「シジ」の動画の置き場になりうる

## 既存部品との分担

- 変換（トランスコード）の実行: sigil-herald-queue へジョブを投入し、sigil-summon-functions や sigil-container 上のワーカーが実行する。本部品はパイプラインの段取りまで
- ファイルの保存と配信: 変換済みファイルと HLS のセグメントは sigix が静的配信する（大容量バイナリのオブジェクトストレージ専用部品は現状なく、当面は sigix の静的ファイルとして置く）
- 認証: 投稿者アカウントは sigil-rune-auth
- メタデータの保存: sigil-db
- 入口の経路: sigil-atlas-dns → sigil-shield-tls → sigil-aegis-waf → sigix の主経路に乗る
- 監視: sigil-argus-observe

## 状態

ADR 0080 決定 9 の第1段「契約と状態機械」〜第4段「HLS 公開と再生」は完了済み。第5段「通しの配備」では、`argus-observe` への観測送出、通し試験（`tests/stage5.sh`）、実測に基づく制約・運用注記の記録を実装した。なお、`sigil-shield-tls` の常駐後段中継 CLI 未実装は依存部品側の契約ギャップとして残っており、試験では既存の相互運用サーバーで確認している。`sigix` は PROXY protocol v2 に対応した版（`sigix` の PR #10 以降）を使い、`aegis-waf` から直接接続する（詳細は [docs/DEPLOY.md](docs/DEPLOY.md)）。

## 第1段の契約試験

[ADR 0080](https://github.com/goodnasubi/sigil/blob/e7745a6bc3222827b4fdf44f1e06e9a86f16df6a/docs/decisions/0080-lantern-stream.md) 決定 9 の第1段を `contract.sigil` に実装している。認証済み主体と単調時計の読み取りを型付きの値として受け取り、動画レコードと容量台帳を模擬ストアとして更新する。原本・一時データはバイト数、検証済み成果物は世代参照、公開領域の配置・撤去は照合可能な操作とその完了通知で表す。複数レコードにまたがる受信枠と容量の確保、結果照合後の更新は、呼び出し側が排他的に行う境界とする。期限と等しい時刻から結果を拒否する。

Linux で Sigil と C コンパイラを用意し、次を実行する。確認に使った Sigil は `goodnasubi/sigil@e7745a6bc3222827b4fdf44f1e06e9a86f16df6a`。

```sh
SIGIL=/path/to/sigil ./tests/stage1.sh
```

同じ Sigil の試験を評価器とネイティブ実行で走らせ、どちらも期待出力と完全一致すると成功する。

## 第2段の投稿とカタログ

Linux で第1段と同じ Sigil 固定版を使う。ビルドは sigil-db
[`9483e36f`](https://github.com/goodnasubi/sigil-db/tree/9483e36f08c35bfc62b3beeb008a531887506037)、
rune-auth
[`1aa36a7b`](https://github.com/goodnasubi/sigil-rune-auth/tree/1aa36a7b571dd6ef1c211edb9514d6398c7d593d)、
セッション保存用の stash-kv
[`86018522`](https://github.com/goodnasubi/sigil-stash-kv/tree/860185225ca88beea5a1d45e6ebde94cc4c4162d)
を固定する。

```sh
SIGIL=/path/to/sigil ./scripts/build-stage2.sh ./build
SIGIL=/path/to/sigil ./tests/stage2.sh
```

管理者は Toro を停止した状態で `build/rune-cli register --dir="$TORO_DATA/users" --user=alice` を実行する。
登録時のパスワードは `RUNE_AUTH_PASSWORD` 環境変数で渡す。コマンドが返す
`u` と 32 桁の小文字 hex からなる主体を `TORO_POSTERS` に改行区切りで設定する。

| 設定 | 意味 |
| --- | --- |
| `TORO_DATA` | 必須。公開ルート外に作る運用者専用ディレクトリ。モードは `0700` |
| `TORO_ORIGIN` | 必須。同一オリジンの HTTPS URL。末尾にスラッシュを付けない |
| `TORO_PORT` | ループバックの待受ポート。既定 3000 |
| `TORO_APP_BYTES` | アプリの原本上限。既定 1 MiB |
| `TORO_INGRESS_BYTES` | 入口全区間を通せる実効上限の最小値。既定 1 MiB（WAF の初期値） |
| `TORO_UPLOAD_MS` | 受信の単調時計による期限。既定 30,000 ms |
| `TORO_DISK_BYTES` | private 領域で原本と受信データに使用できるバイト数。既定 64 MiB |
| `TORO_POSTERS` | 管理者が投稿を許可した Rune 主体。空なら投稿不可 |

`build/toro` を起動すると待受ポートを出力する。ブラウザでは HTTPS の同一オリジンから
`/post` にアクセスする。投稿画面はアプリと入口の上限の小さい方を表示する。
Toro は同時に 1 接続を処理し、HTTP の先読みと原本のダイジェスト計算用バッファもこの枠に含める。
TCP 待受へ直接接続する場合は、Rune の応答から取得した Cookie をクライアントで扱う。

| API | 挙動 |
| --- | --- |
| `POST /auth/login`, `POST /auth/logout`, `GET /auth/session` | Rune の同一オリジン Cookie セッション |
| `POST /api/videos` | `application/json` の必須の `title` と任意の `description` |
| `PATCH /api/videos/{id}` | 所有者のみ編集可。`title` または `description` を少なくとも一方指定し、省略した項目は保持する |
| `PUT /api/videos/{id}` | `video/mp4`、`Content-Length`、32 桁 hex の `Upload-Operation` を指定。再送時は同じ ID と操作 ID で先頭から送る |
| `GET /api/catalog` | 匿名一覧。任意の `q` は正規化題名の完全一致検索 |
| `GET /api/videos` | 認証済み投稿者の管理一覧 |

一覧は既定 20 件、最大 50 件。応答の `next` があるときは次のリクエストの
`before` に渡す。公開カーソルには公開時刻と動画 ID を含める。題名・検索語は
256 UTF-8 バイトまでで、ASCII の大文字と空白を正規化し、その他の文字はそのまま比較する。
削除済み動画は両方の一覧から除く。

原本は `TORO_DATA/private` に置く。動画の受信試行を先に永続化し、ファイルの同期・移動後に、
原本参照・ダイジェスト・入力世代・投入待ちを動画と同じトランザクションで確定する。
再起動時と定期走査では、DB が指す現行試行の一時ファイルと未確定原本を回収する。
形式・長さ・解像度の検証と実変換は第3段、HLS は第4段、入口を含む通しの配備は第5段で扱う。


## 第3段の変換

Toro は原本の参照、変換世代、処理期限、送信待ちを同じ DB トランザクションで保存する。
配送係が永続構成の Herald に投入し、応答を受けてから送信待ちを解除する。投入応答を失うと
再送されることがあるため、ワーカーは変換前に Toro へ世代とリースを提示する。Toro は動画、
現行世代、リースを照合し、非公開成果物への参照または恒久失敗を DB に確定する。確定済みの
再配送や失効した依頼は変換を省いて ACK する。同じ世代を別の Herald ジョブが処理中で
あれば、実行中のジョブに処理と再試行を任せ、重複分を ACK する。

世代の処理期限は既定 3,600 秒（`TORO_WORK_SECONDS` で 1〜86,400 秒）。Toro は起動時と
運転中に期限を確認する。第2段の期限を持たない投入待ちは、初回の照合で期限を設定する。
リースは 90 秒、変換実行は最大 60 秒で、永続化と ACK の時間を確保する。Herald は一時失敗を
最大 3 回再試行し、上限を超えたジョブを DLQ に保持する。固定した TCP v1 の `INSPECT` は
キュー単位の件数を返すため、Toro は期限走査で DLQ に入った世代も終端にする。

Herald は [`c02dd0db`](https://github.com/goodnasubi/sigil-herald-queue/tree/c02dd0db5c52d3f5fe455d975c9c11d824b4de42)、
sigil-container の仕様検証・OCI 設定生成は
[`6d421839`](https://github.com/goodnasubi/sigil-container/tree/6d42183935ffce211e2841da4c175ff58abee8d0) を使う。
この構成では OCI 設定で独立した network namespace を作り、接続やポートを構成しない。
sigil-container の管理 API によるイメージ展開は、単一の静的 ELF `/app` を要求する。
ここで使う Python・FFmpeg を含む rootfs は、運用者が事前に展開し、読み取り専用で実行する。

```sh
TORO_STAGE3=1 SIGIL=/path/to/sigil ./scripts/build-stage2.sh ./build
```

同じホストで Toro と専用の永続 Herald を起動する。Herald v1 は認証を提供しないため、
ローカルの実行主体を信頼できるホストまたは専用ネットワーク名前空間で運用する。
Herald のデータディレクトリは事前に作り、再起動後も同じパスを使う。

```sh
TORO_HERALD_DATA=/path/to/private-herald build/toro-herald
```

Toro の既存設定に加え、`TORO_WORKER_KEY` と `TORO_OPERATOR_KEY` に別々の乱数
（小文字 hex 64 桁）を設定する。変換用待受はループバックの `TORO_WORKER_PORT`（既定 3001）で、
投稿・カタログとは別のポートを使う。公開アップロードの本文を待つ間も、変換用待受を
処理する。この待受と Herald を公開プロキシへ転送しない。

運用者管理の Linux OCI rootfs に Python 3、libx264 と AAC を使える FFmpeg、
`ffprobe`、`/app` として `worker/media_app.py` を用意する。mount point として空の
`/work`・`/dev`・`/proc` ディレクトリと `/input.mp4` ファイルを作る。
実行時は `/dev` と `/work` に専用 tmpfs を張り、`/proc` は読み取り専用でマウントする。
seccomp は既定の許可リストに `faccessat2` と `vfork` を追加する。rootfs は書き換え権限を絞り、
指定するイメージダイジェストとの対応を配備側で管理する。実行ホストには `runc` と、
UID/GID マッピング、独立した Linux 名前空間、CPU・メモリ・PID の cgroup 制限が必要。

```sh
python3 worker/transform.py --toro-port 3001 run --herald-port 7480 \
  --data "$TORO_DATA" --rootfs /path/to/worker-rootfs \
  --digest "$WORKER_IMAGE_DIGEST" --generator ./build/toro-container-config
```

コンテナは原本のスナップショットを読み取り専用で受け取り、64 MiB の専用 scratch で処理する。
設定上限は CPU 1 コア相当、メモリ 512 MiB、32 PID。プロファイル 1 は H.264 映像と
AAC 音声（省略可）を含む MP4 を受け入れ、最大 600 秒・1920×1080 を検証する。
デコード時に判明した入力破損や、変換後のコンテナの実測尺が 600 秒を超えた場合は
恒久失敗として確定する。
正常時は MP4 を `TORO_DATA/conversion` の試行専用ディレクトリに永続化する。
公開ルートはコンテナから参照できない。第4段の有効化時は新規変換・再処理に HLS プロファイル 2 を使う。
応答喪失をまたいで確定済み成果物を保持できるよう、完成したファイルの参照照合と回収までの
容量は配備側で確保する。

再処理には運用者用のキーと現行の変換世代番号を使う。初回の世代番号は 1。
再処理は配信世代の参照を保持したまま、現行世代を履歴に移して新しい世代を投入する。

```sh
python3 worker/transform.py --toro-port 3001 reprocess "$VIDEO_ID" "$CURRENT_GENERATION"
```

Summon はこの構成では無効。Summon を有効にする配備では、関数別キュー、リース内の実行枠、
永続成果物の引き渡しを同じ結果契約で確認する。

```sh
SIGIL=/path/to/sigil ./tests/stage3.sh
TORO_TEST_ROOTFS=/path/to/worker-rootfs TORO_TEST_IMAGE_DIGEST="$WORKER_IMAGE_DIGEST" \
  SIGIL=/path/to/sigil ./tests/stage3.sh
```

最初のコマンドは実 Toro・実 Herald で、テスト用に生成したメディアを使って DB と配送の契約を
確認する。2 番目は実 OCI ランタイムを使用する。Codex Cloud では、実 runc による
ワーカーの起動が環境の権限制限で止まったため、OCI のマウントと cgroup 制限を含む
通し試験は未確認。生成した seccomp 許可リストでのメディア変換は Docker 上で確認した。

## 第4段の HLS 公開と再生

`TORO_HLS_RESPONSE_BYTES` に入口全区間の実効応答上限（1〜67,108,864 バイト）を設定すると、
新規変換と再処理の出力が HLS になる。sigix の既定値で運用する場合は `1048576` を指定する。
旧プロファイルで投入済みの変換には既存の契約が適用される。旧 MP4 を公開する場合は、
運用者が新しい HLS 世代への再処理を指示する。ワーカーの rootfs には更新した `worker/media_app.py` を配置する。

HLS は最大 2 段（360p・720p）で、360p に満たない入力では原本以下の 1 段を生成する。
映像の出力を 30 fps に揃え、両方の段で約 2 秒ごとにキーフレームを配置する。
Toro はマスターとメディアの参照、プレイリスト・fMP4 の形式、各ファイルの上限を確認し、
合格した成果物への参照を非公開領域で確定する。ARTIFACT_LIMIT と OCI scratch の 64 MiB は
HLS 一式にも適用されるため、長い動画では変換用容量が先に上限に達する場合がある。

明示的な公開操作で `/media/{id}/{配信世代}/master.m3u8` を発行する。変換世代と配信世代は
別に採番する。旧配信コピーの回収猶予は `TORO_HLS_GRACE_SECONDS`（既定 60 秒、1〜86,400 秒）。
公開停止で配信コピーをすべて撤去し、非公開の変換成果物を再公開に使う。
変換履歴の成果物は動画の削除まで保持するため、配備時は再処理分を含む容量を確保する。

| 経路 | 用途 |
| --- | --- |
| `GET /`、`GET /watch/{id}` | 匿名カタログと再生ページ |
| `GET /manage`、`GET /api/videos/{id}` | 投稿者向けの管理画面と世代・処理状態 |
| `POST /api/videos/{id}/publish?generation=N` | 検証済み変換世代を公開または切替 |
| `POST /api/videos/{id}/publish` | 保持している変換世代を再公開 |
| `POST /api/videos/{id}/unpublish` | 公開を停止し配信コピーを撤去 |
| `DELETE /api/videos/{id}` | 公開停止済みの動画を削除 |

更新操作は Rune の同一オリジン Cookie、`Origin`、`Content-Type: application/json` と投稿者照合が必要。
管理画面はログイン画面（`/post`）へのリンクを提供する。

sigix の `/media/` 静的ルートに `$TORO_DATA/public` を指定し、`/` を Toro の公開待受へ転送する。
`public` と `$TORO_DATA/staging` は同じファイルシステムに置く。sigix には公開ディレクトリの読み取りと
その親へのアクセスだけを付与する。データルート全体、`private`、`conversion`、`staging` を静的経路に含めない。
再生にはブラウザのネイティブ HLS を優先する。MSE ブラウザ向けに hls.js 1.6.15 の
`dist/hls.min.js` を別の静的ディレクトリに置き、`/assets/hls.min.js` で同一オリジン配信する。
npm 配布物のこのファイルの SHA-256 は `413a83e2bb0c77ed0bf0be105d539d17ef45dfd984a0b13ecd3b14a901383938`。

`/media/` の sigix 静的経路には下表の MIME と `Cache-Control: no-store` が必要。
`430b484` 時点の sigix には、この MIME 表と静的経路への保存禁止ヘッダーの設定がない。
対応版の受け入れ試験を実施するまで、第4段を完了扱いにしない。

| 拡張子 | Content-Type |
| --- | --- |
| `.m3u8` | `application/vnd.apple.mpegurl` |
| `.mp4` | `video/mp4` |
| `.m4s` | `video/iso.segment` |

```sh
# 実 Toro・実 Herald と、FFmpeg を直接呼び出す試験用変換境界
SIGIL=/path/to/sigil ./tests/stage4.sh

# 対応版 sigix の静的・転送経路と、Chromium（Python Playwright が必要）
SIGIL=/path/to/sigil TORO_TEST_SIGIX=/path/to/sigix \
  TORO_TEST_ASSETS=/path/to/assets TORO_TEST_CHROMIUM=/path/to/chromium ./tests/stage4.sh
```

未対応版の上限・転送・公開前後の 404 を先行確認するには `TORO_TEST_SIGIX_LEGACY=1` を指定する。
このモードでは MIME と保存禁止ヘッダーの合格判定を省く。

## 第5段の通しの配備と観測

入口経路（`sigil-atlas-dns` → `sigil-shield-tls` → `sigil-aegis-waf` → `sigix` → `toro`）と `sigil-argus-observe` による観測を束ねた配備手順、実測に基づく受入上限・資源予算、運用注記、および依存部品の既知の契約ギャップは [docs/DEPLOY.md](docs/DEPLOY.md) にまとめた。

- 起動順序: `argus-observe` → `toro`（`TORO_ARGUS_PORT` を指定するとループバックの収集口へ構造化ログとメトリクスを送出。未設定・0・収集口停止時でも本体は継続動作）→ `sigix` → `aegis-waf` → `shield-tls` → `atlas-dns`
- 通し確認:

```sh
SIGIL=/path/to/sigil ./tests/stage5.sh
```


# sigil-lantern-stream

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

ADR 0080 決定 9 の第1段「契約と状態機械」と第2段「投稿とカタログ」は完了済み。第3段「実ワーカーで変換」は進行中。完了には、対応版の Herald と sigil-container を使った実 OCI ランタイムでの通し試験が必要。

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
公開ルートはコンテナから参照できない。HLS と配信世代の切替は第4段で扱う。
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

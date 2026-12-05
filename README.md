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

ADR 0080 決定 9 の第1段「契約と状態機械」は完了済み。第2段では、sigil-db と rune-auth に接続して、投稿とカタログを確認する。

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

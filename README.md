# uriboMCP

神戸大学生向けの、ローカルで動く MCP サーバーです。
BEEF+ の授業資料・課題・お知らせ、うりぼーネットの掲示、学部サイトのお知らせなどを
自分の PC に同期し、Claude Code・Claude Desktop・Codex・Hermes Agent などから
「締切の近い課題は？」「第 3 回の授業内容は？」「位数の定義がされたのって第何回？」のように聞けるようにします。

- 対象: 神戸大学生（Windows 11 or macOS）
- 大学非公式の個人開発ツールです。神戸大学とは関係がありません
- 同期したデータは自分の PC にだけ保存します

## インストール

### AI に任せる（おすすめ）

Claude Code や Codex など、PC 上でコマンドを実行できる AI エージェントに次の文を貼ります。

```text
https://github.com/Pinati-kobe/uriboMCP の docs/install-for-agents.md を読んで、
その手順どおりに uriboMCP をこの PC にインストールして。
```

AI がインストール先とデータの保存先を尋ね、途中でブラウザに設定フォームを開きます。
大学のログイン ID とパスワードはそのフォームに自分で入力します（AI には渡りません）。

### 手動でインストール

必要なもの: [Git](https://git-scm.com/)、[uv](https://docs.astral.sh/uv/)、Google Chrome。
Python は uv が自動で用意します。

```powershell
winget install --id Git.Git -e
winget install --id astral-sh.uv -e

git clone https://github.com/Pinati-kobe/uriboMCP.git "$env:USERPROFILE\uriboMCP"
cd "$env:USERPROFILE\uriboMCP"
uv sync

uv run uribo-mcp setup            # 保存先・同期する情報・大学アカウントを設定
uv run uribo-mcp doctor           # 環境の確認
uv run uribo-mcp refresh --wait   # 最初の同期（初回は数十分かかることがあります）
```

続けて [MCP クライアントへ登録](#mcp-クライアントへ登録) します。

## セットアップ

`uv run uribo-mcp setup` はブラウザに設定フォームを開きます。

- データの保存先と、教材の書き出し先
- 同期する情報
- 神戸大学アカウント（OS の資格情報ストアに保存）

「設定を保存」を押すと、入力したログインで大学の認証（KNOSSOS）に 1 回だけ実際にログインして確かめます
（ふつう数秒、大学側の応答が遅いと 2 分ほど）。ID かパスワードが違っていれば保存せず、その場で入力し直せます（3 回まで）。

保存先は OneDrive などクラウド同期の配下を避けてください。データベースが壊れることがあります。
設定は `config.local.toml` に書かれ、同じコマンドでいつでも変更できます。

フォームを使わずに指定することもできます。

```powershell
uv run uribo-mcp setup --no-ui --storage-dir "D:\uriboMCP-data" --sources beef,uribo,csi
uv run uribo-mcp auth setup       # 大学アカウントをターミナルで入力（同じく 1 回ログインして確認）
```

ログインの確認を省くには `setup` と `auth setup` に `--no-verify` を付けます。

| オプション | 内容 | 既定 |
| --- | --- | --- |
| `--storage-dir` | すべてのデータの基準フォルダ | `%USERPROFILE%\uriboMCP-data` |
| `--data-dir` | データベースとログ | `<storage>\data` |
| `--cache-dir` | ダウンロードした教材 | `<data>\cache` |
| `--export-dir` | 教材の書き出し先 | `<storage>\exports` |
| `--credentials-dir` | ログイン Cookie と OAuth ファイル | `<storage>\credentials` |
| `--sources` | 同期する情報（カンマ区切り） | 下表の「有効」 |
| `--force` | 既存の設定を置き換える（元のファイルは `.bak` に残る） | |

同期できる情報:

| ID | 内容 | 既定 |
| --- | --- | --- |
| `beef` | BEEF+ の授業資料・課題・お知らせ・時間割 | 常に有効 |
| `uribo` | うりぼーネットの掲示・休講補講（今週と翌週）・履修科目一覧と、その科目の公開シラバス（ログイン不要。記録するのは HTTP 200 と 404 だけで、それ以外の応答は次の同期で取り直す） | 有効 |
| `csi` | システム情報学部サイトの在学生向けお知らせ | 無効 |
| `pdf_calendar` | 学年暦 | 有効 |
| `newsnet` | 神戸大学ニュースネット | 有効 |
| `venture` | BEEF+ Venture（特定の 1 コースのみ対応） | 無効 |
| `moodle` | LMS BEEF（Moodle）の教材・課題・お知らせ | 有効 |
| `mail` | 大学メール | 無効 |

大学メールを同期するには、Google Cloud で自分用の Desktop OAuth クライアントを作り、
`<credentials>\google_client_secret.json` に置いてから `uv run uribo-mcp auth google` を一度実行します。

OCR は任意です。画像やスキャン PDF を読むには Tesseract（日本語データ）、PDF の OCR には
加えて Poppler の `pdftoppm` を PATH に置きます。無くても文字入り PDF と Office 文書は読めます。

Office 文書（docx / pptx / xlsx）は、展開後に読んだ合計が上限（`[documents]` の `max_file_bytes`、既定 100 MiB）を超えると `size_limit_exceeded` となり、本文は取り込まれません。

## MCP クライアントへ登録

`uv run uribo-mcp setup` の出力にある `config_path` を使います。

```powershell
# Claude Code
claude mcp add --transport stdio uribo-mcp --scope user `
  --env "URIBO_MCP_CONFIG=C:\Users\you\uriboMCP\config.local.toml" -- `
  uv --directory "C:\Users\you\uriboMCP" run uribo-mcp serve

# Codex
codex mcp add uribo-mcp `
  --env "URIBO_MCP_CONFIG=C:\Users\you\uriboMCP\config.local.toml" -- `
  uv --directory "C:\Users\you\uriboMCP" run uribo-mcp serve
```

Claude Desktop と MCPB バンドルの手順は [docs/client-setup.md](docs/client-setup.md) にあります。

## AI 向けスキル

`skills/uribo-mcp` は、AI に uribo-mcp の使い方（どのツールをどの順で使うか、検索のこつ、
抽出テキストの限界、勝手に同期しないこと）を教えるスキルです。Claude Code・Codex（ChatGPT
デスクトップアプリ）・Hermes Agent で同じフォルダを使えます。フォルダごとコピーします。

```powershell
# Claude Code
Copy-Item -Recurse .\skills\uribo-mcp "$env:USERPROFILE\.claude\skills\uribo-mcp"
# Codex / ChatGPT デスクトップアプリ
Copy-Item -Recurse .\skills\uribo-mcp "$env:USERPROFILE\.agents\skills\uribo-mcp"
# Hermes Agent（macOS / Linux では ~/.hermes/skills）
Copy-Item -Recurse .\skills\uribo-mcp "$env:LOCALAPPDATA\hermes\skills\uribo-mcp"
```

## 定期同期

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\Install-ScheduledSync.ps1
```

Windows タスクスケジューラに、全情報を毎日 7:00、BEEF+ を 8:00〜23:00 の 3 時間ごとに
同期するタスク（`UriboMCP-AllSync`、`UriboMCP-BeefSync`）を登録します。
ウィンドウは表示されず、入力フォーカスも奪いません。Windows にログオンしている間だけ動きます。
変更のない教材は再取得しません。ログは `<data>\logs` に残ります。

## 更新

`git clone` で入れた場合は、再ダウンロードせずに更新できます。MCP クライアントを閉じ、同期が走っていない
ことを確かめてから実行します。

```powershell
uv run --directory "$env:USERPROFILE\uriboMCP" python -m uribo_mcp update --check   # 遅れの確認だけ（何も変えません）
uv run --directory "$env:USERPROFILE\uriboMCP" python -m uribo_mcp update           # 更新
```

`git pull --ff-only`、`uv sync --locked`、`uribo-mcp doctor` の順に実行し、結果を JSON で出します。
Windows では `uribo-mcp.exe` を実行中のまま `.venv` を置き換えられないため、`uv run uribo-mcp update` ではなく
上の `python -m uribo_mcp update` を使います（macOS / Linux では `uv run uribo-mcp update` でも動きます）。
更新したら MCP クライアントを再起動してください。

- 終了コード 0: 最新、`--check` の報告、または更新完了
- 終了コード 2: 何も変えずに断りました。コミットしていない変更がある、上流ブランチが無い、上流ブランチと分岐している、
  同期中、Windows で `.venv` を使う他のプロセスがある、のどれかです（理由は JSON の `reason`）
- 終了コード 1: `git` か `uv sync` が失敗しました。自動では巻き戻しません。JSON に更新前後のコミットと
  手で直す手順が出ます
- 終了コード 3: `.git` が無い（zip で入れた、または MCPB）ため更新できません。MCPB は新しい `.mcpb` を
  入れ直し、zip は新しいフォルダに `git clone` して `config.local.toml` を移します

## 容量の確認と削減

```powershell
uv run uribo-mcp storage                        # 容量の内訳（読むだけ）
uv run uribo-mcp storage prune                  # 削減の計画と見込み量だけを出す（何も変えません）
uv run uribo-mcp storage prune --orphans --logs --history --apply  # 実際に削減する（対象を明示する）
uv run uribo-mcp storage prune --vacuum --apply # データベースも詰める（前後のサイズが出る）
```

`storage` は教材キャッシュ（科目・学期・拡張子ごと）、重複、孤立ファイル、データベースとログの大きさ、
各表の行数を JSON で出します。学期が見出しではなく idnumber からの推定のときは `term_estimated: true` です。
CLI だけの機能で、MCP ツールには出しません。

`storage prune` は `--orphans`（`--logs`、`--history`）で対象を選びます。対象を何も付けない計画の表示は、この 3 つの計画です
（`--vacuum` は必ず明示）。`--apply` が無ければ何も変えません。`--apply` には対象のフラグが 1 つ以上必要で、無いときは
何も消さず、使えるフラグを示して終了コード 2 で止まります。`--apply` は `sync.lock` を取り、同期中なら何もせず終了コード 2 で止まります。

- `--orphans`: どの添付からも参照されず、参照されているファイルとバイト単位で同一のキャッシュファイルだけを消します。
  参照されている重複や、同一の相手がいない孤立ファイルは表示だけで、教材は自動では消しません。
  サイズ 0 のファイル（`.keep` など）は重複として数えません
- `--logs`: ジョブのログを、ジョブ終了（記録が無ければファイルの更新）から 30 日後に消します。1 MiB を超えた `*.out` と `scheduler.log` は `.1` に回します
  （`rotated_logs` の `bytes` は、上書きされる古い `.1` の大きさ。無ければ 0。回したファイル自体の大きさではありません）
- `--history`: `sync_jobs` は終了から 30 日、`scrape_log` は 90 日（ソースごとの最新行と最新の成功行は残す）、`item_revisions` は 365 日を超えた行を消します
- `--vacuum`: 削除の後に VACUUM を行います

古い学期の教材は、消さずに別のフォルダ（外付けドライブなど）へ移せます。

```powershell
uv run uribo-mcp storage archive --before 2025H2 --to "E:\uribo-archive"           # 計画と見込み量だけ（何も変えません）
uv run uribo-mcp storage archive --before 2025H2 --to "E:\uribo-archive" --apply   # 実際に移す
uv run uribo-mcp storage restore --from "E:\uribo-archive" --apply                 # 元の場所へ戻す
```

- 対象は「同期されなくなった科目（`available=0`）で、学期が `--before` より前」のものだけです。
  `2025H2` なら 2025 年度の後期より前（〜2025 前期）を移します。前期・第1・第2クォーターが `H1`、
  後期・第3・第4クォーターが `H2` です。通年・集中など学期が分からない科目や、同期されている科目は移しません。
  idnumber からの推定で決まった学期も対象で、計画に `term_estimated: true` と出ます
- 1 ファイルずつ「コピー → sha256 の照合 → `attachments.local_path` の更新 → 元の削除」を行い、照合が合わなければ元を残します。
  失敗したものは `failed[]` に出て、終了コードは 1 です
- 移した記録は DIR の `archive-manifest.json` にだけ残ります（同期が `metadata_json` を書き換えても消えません）。
  このファイルと `files/` を一緒に保管してください。`restore` はこのファイルだけを見ます
- 抽出済みの本文はデータベースに残るので、移した後も検索と `read_document` は使えます。ファイルそのもの
  （書き出しなど）が要るときは `restore` で戻します
- `--apply` が無ければ何も変わりません（DIR も作りません）。`--apply` は `sync.lock` を取り、同期中は終了コード 2 で止まります。
  DIR はキャッシュの外にしてください

終了コード: 0 / 1（一部の削除に失敗。JSON の `failed` に出る）/ 2（同期中で断った）。

## 安全のための設計

- 自分のアカウントだけを対象にし、読み取りしかしません。課題の提出、テスト・アンケートの
  開始や回答、出席登録、フォーラムへの投稿は行いません（一覧上の状態と期限だけを記録します）
- 大学のログイン ID とパスワードは OS の資格情報ストアに、ログイン Cookie は Windows の DPAPI で
  暗号化して保存します。設定ファイルや MCP クライアントの設定には書きません
- 大学のサーバーへのリクエストは既定で 3 秒の間隔を空け、ログインの試行は Cookie が切れたときの 1 回だけです
- ID かパスワードが拒否されたら、ログインを保存し直すまで自動ログインを止めます（間違ったパスワードを
  定期同期のたびに送ってアカウントがロックされるのを防ぐため）。原因の分からない失敗が 3 回続いた場合は、
  再試行を 1 日 1 回までにします。状態は `uv run uribo-mcp doctor` の `kobe_login` で確認できます
- 教材ページを開くため、BEEF+ 側に閲覧記録が残ります。「閲覧で完了」の活動は完了扱いになることがあります

## 利用上の注意

- 神戸大学の情報セキュリティポリシーと各システムの利用規則に従って、自己責任で使ってください
- 授業資料の著作権は担当教員などにあります。同期した資料を許可なく共有・公開しないでください
- AI クライアントに資料を読ませると、その内容は利用している AI サービスに送られます。
  各サービスのデータの扱いを確認してください
- 大学側のページ構成が変わると同期できなくなることがあります。`get_source_health` と
  `<data>\logs` で状態を確認できます

## MCP ツール

時間割・締切・お知らせ:
`get_today` `get_week` `get_deadlines` `get_unread` `get_news` `get_notes` `get_item`
`get_course` `search_items` `mark_done` `get_source_health`

授業と教材:
`list_courses` `get_syllabus` `list_course_content` `get_course_content` `search_course_content`
`read_document` `build_study_context` `export_materials` `get_changes`
`get_notifications` `acknowledge_notifications` `start_refresh` `get_refresh_status`

検索と応答サイズの仕様は [docs/tool-contract.md](docs/tool-contract.md) にあります。

## LMS BEEF（Moodle）の同期

BEEF+ とは別の Moodle サイト `https://beef.center.kobe-u.ac.jp/<年度>/` の登録コースから、
教材・課題・お知らせ・締切を取り込めます。既定で有効です（不要ならセットアップで `moodle` を外します）。

- 読み取り専用です。小テスト・アンケート・出席はページを開かず、名前と期限だけを記録します。
  小テストが受験済みかどうかは、自分の成績表（コースのユーザレポート）に評点が付いているかで判断します
- 動画・音声ファイルは名前だけを記録し、ダウンロードしません
- 同じ年度・時間割コードの BEEF+ コースが 1 件だけあれば、その授業にまとめて保存します
- 提出状況は記録するだけで、完了チェックは変更しません
- 保存済み Cookie を優先し、切れていれば KNOSSOS に 1 回だけログインします
- フォーラム（お知らせ）の読み取りは、投稿のある実ページでは未検証です

## 開発

```powershell
uv sync --extra dev
uv run pytest
uv run ruff check .
```

不具合の報告や改善の提案は Issue へどうぞ。脆弱性は [SECURITY.md](SECURITY.md) の方法で報告してください。`csi` 以外は学部に依存しない作りですが、
システム情報学部以外では未検証です。

## ライセンス

[MIT License](LICENSE)

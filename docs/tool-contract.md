# 検索と応答サイズの仕様

長い同期は `start_refresh` がすぐに job ID を返します。完了は `get_refresh_status` で確認します（ジョブの `status` は `queued` / `running` / `deferred` / `completed` / `failed`）。
CLI の `uribo-mcp refresh`、MCP の `start_refresh`、定期同期のどの経路でも、開始前に
異常終了したジョブを回収します。`job_stale_hours`（既定 6 時間）を過ぎた `queued` /
`running` / `deferred` のジョブは `failed` になり、それより新しくても、`running` のまま同期ロックを
誰も持っていないジョブ（ワーカーが落ちている）は `failed` に回収します。
`queued` のジョブはワーカーがまだロックを取っていないだけの可能性があるため、
`job_stale_hours` を過ぎるまで回収しません。

`get_source_health` はソースごとの最新行（`status` `run_at` `new_items` `error_message`）に加えて、
`last_ok_at`（`status='ok'` の最新 `run_at`。最新行が error でも直前の成功が入る）、
`age_hours`（最終成功からの時間。1 回も成功していなければ `null`）、`stale`、`stale_after_hours`、
`enabled` を返します。しきい値の既定は `beef`・`moodle` が 10 時間、その他は 26 時間で、
`[sync.freshness_hours]` 表（キーはソース名か `default`）で上書きできます。有効なのに記録が
0 件のソースも `stale=true` で並べ、無効にしたソースの古い行は `enabled=false` のまま
`summary.stale` には数えません。`summary` は既存の `ok`・`error`・`total` に `stale` を足し、
最上位の `refresh_active` に実行中の同期ジョブ（`{job_id, scope, started_at}`）か `null` を返します。
鮮度はローカルの `scrape_log` と `sync_jobs` だけを読み、同期は開始しません。

`get_deadlines` の `date_from` / `date_to` は、`+09:00` や `Z` などタイムゾーン付きの
ISO 8601 も受け付け、JST に直してから比較します。DB 上で `available=0` になった項目
（非公開・削除・履修取消）は `get_deadlines` `get_today` `get_unread` `get_course` に出しません。

`get_changes` の `since` は ISO 8601 の日付または日時（`+09:00` や `Z` などタイムゾーン付きも可）を受け付けます。
時差の無い値は JST、日付だけ（例: `2026-12-17`）は JST のその日 0 時とみなし、UTC に直してから比較します。
空文字と `null` は指定なしとして扱い、解釈できない値はエラーになります。

うりぼーネットの掲示（source `uribo`、source_id `keiji/{type}/{genre}/{seq}`）は、未読一覧だけでなく
件数のあるジャンルの一覧をすべて読みます（1 回の同期で最大 6 ジャンル。掲示の詳細は開かないので既読にはなりません）。
`published_at` は「掲載日時」の列、`metadata` は `genre`・`posted_from`・`posted_until` です（既読・未読は入れません）。
掲示を `available=0` にするのは、件数のある全ジャンルを開けて、どのジャンルも表示件数以上を読めたときだけで、
対象は `keiji/` の行に限ります。件数が足りないとき、またはジャンル表にジャンルのリンクが 1 つも読めないときは、同期結果は `complete: false`（status は ok）で何も非公開にしません。
認証エラーのページ、ジャンル表の無いページ、途中のジャンルの失敗では既存の行を消さず、status は error です。

うりぼーネットの休講補講は、今週と翌週（ページの「週>>」リンクで開く）の 2 画面を読み、
表 `class_sessions`（date・period・course_code・status・room など）を週ごとに入れ替えます。
status は `kaiko`（開講）・`kyuko`（休講）・`hoko`（補講）・`kyoshitsu`（教室変更）・`jishu`（実習）です。
日付見出しが読めない、または「週>>」リンクが無いページの週には触らず、status は error です。
上の 5 つに無い状態のセルは `class_sessions` にも項目にも入れず、同期結果の `class_sessions.unknown_status` に件数だけ記録します（ページは失敗にしません）。
`kaiko` 以外のセルは category `class_change`（ラベル「休講・補講」）の項目にもなり、
source_id は `kyuko/{YYYYMMDD}/{時限}/{時間割コード}`、題名は「【休講】科目名 12/16 2限」の形、
`metadata` は `status`・`room`・`date`・`period`・`course_code`、教室変更は `body` に新しい教室を入れます。
`published_at` は最初に見つけた時刻のままで、重要度は時間割の科目なら `relevant` です。
読み直した週で消えた休講（取消し）は `available=0` になります。
授業ポートフォリオは今学期の履修科目一覧だけを読み、表 `registered_courses`
（年度・時間割所属コード・時間割コード・科目名・曜日時限・学期）に追記・更新します（詳細画面は開きません）。
1 回の同期でうりぼーネットに出す GET は、ログインが無ければ 12 件までです。

公開シラバスは、同期の最後（`uribo` の最後の段階）に、今回の取得で見えた履修科目の
`https://kym22-web.ofc.kobe-u.ac.jp/kobe_syllabus/{年度}/{所属}/data/{年度}_{コード}.html` のうち、
表 `syllabi` にまだ行が無いものだけを GET します（ログインも Cookie も使わず、間隔は `request_interval_seconds`
以上、1 回の同期で最大 20 件）。HTTP 200（ページ）と 404（ページが無い）の結果は、ステータスとともに 1 行記録し、二度と取りに行きません。
今回の取得で見えなかった前の学期の行（`registered_courses` に残っているもの）は取りに行きません。
200 と 404 以外の応答（5xx・リダイレクト・403 など）とタイムアウトなどの接続失敗は何も記録せず、次の同期で再試行します
（同期結果の `syllabi.retry_later` に件数。1 回の同期の上限 20 件には数えます）。シラバスの失敗は `uribo` の status に影響しません。
`syllabi` はスキーマ v3 で追加されました（v2 の DB は開くと v3 になり、既存の行は変わりません）。

`get_syllabus(course)` は授業名・授業ID・時間割コードで科目を引き、保存済みのシラバス
`{found, course, syllabus:{url, http_status, fetched_at, last_updated, fields:{見出し: 本文}, instructors:[{name, affiliation}], truncated}}`
を返します（取得はしません。まだ無ければ `syllabus` は `null`、取得済みの 404 は `http_status` と空の `fields`）。
`fields` は合計 `max_text_chars` 文字で切り、切ったときは `truncated` が `true` です。
`list_courses` の列 `academic_year`・`term`・`course_code`・`instructors`・`schedule_text`・`summary` は、BEEF+ の
科目ページ上部の見出しから同期のたびに保存します（年度・学期・時間割コード・担当教員の配列・
曜日と時限（例 `木曜日 3 限`）・科目概要の本文）。`fields="full"` はこの 6 列と
`metadata`（授業情報の本文 `online_info`、その更新日時 `online_updated_at` など）を返し、`fields="summary"` は
`id`・`source`・`idnumber`・`course_code`・`course_name`・`academic_year`・`term`・`schedule_text`・`available` だけを返します
（`instructors` と `summary` は `full` のみ）。見出しが無いページを読んだときは、保存済みの値を空で上書きせずそのまま残し、
時間割の取得は科目の行を作る・復活させるだけで、これらの列を書き換えません（科目名だけは時間割の名前が優先です）。
`list_courses`（`fields="full"`）は、科目の `academic_year` と時間割コードで `syllabi` を読み出し時に結び付け（`courses` には書きません）、
`syllabus`（`{url, http_status, last_updated}` または `null`）と `shozoku_code` を足します。学期は
`courses` の値 → シラバスの「開講区分」 → BEEF+ の idnumber からの推定の順で求め、`academic_year`・`term` にその値を入れます。
推定のときだけ `term_estimated` が `true` です。`fields="summary"` の項目は変わりません。

`get_today` の `timetable[]` は、`room` が空なら同じ日・同じ時間割コードの `class_sessions` の教室で補い、
`status`（その枠の状態。うりぼーネットに無ければ `null`）を持ちます。`class_changes[]` は当日の
`kaiko` 以外のセルの一覧です（`date, weekday, period, start, course_code, course_name, status,
status_label, room, instructors`）。`get_week` は `cells[].room` を同じように補い、`cells[].state` に
`kaiko` 以外の状態名（`kyuko` など）を入れ、`class_changes[]` にその週（月〜日）の一覧を返します。
時間割に無い枠の補講は `cells` には出ず、`class_changes` にだけ出ます。

BEEF+ の科目ページの読み取り（`list_course_content`・`get_course_content` の元データ）:

- 課題の `body` は、課題詳細ページの Quill 編集欄（`reportContents`）の本文です。取れないときの予備は、見出しが
  ちょうど「内容」の欄だけで、「提出内容」のような利用者自身の入力欄は読みません。どちらも無ければ `body` は `null` です。
- テストの `submission_status` は、行の解答状態の欄（`exAnswerStatus`）だけから決めます（「解答済」は `submitted`）。
  欄が空なら `null` で、「未受験」とは言いません。アンケートは行の操作メニューのリンクから決めます（結果リンクがあれば
  `submitted`、回答リンクだけなら `not_submitted`）。行の題名の言葉（「テスト」など）は状態に使いません。
- 行の種類（教材・お知らせ・テスト・アンケート・課題）は、行の CSS クラスがあればそれが先に決め、題名の言葉より優先します。
- テスト・アンケート・出席の詳細ページは開きません。

一覧の `fields` は後方互換のため `"full"` が既定です。必要な基本項目だけに
絞る場合は `fields="summary"` を明示してください。検索の `include_text` も
既定は `true`（全文）です。`include_text=false` を指定すると、文書結果は
原文snippetと `text_chars` を保ったまま全文 `text` を省略します。
`build_study_context` の引用本文はこの軽量化に置き換わりません。

公開するitemの `metadata.attachment_manifest` からは、内部ダウンロード用の
`object_name` を除去します。これは意図的な応答互換性変更で、`fields="full"` や
全文検索でも同キーは返しません。同キーを参照していたクライアントは、公開の
attachment IDと `read_document` 等を使うよう変更してください。DBに保存された
manifest、同期処理、教材ファイルは変更しません。この除去はmanifest内の辞書項目に
限定され、他のmetadataを再帰的に秘匿化するものではありません。

検索はNFKC whole-string正規化・casefold・空白正規化による部分文字列一致です。
複数語で全語一致があればそれのみを返し、無ければANY（一致語数→score）へ
フォールバックします。これは旧来の厳密ANDのみの検索からの意図的な意味変更です。
`tokens_unmatched` はlimit適用前の検索スコープ（授業・種類・公開状態等）内で
無一致の語です。他授業・未同期・非公開資料を含む資料不存在の証明ではありません。
重複語は一致語数には数えませんが、従来同様scoreには重複分を反映します。
多数語はSQL式サイズを制御してPython scanに切り替え、語を切り捨てません。

readonly接続は全経路で `query_only=1`、reader timeout 5秒を適用します。
未作成・旧schema・不正versionでは初期化用writerが必要ですが、callerへのyield前に
readerへ切り替えます。schema検査のロック・I/O・破損例外はmigrationへ逃がしません。

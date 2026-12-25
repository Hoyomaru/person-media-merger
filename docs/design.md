# pmm 設計書

pmm の今の作りと決まりです。作りを変えたら、ここも同じ PR で直します。

- 正本がほかにあるもの: DB の形は [schema/pmm.sql](../schema/pmm.sql)、設定の既定値は [schema/config_defaults.toml](../schema/config_defaults.toml)、ワーカーの出力の形は [schema/worker_protocol.json](../schema/worker_protocol.json)、モデルは [models.md](models.md)
- コードのコメントの「design doc 6.3」は、この文書の 6.3 節を指す。**節番号は変えない**。なくなった節は、番号と行き先だけを残してある
- 作り直したときの設計書（旧 pmm との比べ・移行・決めた経緯・段階の計画）は、当時のまま [history/rewrite-design.md](history/rewrite-design.md) にある。「旧 pmm」は作り直す前の pmm のことで、コードはタグ `v25-final` にある

## 0. 前提と用語

持ち主の NAS と決まりで、設計に効くもの:

- **人物別ルートは、持ち主が作った分類フォルダ（ジャンル）で分かれている**。分類は 2 段以上になることがあり、人物フォルダの深さは決まっていない。写真・動画は基本的に人物のフォルダの中にだけある（分類フォルダに直接は置かれない）
- 実データを開発中の画面・テストで使わない。画面の確認も作り物のデータだけで行う

| 用語 | 意味 |
|---|---|
| ルート | 設定の `[[roots]]` に書いた最上位フォルダ。`kind` は `person`（人物別）・`unsorted`（まだ振り分けていない。Pre とも呼ぶ）・`genre`（どちらでもない） |
| 分類フォルダ | 人物別ルートの中で、人物をジャンル分けしているフォルダ。`kind = "genre"` のルートとは別物 |
| 振り分ける場所 | `unsorted` のルートと、人物別ルートの中の振り分けフォルダ（`role='sort'`） |
| data_dir | DB・特徴・サムネ・記録を入れるフォルダ。写真・動画のフォルダの外に置く |

---

## 1. 全体の形

```
┌────────────────────────── pmm.exe（Rust + GPUI）─────────────────────────┐
│ メイン窓：振り分け / 人物 / フォルダの役割 / 統合候補 / 混入候補 /          │
│           切り抜き / 検索 / 記録 / 処理                                    │
│ watch 小窓：エクスプローラーに追従（同じプロセスの 2 枚目の窓）               │
│                                                                            │
│ 移動・リネーム・退避・フォルダ操作・move_log・人物と判断の読み書き・サムネ表示 │
└──────┬───────────────────────────────────────────────────────▲──────────┘
       │ 子プロセス起動（引数）＋ stdin（取り消し・serve の要求）      │ stdout: JSON Lines
       ▼                                                       │ stderr: ログ
┌──────────────────── pmm-worker（Python 3.14・uv・CUDA）──────────────────┐
│ scan / analyze / folder-stats / match-people / framegrab / thumbs / crops / │
│ serve（顔の抽出・検索）/ probe / init / demo                                │
└──────┬─────────────────────────────────────────────────────────────────┘
       ▼
  data_dir/（下の表）
```

data_dir の中身:

| 場所 | 中身 |
|---|---|
| `pmm.sqlite`・`pmm.toml` | DB（WAL）と設定 |
| `features/<kind>/00001.f16` | 特徴。fp16 の行の並びで、ヘッダはない。**正しい行数は DB の `feature_shards.committed_rows` だけが決め**、書き手は開いたときにファイルをそこまで切り詰める。そのため、2 つの DB で同じファイルを共有しない |
| `thumbs/<id//1000>/<id>.jpg` | サムネ（画像は 1 枚、動画は 3×3）。切り抜きのコマは `thumbs/framegrab/` |
| `crops/` | 顔の切り抜き |
| `models/` | モデル（`[analysis] models_dir` で別の場所にできる） |
| `logs/`・`backups/` | 記録と、DB のバックアップ |
| `search_tmp/` | 検索に落とされたファイルの写し（答えのあとで消す） |

走査はワーカー（Python）が行う。NAS の走査は SMB の待ち時間がほとんどで、言語による差がないため。写真・動画のフォルダを書き換えるのは Rust だけで、それも持ち主の操作（移動・名前の変更・退避・フォルダの操作）だけ。

---

## 2. DB

### 2.1 方針

1. 「人物」を表として持つ（`persons`）。フォルダには役割（分類・人物・中身・グループ・振り分け）を 1 つ持たせる（`folders.role`）。人物のフォルダは、階層の深さではなく役割で決まる
2. 計算で作り直せるもの（候補・提案・推定）と、持ち主の判断（`verdicts`・持ち主が決めた役割・`move_log`）を分ける。前者は消して作り直してよく、後者は消さない
3. スキーマの正本は 1 つ（`schema/pmm.sql`）。**版の上げ下げは Rust 側が持つ**。ワーカーは版を確かめて、合わなければ止まるだけ
4. どのモデルで作った特徴かを、必ず `kind` で残す。違うモデルの特徴どうしは比べられない

### 2.2 表の一覧

| 表 | 中身 | 書くのは | 作り直してよいか |
|---|---|---|---|
| `meta` | 版・`data_version`・顔のモデルなど | 両方 | – |
| `files` | ルートの中のファイル | ワーカー（走査・解析）・Rust（移動） | いいえ |
| `frames` | 画像 1 枚、または動画のコマ | ワーカー | 再解析で入れ替え |
| `faces` | 見つけた顔（再解析で `id` が変わる） | ワーカー | 再解析で入れ替え |
| `feature_shards` | 特徴のファイルと、正しい行数 | ワーカー | いいえ |
| `face_vecs`・`frame_vecs` | 顔・コマの特徴が、どのシャードの何行目か | ワーカー | 再解析で入れ替え |
| `persons` | 人物 | Rust | いいえ |
| `folders` | 人物別ルートのすべてのフォルダと役割 | ワーカー（行・推定・統計）・Rust（持ち主の役割・人物） | 推定と統計だけ作り直す |
| `verdicts` | 持ち主の判断（別人・この人・この人ではない・見送り） | Rust | いいえ |
| `match_candidates` | 振り分けの候補 | ワーカー | はい |
| `person_pairs` | 統合候補 | ワーカー | はい |
| `member_outliers` | 混入候補 | ワーカー | はい |
| `person_reps` | 人物ごとの代表の顔 | ワーカー | はい |
| `framegrab_matches` | 見つかった切り抜き | ワーカー（作る）・Rust（`status`） | いいえ |
| `framegrab_checked` | 切り抜きを調べ終えた画像 | ワーカー | はい |
| `move_log` | 移動と取り消しの記録 | Rust | いいえ |
| `worker_runs` | ワーカーの実行の履歴 | ワーカー | いいえ |

### 2.3 DDL

正本は [schema/pmm.sql](../schema/pmm.sql)（版 5）。列の意味もそこのコメントにある。

版を上げるときは、`app/crates/pmm-db/src/lib.rs` の `UPGRADES` の説明に従う。古い版の DB は、アプリが開いたときにバックアップを取ってから上げる。

| 版 | 変わったこと |
|---|---|
| 1 | 最初の形 |
| 2 | `person_reps` を足した |
| 3 | `face_vecs`・`frame_vecs` と `meta.face_model` を足した。`match_candidates.via` に `scene` を足した |
| 4 | `framegrab_checked.kind` を足した |
| 5 | 古いモデル（buffalo_l・DINOv2）の特徴の場所をなくした |

### 2.4 フォルダの役割と人物の決まり

**役割の決め方**

- 走査（`scan`）が人物別ルートのすべてのフォルダに `folders` の行を作る
- `folder-stats` が統計を作り、`role_source='estimated'` の行の役割を推定し直す（4.3 節の手順）。**持ち主が決めた役割（`role_source='owner'`）は変えない**
- 持ち主は「フォルダの役割」画面で、入れ子の木に付いた印を見て、違うところだけ直す（6.3 節）
  - 直した役割が中身を持つもの（人物・グループ・振り分け）なら、その下の推定のフォルダはその場で「中身」にする（推定と同じ決め方）。持ち主が決めた下のフォルダはそのまま
  - 分類に直したときは、下のフォルダの役割は次の推定で決め直す
  - 直したらすぐ人物の同期を流す
- ファイルがどの人物に属するかは、いちばん近い上の `role='person'` のフォルダで決める

**人物の作り方**

- `folder-stats` が終わったら、Rust が `role='person'` で `person_id` の無いフォルダごとに `persons` の行を作り、主フォルダにする（名前はフォルダの末尾の名前）
- 今いる人物へファイルを移すとき、主フォルダがディスクに無ければ、作らずに走査を促す（アプリの外で名前か場所を変えたときに、古い名前の空のフォルダを作り直さないため）。フォルダを作るのは新しい人物のときだけ
- 一度人物になったフォルダは、推定では人物でなくならない（4.3 節）。変えるのは持ち主だけ
- 役割が人物でなくなったフォルダは `person_id` を外す。人物の行は残すが、フォルダが無ければ画面に出さない
- 同期は 1 つのトランザクションで行い、何か変わったときだけ `meta.data_version` を上げる。消えたフォルダ（`present=0`）には人物を作らない。人物に戻したフォルダには新しい人物ができる（前の人物とはつながない）

**人物の操作**

| 操作 | 何が起きるか |
|---|---|
| 名前を変える | 主フォルダの名前を変える（`rename_dir`）。同じ名前が既にあれば変えずに知らせる（人物名に連番を付けない） |
| 分類を変える | 人物フォルダごと別の分類フォルダへ移す（`move_dir`）。同じ名前が既にあれば移さずに知らせる |
| 統合（B を A へ） | ① 判断を記録する（B の `merged_into=A`）。② B のフォルダの中身を、**サブフォルダの階層を保ったまま** A の主フォルダへ移す（名前がぶつかれば連番）。① と ② は別の操作として記録し、② が失敗しても ① は残る（画面に「統合済み・移動待ち」）。どちらの名前と分類を残すかは選べる（既定はファイルの多いほう） |
| 統合の移動ができない | 別のデータセットにまたがると `MoveFileExW(flags=0)` は失敗する。その場合は B のフォルダを A の副フォルダとして残す。行は B の主フォルダのまま書き換えず、B の `merged_into` で A につながる（取り消しは `merged_into` を空にするだけで、B が元どおりになる）。「統合済み・移動待ち」は、統合された人物にまだフォルダがあること |
| 外へ出す（混入直し） | 選んだファイルを、別の人物の主フォルダ・新しい人物・Pre の決めた場所（`[move] takeout_dir`）のどれかへ移す |
| 新しい人物 | 名前と、作る場所（分類フォルダ）を選ぶ。フォルダを作り（`mkdir`）、そこへ移す |

**複数人と寄せ集め**

- 推定は、人物別ルートの中では**振り分けもグループも出さない**（分類でなければ人物）。1 人の顔が加工のありなしなどでいくつものまとまりに割れるので、顔のばらつきでは寄せ集めと見分けられないため。人物のフォルダに入った別人の写真は、混入候補（`outliers`）で見つける
- 寄せ集め（いろいろな人が混ざったフォルダ）は、持ち主が `R` で振り分け（`role='sort'`）にする。Pre と同じ振り分け画面で中身を各人物へ移して空にする
- 2〜3 人の組や、撮影元が同じなのでまとめているフォルダは、持ち主が `G` でグループ（`role='group'`）にして残す。解析の前でも後でも決められ、推定はこれを上書きしない
- `needs_check=1` の振り分けフォルダは、持ち主が役割を決めるまで、振り分けの画面に出さず、照合（`match-people` の `pre`）にも入れない
- 振り分けフォルダの中に人物やグループのフォルダがあれば、その中のファイルはその人物・グループのもので、振り分ける側には入れない（画面も照合も、上で一番近い「中身」以外のフォルダで決める）
- `group` のフォルダは振り分けの行き先として名前で選べるが、照合の参照には入れない（別人の顔が混ざって候補の精度が落ちるため）
- `group` のフォルダの下は、すべてそのグループの中身として扱う。サブフォルダの役割は推定しない（1 人だけのサブフォルダがあっても人物にしない）。人物ではないので、混入候補・統合候補・人物の代表顔にも出ない

### 2.5 空になったフォルダの片付け

- アプリ自身の移動で空になったフォルダだけを、移動の直後に自動で片付ける
- 中にごみファイル（`Thumbs.db`・`desktop.ini`・`.DS_Store`。設定で変えられる）だけが残っていれば、それを**退避先へ移す**（消さない。`retreat`）
- そのうえで `RemoveDirectoryW` でフォルダを消す（`rmdir`）。中身が 1 つでもあると必ず失敗するので、写真・動画を巻き込むことは仕組みとしてありえない
- 取り消しでは、フォルダを作り直し、退避したごみファイルを戻す

### 2.6 旧 DB からの移行

済んで取り除いた。記録は [history/rewrite-design.md](history/rewrite-design.md) の 2.6 節にある。新しい data_dir は `pmm-worker init` で作る。

---

## 3. 設定ファイル

`<data_dir>\pmm.toml`。`pmm-worker init` が `data_dir` と `[[roots]]` だけを書いて作る。書かないキーは [schema/config_defaults.toml](../schema/config_defaults.toml) の既定値になる。キーの意味もそこのコメントにある。

```toml
data_dir = "D:\\pmm-data"

[[roots]]        # kind = person | unsorted | genre
name = "人物別"
path = "\\\\nas\\share\\人物別"
kind = "person"
```

| 節 | 中身 |
|---|---|
| `[move]` | 退避先・ごみファイルの名前・人物から外したファイルを置くフォルダ |
| `[analysis]` | コマの間隔・動画の指紋の取り方・同時に動かす数・モデルの場所 |
| `[scan]` | 走査で入らないフォルダ |
| `[faces]` | 比べる顔の足切り |
| `[people]` | 顔のまとめ方・代表の顔の数・統合候補のしきい値 |
| `[lookup]` | 振り分けの候補のしきい値（顔の「高」「中」、フォルダ、場面） |
| `[framegrab]` | 切り抜き探しのしきい値 |
| `[media]` | 画像・動画・サイドカーの拡張子 |

- モデルの置き場所は `[analysis] models_dir`。空なら `<data_dir>\models`
- Rust と Python の両方がこのファイルを読む。**設定の正本は Rust 側の型**（`pmm-core::config`）。Rust は既定値にないキーを止め（書き間違いを黙って捨てないため）、Python は自分が使うキーだけを読む。既定値は両方のテストで突き合わせる
- 使わなくなった `[analysis] use_fp16` は、書いてあっても読み飛ばす

---

## 4. `pmm-worker`（Python CLI）

### 4.1 中の分け方

解析・顔のまとめ方・切り抜き探しなどの中心は、旧 pmm のコードを持ってきたもの（コメントの「carried over from the old pmm」）。旧 pmm のどのファイルから来たかは [history/rewrite-design.md](history/rewrite-design.md) の 4.1 節にある。

| 場所（`worker/src/pmm_worker/`） | 中身 |
|---|---|
| `cli.py`・`protocol.py`・`cancel.py`・`locks.py`・`errors.py` | コマンドの入口、JSON Lines の書き手、取り消し、ロック、終了コード |
| `config.py`・`db.py`・`init.py`・`demo.py`・`demo_faces.py` | 設定と DB、新しい data_dir、作り物のデモ |
| `scan.py`・`fs/` | 走査、動画の指紋、名前の決まり |
| `analysis/`・`media/`・`pool.py`・`dims.py` | 解析（モデル・特徴の保存・サムネ）、動画のコマ、特徴の次元 |
| `folder_stats.py`・`match_people.py`・`people/`・`knn.py` | 役割の推定、候補作り、近傍探索 |
| `framegrab/` | 切り抜き探し（粗い絞り込み・精査） |
| `serve.py` | 検索の常駐 |
| `thumbnails.py`・`crops.py`・`probe.py` | サムネ、顔の切り抜き、動くかの確認 |

### 4.2 呼び出しの共通の形

```
pmm-worker <コマンド> --data-dir <パス> [--config <パス>] [コマンドの引数]
```

- `--config` を省くと `<data-dir>/pmm.toml`。DB は `<data-dir>/pmm.sqlite`。開いたら `meta.schema_version` を確かめ、合わなければ終了コード 5
- **stdout は JSON Lines だけ**（1 行 1 オブジェクト、UTF-8、`\n`）。InsightFace の読み込み表示などは stderr へ回す（起動直後に `sys.stdout` を専用の書き手に差し替える）
- stderr はログ。Rust 側が `data_dir/logs/worker.log` に保存し、失敗時に「ログを開く」で見せる
- **取り消し**: Rust が stdin に `{"t":"cancel"}` を 1 行書く。ワーカーはファイル 1 つの区切りで止まり、書き終えたものは残す。10 秒で止まらなければ Rust がプロセスツリーを止める（Job Object）
- ワーカー側でも `data_dir/worker-gpu.lock`（GPU コマンド）・`worker-fs.lock`（scan）を取り、取れなければ終了コード 6。`worker-fs.lock` は、移動と取り消しのあいだアプリも取る（5.3）

| 終了コード | 意味 |
|---|---|
| 0 | 終わった |
| 1 | 失敗（想定外の例外。最後に `error` 行を出す） |
| 2 | GPU の失敗で止めた |
| 3 | 取り消しで止めた |
| 4 | 引数・設定の誤り |
| 5 | DB の版が合わない |
| 6 | 別のワーカーが動いている |

### 4.3 サブコマンド

| コマンド | 何をするか | 読む | 書く |
|---|---|---|---|
| `probe` | CUDA・モデルファイル・PyAV の確認。GPU 名・VRAM・各モデルの読み込み時間 | モデル | なし |
| `scan [--roots 名前,...]` | ルートを歩いて `files` を NAS に合わせる。人物別ルートのフォルダの `folders` 行を作り、消えたフォルダは `present=0`。ほかの場所へ動かされたファイル（エクスプローラーなどで）は、1 対 1 で中身が合えば元の行をそのまま使う。途中で止まった走査が残した行も、解析も判断もまだのものは次の走査でつなぐ（アプリが退避した行はつながない）。サイドカーは同じフォルダの写真・動画につなぐ（`x.jpg.xmp` は `x.jpg`、`x.xmp` は同じ名前の動画か写真、`x.ja.srt` のように言語の付いた字幕は `x`） | NAS | files（場所と指紋の列）, folders（行と present） |
| `analyze [--file-ids <JSON>\|-] [--limit N] [--retry-errors]` | `analysis_state='pending'` を解析。中身が壊れているなどで解析できないファイルは `error` にして理由（`analysis_error`）を残し、中身が変わるまで読み直さない。`--retry-errors` を付けると、それも `pending` に戻して解析する | files, NAS | files（解析の列）, frames, faces, frame_vecs, face_vecs, feature_shards, thumbs/ |
| `folder-stats` | 人物別ルートのフォルダの統計と、役割の推定（下記）。顔の特徴は `meta.face_model` のもの（`match-people` も同じ） | files, faces, face_vecs, 顔のシャード, folders | folders（統計と推定の列）, worker_runs |
| `match-people [--what pre,pairs,outliers] [--scene]` | 既定は全部。`pre`: 振り分ける側のファイルの候補（`match_candidates`。`--scene` を付けると、比べられる顔のないファイルに場面の似ている人物も出す）、`pairs`: 統合候補、`outliers`: 混入候補。丸ごと作り直す。`verdicts` の別人・not_member の組は出さない | files, faces, face_vecs, frame_vecs, シャード, folders, persons, verdicts | 上の 3 表, person_reps, worker_runs |
| `framegrab [--limit N]` | 切り抜きの粗探索（DINOv3）＋精査 | files, frames, frame_vecs, DINOv3 のシャード, NAS | framegrab_matches, framegrab_checked, thumbs/framegrab/ |
| `thumbs --file-ids <JSON>\|-` | 未解析のファイルのサムネだけを作る（CPU）。あるサムネは置き換えない（解析が作った動画の 3×3 は顔の切り抜きの元なので、ほかのコマで作り直さない） | NAS | thumbs/ |
| `crops --face-ids <JSON>\|- [--size 160]` | 顔の切り抜きを `data_dir/crops/<id//1000>/<id>_<size>.jpg` に作る（元のファイルから）。解析済みのファイルの顔だけ（変わったファイルの顔は位置がわからないので `failed`）。解析し直したファイルの前の顔の切り抜きは `analyze` が消す（顔の id は使い回されるので、残すと別の顔が出るため） | faces, NAS | crops/ |
| `serve` | 常駐して stdin の要求に答える（4.5 節） | files, faces, face_vecs, 顔のシャード, persons, folders | なし |
| `init --person-root ... [--unsorted-root ...]` | 空のフォルダに新しい data_dir を作る（写真・動画のフォルダの中と、空でないフォルダは断る） | – | 新 DB, `pmm.toml` |
| `demo --to <空のフォルダ>` | 作り物の data_dir とルートを作る（GPU もモデルも要らない） | – | 空のフォルダの中 |
| `ping` | ワーカーが動くかを確かめる（テスト用） | – | worker_runs |

**`folder-stats` の役割の推定**

1. 各フォルダについて、その下すべての顔（足切り後。動画 1 本からは 1 人につき 5 顔まで、フォルダごとに質の高い順に 3000 顔まで）を `group_faces` でまとめ、`top_share`・`second_share`・`n_clusters`・`top_face_ids` を出す
2. ルートから下へたどり、`role_source='owner'` の行はそのまま残して、その下だけを推定する。人物・中身・グループ・振り分けの下は（推定でも持ち主の決めた役割でも）推定せず、すべて**中身**にする。推定する行は次の順に当てはめる
   0. もう人物の行と結び付いている（`person_id` がある）人物のフォルダ → **人物のまま**。下の 1 に当てはまるときは `needs_check=1` にして、分類にするかは持ち主が決める。風景や友人のサブフォルダを 1 つ足しただけで分類に見えることがあり、変えると、その人物についての判断や統合が外れるため。その下にこの人物がいるフォルダは、1 人だけでも**分類**
   1. その下（子と、分類の子の下）に人物と推定されるものがあり、**別人**が 2 人以上いる → **分類**。子フォルダへ進む。人物ごとに一番大きなまとまりの顔の平均を取り、`cluster_sim` 以上似ていれば同じ人とみなす（年ごとのサブフォルダに分けた人物のフォルダは、人物のまま）
   2. それ以外 → **人物**（`needs_check=0`）。その下はすべて**中身**。顔がばらばらでも、フォルダの名前で人物を表しているとみなす（2.4 節）
3. 分類フォルダにファイルが直接ある場合（持ち主の NAS では基本的に無い）と、分類の下の顔の `top_share ≥ cluster_majority` の場合（人物のフォルダに別人のサブフォルダがあるのかもしれない）は `needs_check=1` にして画面で知らせる
4. 統計と役割はメモリの上で決め、最後に 1 つのトランザクションで書く（取り消せば何も書かない）。役割を書くのは、そのときまだ `role_source='estimated'` の行だけ。読んだあとに持ち主が役割を決めていたら、それに合わせて推定し直してから書く（決めたフォルダの下を、前の役割のまま書き戻さない）

推定では、`cluster_majority` と `min_faced_files` は分類の確かめる印（上の 3）にだけ使う

**`match-people` の中身**

1. 人物ごとの代表顔: 人物のフォルダ（中身を含む）の顔を足切りし、`group_faces` で一番大きなまとまりから `pick_reps`（`person_reps` に書く）。`group` のフォルダは使わない
2. `pre`: Pre ルートと `role='sort'` のフォルダ（`needs_check=1` のものは除く）の顔を問い合わせ、人物の全顔を参照にして、点数（下）の高い順に 3 人まで（`file_people_by_points`）。`not_member` の組は除く。同じ中身（`full_hash` か `fp` が一致）のファイルを持つ人物は `via='same_content'`・`score=1.0` で先頭に入れる
   - **点数**（`match_candidates.score`、`via='face'`）: 1 番似ている人物は、似ている度合い ＋（似ている度合い − 2 番目の人物の似ている度合い）− 差し引き。2 番目からは似ている度合いそのもので、1 番目の点数を超えない（1 番目が候補にならなければ、誰も候補にならない）。0〜1 に収める。似ている度合いは、ファイルの顔のうち、その人物に似ている順に 5 顔につき 1 顔（端数は切り上げ、12 顔まで）の平均で、顔が 5 つまでなら一番似た顔そのもの。差し引きは写真 0.07・動画 0.052 で、`[lookup]` の `mid`・`high` を前と同じ目盛りで使うためのもの。登録していない人は何人もに少しずつ似て、登録した人は 1 人だけに似ることを使う
   - ファイルがどの人物のものかは、その上で一番近い「中身」以外のフォルダの行で決める（`person` で `person_id` があればその人物。統合された人物は `merged_into` の先）。代表顔（`person_reps`）は `pre` では使わない
   - `not_member` は、取り消されておらず、決めたときの中身（`file_fp`）が今の `files.fp` と同じあいだだけ効く（`file_fp` が空なら中身によらず効く）。同じ中身の候補にも効く
   - `skip` のファイルにも候補は作る（「候補あり」から外すのは画面の側）。同じ中身は解析の前のファイルにも出す
   - 候補は 1 つのトランザクションで丸ごと書き換え（取り消せば何も書かない）、走り始めに読んだ `meta.data_version` を `worker_runs.data_version` に残す
   - 近傍探索は GPU（`pmm_worker/knn.py`）で、使えなければ numpy で同じ答えを出す。`--cpu` で GPU を使わない
   - `--scene`: 解析済みで、足切りを通った顔が 1 つもないファイルに、場面（SigLIP2）の似ている人物を `via='scene'` で足す。人物のフォルダの写真と動画のコマを参照にし、`[lookup] scene_min` 以上の人物を、同じ中身の候補と合わせて 3 人まで。`not_member` は顔と同じく効く。`q_face_id`・`ref_face_id` には、一番似ていた組の `frames.id` を入れる。外れが多いので、画面では顔の候補に数えない。場面の印を知らない古いアプリが顔の候補と取り違えないように、アプリが頼んだときだけ作る
3. `pairs`: 人物の代表顔どうしで組を作る（`people/pairs.py`）。`review_threshold` 以上、`different` の組は除く
4. `outliers`: 人物の各ファイルについて、自分の人物の代表顔との最高の似ている度合いと、他の人物との最高を比べる。別の人物のほうが `mid` 以上かつ自分より高い → `other_person`、まとまりの外 → `minority`。`member` 判断のあるファイルは出さない
   - 顔ごとに比べる。自分の人物の顔（別の人物のものでなく、自分の代表に `review_threshold` 以上似た顔）が 1 つでもあれば、ほかの人と写っていても出さない
   - `minority` は、一番大きなまとまりの外で、どの代表とも `review_threshold` 未満のもの。顔のあるファイルが `min_faced_files` より少ない人物には出さない。「もっと似ている人物」は空
   - 代表どうしが `propose_threshold` 以上似た 2 人（統合候補の「普通」）は、`different` の判断がなければ同じ人とみなし、互いを「別の人物」に数えない（1 人が 2 つのフォルダに分かれていると、半分のファイルが混入に見えるため）
   - `member` と `not_member` は、取り消されておらず中身が同じあいだだけ効く。`not_member` は、その人物を「もっと似ている人物」に出さず、自分の人物についての判断ならファイルごと出さない

### 4.4 JSON Lines 進捗の形式

すべての行に共通: `v`（形式の版、今は 1）・`t`（種類）・`ts`（ISO 8601、ミリ秒）。

| t | いつ | 中身 |
|---|---|---|
| `hello` | 起動して DB を開いた直後に 1 回 | `cmd`, `run_id`（`init`・`demo`・`probe` は `null`）, `worker_version`, `schema_version`, `pid` |
| `phase` | 段階が変わるとき | `id`（機械用の名前）, `label`（画面に出す日本語）, `total`（わからなければ null） |
| `progress` | 最短 200ms おき | `phase`, `done`, `total`, `rate`（任意）, `eta_s`（任意）, `counts`（例 `{"ok":120,"error":2,"retry":1}`） |
| `item` | エラー・警告を 1 件ずつ（成功は出さない） | `level`（`warn`/`error`）, `file_id`, `path`, `message`, `retry` |
| `result` | 終わる直前に 1 回 | コマンドごとの集計 |
| `error` | 失敗で終わるとき | `code`, `kind`（`gpu`,`db`,`config`,`busy`（ロックが取れない）,`internal`）, `message`（日本語）, `detail`（英語の例外文） |
| `reply` | `serve` が要求に答えるとき | `id`, `result` か `error`（4.5 節） |
| `bye` | 最後の行 | `status`（`done`/`failed`/`cancelled`/`aborted`）, `elapsed_s` |

```jsonl
{"v":1,"t":"hello","ts":"2026-12-15T10:00:00.000","cmd":"analyze","run_id":42,"worker_version":"2.0.0","schema_version":"5","pid":1234}
{"v":1,"t":"phase","ts":"...","id":"load_models","label":"モデルを読み込み中","total":null}
{"v":1,"t":"phase","ts":"...","id":"analyze","label":"解析","total":1830}
{"v":1,"t":"progress","ts":"...","phase":"analyze","done":120,"total":1830,"rate":14.2,"eta_s":120,"counts":{"ok":118,"error":1,"retry":1}}
{"v":1,"t":"item","ts":"...","level":"error","file_id":9012,"path":"\\\\nas\\...\\a.mp4","message":"デコードできません","retry":false}
{"v":1,"t":"result","ts":"...","done":1825,"errors":3,"retried":2,"timings":{"files_per_s":13.9}}
{"v":1,"t":"bye","ts":"...","status":"done","elapsed_s":131.5}
```

`result` の中身: `scan` は `{new, changed, unchanged, missing, renamed, moved, unreachable, errors, folders:{new, gone}}`（`unreachable` は届かなかったルートの名前。届かなくても終了コードは 0 で、`item` の `error` 行も出す）、`folder-stats` は `{folders, by_role:{category, person, sort, ...}, needs_check}`、`match-people` は `{pre:{files, files_with_rows}, reps:{persons, faces}, pairs:{pairs, propose}, outliers:{files, other_person, minority}, persons, ref_faces, query_faces}`（`reps` は `person_reps` に書いた人物と顔の数、`pairs` は `person_pairs` に書いた組の数と、そのうち `propose_threshold` 以上の数、`outliers` は `member_outliers` に書いたファイルの数と理由ごとの内訳）（作らなかったものは `null`）、`framegrab` は `{min_sim, k, images, candidates, pairs, processed, processed_pairs, matched, not_grab, nomatch, errors, skipped, left, left_pairs, fine_s, s_per_image, s_per_pair, timings}`（`images` は調べる画像、`candidates` はそのうち候補の動画がある画像、`pairs` はその組の数。`left`・`left_pairs` は `--limit` や取り消しで残った数。`s_per_image`・`s_per_pair` は精査の速さ）、`thumbs`/`crops` は `{made, skipped, failed}`（`skipped` は、`thumbs` では解析済み・サムネがある・画像と動画の行がないもの、`crops` では DB にない顔。`failed` は 1 件ずつ `item` の `warn` も出す）。

形式は `schema/worker_protocol.json`（JSON Schema）に書き、Python は出す行を、Rust は受け取る行をテストで突き合わせる。

### 4.5 `serve`（常駐モード）

- 起動: `pmm-worker serve --data-dir ...`。準備ができたら `hello` に `ready:true`
- 要求（stdin）: `{"id":7,"method":"extract_faces","params":{"path":"C:\\...\\drop.jpg"}}`
- 応答（stdout）: `{"t":"reply","id":7,"result":{...}}` か `{"t":"reply","id":7,"error":{"message":"..."}}`（ほかの行と同じく `v`・`ts` も付く。形は `schema/worker_protocol.json` の `reply`。読めない要求には `id` が `null`）。答えられない要求があっても `serve` は止まらない

| method | params | result |
|---|---|---|
| `extract_faces` | `path`（画像か動画） | `handle`, `faces: [{idx, bbox, det_score, quality, crop_jpeg_b64}]`（大きい順。動画は 1 人につき 1 つ）。ベクトルはワーカー内に `handle` で持つ（新しい 16 個まで） |
| `search` | `handle`, `face_idx`, `top_k`, `floor` | `persons: [{person_id, score, n_matched, face_id}]`, `files: [{file_id, score, face_id}]` |
| `same_content` | `path` | 同じ中身の `file_ids` |
| `status` | – | `model:"gpu"\|"cpu"\|"unloaded"`, `index_rows`, `index_data_version` |
| `shutdown` | – | 終了 |

- 顔の索引は最初の `search` で作り、`meta.data_version` が変わったら作り直す（顔のモデル・顔の数・解析済みのファイルが変わったときも。解析と走査は `data_version` を上げないため）
- 600 秒要求がなければモデルを手放す。GPU コマンドが始まるときは Rust が先に `serve` を止める（`{"t":"cancel"}`。それより前に送った要求には答えてから終わる）。`serve` は GPU の枠に入るが作業の一覧には出ない。GPU の作業が動いているか待っている間は起こさず、枠が空いたあとの次の検索で起こし直す（`pmm-worker-client` の `Queue::server`）
- 落とされたファイルは Rust がアプリの一時フォルダ（data_dir の `search_tmp`）にコピーしてから渡し、応答のあとで消す（一時ファイル。持ち主の写真ではない）

---

## 5. 2 つのプロセスと SQLite

### 5.1 接続の決まり

- どちらも `journal_mode=WAL`・`foreign_keys=ON`・`busy_timeout=5000`
- 書き込みは短いトランザクションで `BEGIN IMMEDIATE`（ワーカーは 1 ファイル 1 トランザクション、Rust は操作 1 回 1 トランザクション）。トランザクションの中で NAS を読まない（答えを待つ間、もう片方が書けなくなるため）
- 移動と取り消しの記録は、`busy_timeout` を過ぎても DB が空かなければ、60 秒まで待って書き直す（ファイルはもう動いているので、すぐにあきらめると記録がずれる）
- Rust の画面の読み込みは読み取り専用の接続を別に持つ

### 5.2 書いてよい列の持ち分

| 表・列 | Rust | ワーカー |
|---|---|---|
| `files`: root, rel_path, present（移動のとき） | ○ | – |
| `files`: 場所・種類・size・mtime・present・動画の fp・full_hash（走査のとき） | – | ○（scan） |
| `files`: 解析の列・画像の fp | – | ○（analyze） |
| `frames`, `faces`, `feature_shards`, `face_vecs`, `frame_vecs` | – | ○ |
| `folders`: 行の作成・present | ○（mkdir・move_dir・rename_dir のとき） | ○（scan） |
| `folders`: role・role_source='owner'・person_id・is_primary | ○ | – |
| `folders`: 統計・role（`role_source='estimated'` の行だけ）・needs_check | – | ○（folder-stats） |
| `persons`, `verdicts`, `move_log` | ○ | – |
| `match_candidates`, `person_pairs`, `member_outliers`, `person_reps`, `framegrab_checked`, `worker_runs` | – | ○ |
| `framegrab_matches` | status, decided_at | 行を作る |
| `meta` | schema_version, data_version | video_fp_settings（scan が最初に 1 回。違えば止まる） |

### 5.3 動いている最中にぶつかるとき

- **走査と移動**: どちらも `files` の場所の列を書くので、**同時には走らせない**（Rust の順番待ちで、走査中は移動のボタンを止める。逆に、移動中は走査を待たせる）。順番待ちはアプリ 1 つの中のことなので、アプリは移動・取り消し・起動時の後始末のあいだ `worker-fs.lock` も取る。毎晩の取り込みの走査や、二重に開いたアプリの移動とも重ならない（取れなければ移動せずに知らせる。起動時の後始末は次に開いたときに回す）
- **解析中に移動する**: ワーカーは古いパスで読もうとして見つからず、一時的な失敗として `pending` のまま次回に回る。害はない
- **解析中に走査する**: 走査は中身の変わったファイルを `pending` に戻す。ワーカーが同じファイルを書き終えると `done` で上書きされ、変更を見落とすおそれがある → ワーカーは書く前に `size, mtime_ns` が読み始めたときと同じか確かめ、違えば書かずに `pending` のまま残す
- **候補を作っている最中に移動・統合する**: 候補が少し古くなるだけ。Rust は移動のたびに `meta.data_version` を +1 し、`worker_runs.data_version` と比べて「候補が古い（N 回変わったあと）」と出す。移動済みのファイルは場所で候補の表示から外す。候補が作り直されて、見ているファイルの `1` `2` `3` の人物が変わったときは、押し間違えないように、そのあと 1 秒は振り分けの画面も小窓も `1` `2` `3` を受け付けない。移したあとに次の候補フォルダが自動で出たときと、小窓でエクスプローラーのフォルダが替わったときも、そのあと 0.4 秒は受け付けない（自分で `J`/`K` や木で選んだときは待たない）
- **移した直後に続けて移す**: ファイルが今どこにあるかを読み直し終わるまで、次の移動を始めない（前の一覧のまま、もう無いファイルを動かそうとしないように）
- **キーの押しっぱなし**: 矢印・`Home`/`End`・`PageUp`/`PageDown`（振り分けは `J`/`K` も）だけがくり返す。移動・判断・取り消しのキーは、離して押し直すまで 1 回だけ効く

### 5.4 Rust 側の順番待ち

- GPU 枠（analyze, folder-stats, match-people, framegrab, serve）: 同時に 1 つ
- ファイル枠（scan と、持ち主の移動操作）: 同時に 1 つ
- CPU 枠（thumbs, crops）: 同時に 1 つ
- 持ち主の移動と取り消しは待たない: ファイル枠でワーカーが動いているか待っているあいだはボタンと小窓の `1` `2` `3` を止め、動かしているあいだはファイル枠を押さえて走査を待たせる（`pmm-worker-client` の `Queue::hold`）
- 「処理」画面に順番待ちを出し、並べ替え・取り消しできる。「全部まとめて」ボタンは scan → analyze → folder-stats → （人物の行を作る）→ match-people → framegrab を続けて流す。毎晩の取り込み（`pmm --run-all`）も同じ順

---

## 6. Rust + GPUI 側の構成

### 6.1 リポジトリの形

```
person-media-merger/
├─ app/                          Rust ワークスペース
│  ├─ Cargo.toml
│  ├─ crates/
│  │  ├─ pmm-core/      設定の型・パスとルートの対応・name_key・連番の名前・エラー型。UI も DB も知らない
│  │  ├─ pmm-db/        rusqlite。schema/pmm.sql を include_str! で持ち、版を上げる。画面ごとの読み取り・バックアップ
│  │  ├─ pmm-fs/        MoveFileExW(flags=0)・RemoveDirectoryW・退避・move_log と組で動かす「操作」・取り消し・起動時の後始末
│  │  ├─ pmm-worker-client/  ワーカーの起動・JSON Lines・取り消し・Job Object・serve・順番待ち
│  │  ├─ pmm-shell/     前面エクスプローラーのフォルダと選択（Shell COM）・「エクスプローラーで開く」・短い名前を長い名前に直す
│  │  ├─ pmm-media/     サムネと顔の切り抜きの読み込み・LRU・サムネからの即席の顔切り抜き
│  │  ├─ pmm-domain/    振り分けの判定・人物の操作と退避の計画・人物の行の同期
│  │  └─ pmm-ui/        GPUI の画面と部品
│  ├─ pmm-app/          実行ファイル（main・窓の管理・全体ショートカット）
│  └─ tools/            本物のキーとマウスで画面を確かめる道具
├─ worker/                       Python（uv）。パッケージ名 pmm_worker
├─ schema/                       DB の形・設定の既定値・ワーカーの出力の形
├─ scripts/                      環境作り・確かめ・使う用の置き場へ入れる（6.6 節）・毎晩の取り込み
├─ tests/golden/                 Rust と Python で同じ答えになるべき例
└─ docs/                         この文書と記録
```

依存の向き: `pmm-app → pmm-ui → pmm-domain → {pmm-db, pmm-fs, pmm-media, pmm-shell, pmm-worker-client} → pmm-core`。下のクレートは上を知らず、真ん中の 5 つは互いに頼らない（`app/pmm-app/tests/deps.rs` が確かめる）。GPUI に頼るのは `pmm-ui` と `pmm-app` だけで、`pmm-domain` までは普通の `cargo test` で確かめる。

GPUI は crates.io の版を `Cargo.lock` で固定する。1.0 前で版ごとに API が変わるので、上げるときは別の PR でまとめて直す。

### 6.2 Python と答えを合わせる部分

| 処理 | 決まり | 突き合わせ |
|---|---|---|
| `name_key` | NFC に直して case folding（Python の `casefold` と同じ） | `tests/golden/name_key.json` |
| 連番の名前 | `name (2).ext`…、UTF-8 で 255 バイトまで、100 回まで | `tests/golden/numbering.json` |
| フォルダ単位の候補の判定（`judge`） | `[lookup]` のしきい値で決める | `tests/golden/judge.json` |
| 人物別ルートの中の振り分ける側のファイル | 上で一番近い「中身」以外のフォルダが、確かめる要のない振り分けフォルダのもの | `tests/golden/files_to_sort.json` |
| パスとルートの対応 | 大文字小文字を区別しない（`ntpath.normcase` と同じ） | `tests/golden/path_root.json` |

golden は、`files_to_sort.json` のほかは旧 pmm の答えを固定したもので、手で直さない。JSON は ASCII（`\u` で書く）にして、エディタなどが名前の正規化を変えられないようにしてある。DB の表と索引の一覧（`tests/golden/schema_objects.json`）だけは、schema と一緒に直す。

### 6.3 画面の構成

画面の方針:

- **写真が主役**: 背景は暗い無彩色。文字は小さめ、写真と顔は大きく。サムネの大きさは Ctrl+ホイールで 5 段階
- **キーボードだけで最後までさばける**。マウスでも同じことができる。使えるキーは画面の下に常に出す
- **選ぶ → 行き先を決める → 動く → 下に「元に戻す」が数秒出る**、の流れをすべての移動で同じにする
- 一覧はすべて仮想化（見えている行だけ描く）。10 万件でも 60fps を目標
- 長い処理は「処理」画面と、窓の下の細い進捗帯に出す。画面は止めない

**メイン窓**（左に細い縦の切り替え、右が作業の場。`Ctrl+1`〜`Ctrl+9` で表の順に切り替える）

| 画面 | 中身 | 主なキー |
|---|---|---|
| 振り分け | 左: 振り分ける場所の木（Pre と、人物別の中の振り分けフォルダ。`needs_check=1` のものは役割が決まるまで出さない。候補ありの印・件数）。中央: サムネの格子（顔ありなしの印、未解析は灰色、「解析できない」は赤で、理由を右に出す）。右: 候補の人物 3 人（似ている度合い、こちらの顔と人物側の顔を並べる、「同じファイルあり」）。顔のないファイルには、場面の似ている人物を「場面」の印で出す（参考。候補ありには数えない）。下: 顔のないファイルも、フォルダで決まった人物へ一緒に移すかを既定で選んだ状態で見せる。「残り」の切り替えで、候補のないフォルダとファイルだけを並べる | `1`/`2`/`3` 候補へ移す、`D` のあと `1`/`2`/`3` で「この人ではない」（`not_member`。その人はすぐ候補から外れ、次の照合からも出ない）、`/` 人物を名前で探す、`N` 新しい人物、`S` 見送り（もう一度か `Ctrl+Z` で戻す）、`J`/`K` 次・前の候補ありフォルダ、`F` 顔のないファイルも一緒に移すか、`L` 「残り」、`A` 全部選ぶ、`Space` 大きく見る、`R` 候補を作り直す（`match-people`。作っている間も移せる）、`Ctrl+Z` 元に戻す |
| 人物 | 人物の一覧（代表の顔・名前・分類・件数・混入候補の数）。選ぶと右に中身の格子（サブフォルダごとに区切る）。混入候補は枠の色で示す | `↑`/`↓` 人物、`/` 名前で絞る、`F2` 名前を変える、`G` 分類を変える、`M` 統合、`X` 選んだファイルを外へ、`Enter` エクスプローラーで開く、`Ctrl+Z` 元に戻す |
| フォルダの役割 | 人物別ルートの入れ子の木。各フォルダに役割の印（分類・人物・中身・グループ・振り分け）と件数。`needs_check` のものは目立たせ、「確かめる」の切り替えでそれだけを出す。選んだフォルダの右に、上位 3 つの顔のまとまりの顔の帯 | `C` 分類、`P` 人物、`G` グループとして残す、`R` 振り分ける、`T` 「確かめる」の切り替え、`↑`/`↓`/`←`/`→` 木の移動 |
| 統合候補 | 2 人の顔の帯を上下に並べる（各 8 枚）。似ている度合い・件数・それぞれの分類。統合済みで移動待ちのものは先頭に | `Y` 同じ人（どちらを残すかを確かめて統合。移動待ちなら残りを移す）、`N` 別人（移動待ちなら統合をやめる）、`S` 見送り（アプリを閉じるまで。`V` で見送ったものも出す）、`←`/`→`/`Home`/`End` 前後、`Enter` 2 人のフォルダを開く、`Ctrl+Z` 戻す |
| 混入候補 | 人物ごとに、その人らしくないファイルの格子。各ファイルに「もっと似ている人物」 | `X` 外へ（もっと似ている人物が先頭）、`K` この人で合っている、`S` 見送り（アプリを閉じるまで）、`V` 見送ったものも出す、`↑`/`↓` 人物、`←`/`→` ファイル、`A` 全部選ぶ、`Space` 大きく見る、`Enter` エクスプローラーで開く、`Ctrl+Z` 元に戻す |
| 切り抜き | 左に画像、右に動画のその時刻のフレーム、間に NCC・一致点の数・倍率。「切り抜きではなさそう」の印 | `←`/`→`/`Home`/`End` 前後、`R` 退避、`D` 違う、`O` 動画を既定のアプリで開く（コマの時刻は下の行に出す）、`Ctrl+Z` 元に戻す |
| 検索 | 画像を落とす → 顔が並ぶ → 1 つ選ぶ → 似ている人物とファイル（同じ中身のファイルがあれば先頭）。結果から人物を開ける | `Ctrl+V` 貼り付けた画像かファイルで探す、`←`/`→` 顔、`↑`/`↓` 人物、`Enter` 人物を開く、`O` ファイルをエクスプローラーで開く |
| 記録 | move_log を操作ごとに新しい順。戻せるものに「元に戻す」、戻せないものに理由 | `↑`/`↓` 操作、`U` 選んだ操作を戻す、`Ctrl+Z` 最後の操作を戻す |
| 処理 | 走査・解析・推定・候補作り・切り抜き探しの実行、「全部まとめて」、解析できないファイルの件数と「もう一度解析する」、順番待ち、履歴、ログを開く | – |

毎晩の取り込みが飛ばされたか止まったときは、窓の上に知らせと「いま全部まとめて流す」を出す（`logs/nightly.json` を 2 秒おきに見るので、開いたまま夜を越しても出る）。PC が止まっていた夜は記録が残らないので、最後に終わった走査が 24 時間以上前なら「最後の取り込みから N 日以上たっています」と同じ場所に出す（勝手には始めない）。どちらも、そのあとに走査が終わるか、「閉じる」を押すと消える。最後の結果は「処理」にいつも出す。

**watch 小窓**（常に手前、はじめは 240×400px、位置と大きさを覚える）

- 前面のエクスプローラーが開いているフォルダ（選択があれば選んだファイル）を 0.5 秒ごとに読み、振り分ける場所（Pre か振り分けフォルダ）の中なら候補 3 人を顔つきで出す。外なら「振り分ける場所の外」とだけ出す。タブは、前面のタブの窓（`ShellTabWindowClass`）と突き合わせて決める。決められないときと、501 件以上を選んでいるときは、そう出して何も移さない
- `1`/`2`/`3`（小窓に焦点があるとき）またはボタンで移動 → 結果を 1 行で出し、「元に戻す」を数秒出す。何も選ばずに、下のフォルダにもファイルのあるフォルダを開いているときは、件数を出してもう一度押すのを待つ
- 「次の候補フォルダ」（`N`）でエクスプローラーをそこへ移す。「メインで開く」（`M`）で振り分け画面の同じフォルダを開く
- メイン窓と同じプロセスなので、状態（候補・取り消し）は共有

### 6.4 データの読み方

- 起動時に振り分ける側のファイル一覧と `match_candidates` をメモリに読む（小窓は NAS を読まない）
- `meta.data_version` を 2 秒おきに見て、変わったら必要な部分を読み直す（Rust 自身の書き込みで上げる）。ワーカーが終わったときは上げずに、アプリが順番待ちで終わりを見て読み直す（`match-people` の完了で上げると、作ったばかりの候補が「古い」になるため）
- サムネは `thumbs/<id//1000>/<id>.jpg` をそのまま読む。無ければ灰色の枠を出し、見えている未解析ファイルの id をまとめて `thumbs` に頼む
- 顔は `crops/` にあればそれ、無ければサムネから bbox で即席に切り抜いて出し、裏で `crops` に頼む

### 6.5 移動・退避・取り消しの決まり

1. 動かす前に計画を作る: 行き先のフォルダの今の名前一覧を読み、`name_key` で比べ、ぶつかれば連番。サイドカーは親と一緒に、親と同じ名前の付け方で
2. 計画を `move_log` に `state='planned'` で 1 トランザクションで書く
3. 1 件ずつ `MoveFileExW(src, dst, 0)`（上書きしない・コピーに逃げない）。成功したら同じトランザクションで `move_log.state='done'` と `files.root/rel_path` の付け替え（そこに古い行があれば `\x00gone:<id>` を付けて `present=0`）。フォルダの操作（`move_dir`・`rename_dir`）では、その下のすべての `files` と `folders` の行を付け替え、人物の主フォルダの名前が変われば `persons.name` も変える（取り消しでも同じ）。フォルダの操作は人物のルートの中どうしだけで、行き先に `name_key` で同じ名前があれば動かさない。中のファイルをほかのプログラムがつかんでいて断られたときは、1 秒ほど試し直す
4. 失敗（行き先がある・元が無い・別のデータセット）は `failed` と理由を書き、残りは続ける。最後に「N 件動かした / M 件動かせなかった（理由ごと）」。接続が切れたなど、動いたあとに返ることもあるエラーのときは、元と先を見直して決める。それでも分からなければ `planned` のまま（理由は `error` に）残し、「記録」の画面で知らせる。ディスクが答えなければ、残りは試さずに `failed` にする。「ディスクに届かない」（共有につながらない・ドライブが無い）を「そこに無い」と取り違えない
5. 移動で空になったフォルダは 2.5 節の決まりで片付ける（同じ操作の一部として記録）
6. 起動時に `planned` のまま残った行があれば（途中で落ちた）、元と先のどちらにあるかを見て `done` / `failed` に直す。両方にある・どちらにも無いときは直さずに画面で知らせる。取り消しの途中で落ちたときも同じように直す（8）
7. **取り消し**は操作（batch）単位。**後の操作がその操作のファイルやフォルダに触っていなければ、どの操作でも戻せる**。触っているかどうかは、`move_log` を `file_id` と、`src`/`dst` のパスの重なりで引いて調べる。触っていれば、先に戻すべき操作を示す。パスは同じ場所どうしで比べ、片方がフォルダの操作（`move_dir`・`rename_dir`・`rmdir`、後の操作なら `mkdir` も）のときだけ「中にある」も重なりとみなす。前の操作が作ったフォルダ（`mkdir`）へ後の操作がファイルを入れただけなら止めない（退避先のフォルダは 1 度作られて多くの操作が使うため）。そのフォルダは空でないので、取り消しでは残り、`undo_failed` になる。`Ctrl+Z` は、`done` の行が残る一番新しい操作か、途中で止まった取り消しの続きを戻す。最後まで試して `undo_failed` だけが残った操作は飛ばす（「記録」の画面からは何度でも試せる）
8. 戻すのも `MoveFileExW(dst, src, 0)`（`rmdir` はフォルダを作り直す）。元の場所に何かあれば戻さず `undo_failed`。1 件ごとに、動かす前にその行を `undo_failed`・`error` を「戻している途中です」にしておき、戻したら `undone` にする。その印のまま残った行は、起動時か、同じ操作をもう一度戻すとき（この操作の `planned` の行も一緒に見る）に、元と先のどちらにあるかを見て `undone`（戻っていた）か `done`（まだ）に直すので、取り消しは止まったところから続けられる。ディスクが答えなくなったときも、そこで止めて印を残す。統合の取り消しなら、最後まで戻ったときに統合の決定も外す。動かしている間と戻している間は、アプリの窓を閉じられない
9. 退避は「`<retreat_dir>\<dirname>\<ルート名>\<元の相対パス>`」へ移すだけ。消さない

DB のバックアップは、アプリを開いたときに 1 日 1 回、`data_dir/backups/` に `VACUUM INTO` で取り、7 世代残す。版を上げる前のもの（`pmm-v<版>-<日時>.sqlite`）は消さない。別のドライブへの写しは pmm では取らず、持ち主が `backups/` を自分のバックアップに入れる。

### 6.6 使う用の置き場

毎日使う pmm は、リポジトリとは別の 1 つのフォルダ（持ち主の PC では `E:\Apps\pmm`）にまとめて入れて動かす。開発中のブランチや作りかけのコードが、毎晩の取り込みや本番の DB に響かないようにするため。入れるのは `scripts\install_app.ps1` で、使う側が変わるのはこれを流したときだけ。

```
E:\Apps\pmm\
├─ pmm.exe            app\target\release\pmm.exe の写し
├─ worker\            worker\ の pyproject.toml・uv.lock・src\ の写しと、そこで作った .venv\（テストと lint の部品は入れない）
├─ schema\            ワーカーが動くときに読む schema\ の写し（アプリは include_str! で持つ）
├─ scripts\           毎晩の取り込み・その登録・ショートカットを作るもの
├─ installed.json     入れたときのコミットと日時
└─ data\              data_dir（DB・モデル・サムネ・記録）。install_app.ps1 は触らない
```

- アプリは自分より上のフォルダから `worker\.venv\Scripts\pmm-worker.exe` を探すので、入れた先のアプリは入れた先のワーカーを、リポジトリの `app\target\release\pmm.exe` はリポジトリのワーカーを使う
- アプリ・ワーカー・schema を同じコミットから一度に入れるので、DB の版がずれない
- 入れた先のアプリかワーカーが動いているあいだと、作業ツリーにコミットしていない変更があるときは入れない（`-AllowDirty` で入れられる）
- `scripts\` の 3 つは、1 つ上のフォルダに `pmm.exe` があればそれを、無ければリポジトリの `app\target\release\pmm.exe` を使う。毎晩の取り込みとショートカットは、入れた先の `scripts\` から登録する
- 開発の GPU テストに使うモデルの写しは、使う側の `data\models` とは別に、リポジトリのフォルダの `models\`（git の管理外）に置く。テストは本番の data_dir を使わない。`scripts\copy_models.py` も既定でここから写す

---

## 7. 段階的な実装計画

すべて済み（2026-12-22）。記録は [history/rewrite-design.md](history/rewrite-design.md) の 7 章と、[docs の案内](README.md) の「記録」にある。

---

## 8. テストと確かめ方の決まり

- 本物の写真・動画・設定・DB に触るテストやデモは書かない。作り物の DB・フォルダ木・動画だけを使う
- GPU が要るテストは、Python は `@pytest.mark.gpu`、Rust は `#[ignore]` で分ける
- Rust と Python で答えが同じであるべきものは `tests/golden/` で突き合わせる（6.2 節）
- 画面は、作り物のデモで 3 つの段で確かめる:
  - 窓を出さないテスト（GPUI の `TestApp`）で、キー操作のあとの状態と描いた結果を確かめる。`check.ps1` で回る
  - 本物の描画の絵は `#[ignore]` にして（`app/crates/pmm-ui/tests/snapshot.rs`）、画面を大きく変えたときに撮って見る
  - IME・ドロップ・エクスプローラー・常に手前は、作り物のデモを開いて、手で確かめる
- `scripts/check.ps1` と pre-push フックで確かめる。CI（`.github/workflows/ci.yml`）は同じものを回すだけで、GPU とモデルの要るテストは手元だけ

---

## 9. 作らないもの

| 作らないもの | 代わり |
|---|---|
| 重複探し（完全一致・似た画像・似た動画） | czkawka、Video Duplicate Finder |
| TrueNAS のスナップショットの確認 | 持ち主が NAS 側で定期的に取る |
| 移動ごとの DB の丸ごとバックアップ | 1 日 1 回のバックアップ（6.5 節） |
| 途中で落ちた操作の続きからの再開・曖昧なときの解決画面 | 起動時の `planned` の後始末（直せないものは知らせるだけ） |
| タグ付け・評価・言葉での検索 | – |

## 10. 危ないところ・11. 旧 pmm とのずれ・12. 決まったこと・13. まだ決まっていないこと

決めたときの記録なので、[history/rewrite-design.md](history/rewrite-design.md) の 10〜13 章へ分けた。今も効く決まりは、この文書のそれぞれの節に入れてある。

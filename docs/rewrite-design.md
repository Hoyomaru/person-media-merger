# pmm 作り直し設計書（Rust + GPUI 本体 ＋ Python ML ワーカー）

- 作成: 2026-12-15
- 状態: **作ったものは本番で使っている（2026-12-17 に切り替え）。** M0〜M4 の作る作業は済みで、残りは M5（片付け。[rewrite-m5-plan.md](rewrite-m5-plan.md)）。各段の計画は 7 章から開ける
- 読み方: 「現行」「旧」とあるのは作り直す前の pmm のことで、2026-12-22 に取り除いた（タグ `v25-final` にある）。0 章と 11 章は作り直しを決めたときの記録
- 対象: 現行 pmm（DB v25、`src/pmm/` 約 25,500 行）を、目的を絞って作り直す

## 0. この設計書の読み方と前提

現行コードで読んだ範囲と、そこからわかった事実を先に書く。設計の判断はこの事実に基づく。

| 読んだもの | わかったこと（設計に効くもの） |
|---|---|
| `schema.sql`（v25、58 表） | 解析の核は `files`/`frames`/`faces`/`feature_shards` の 4 表だけ。残りは重複・lumps・Pre 段階・1c 構成・タグ・移動バッチで、新しい目的では要らないか作り直す |
| `analysis/store.py` | 特徴量は `data_dir/features/{kind}/{shard:05d}.f16`（fp16 の行の並び、ヘッダなし）。**正しい行数は DB の `feature_shards.committed_rows` だけが決める**。書き手は開いたときにファイルを committed_rows まで**切り詰める** |
| `analysis/pipeline.py` | 1 ファイル = 1 トランザクション（faces→frames を消して入れ直す）。再解析で `faces.id` は変わる。サムネは `data_dir/thumbs/<id//1000>/<id>.jpg`（画像 256px、動画 3×3） |
| `analysis/models.py`, `dims.py` | 顔は InsightFace buffalo_l（512 次元、L2 正規化）、場面は DINOv2-small（384 次元）。SigLIP はタグ専用 |
| `framegrab/coarse.py`, `fine.py` | 粗探索は DINO ベクトルの GPU top-k（`dup/knn.py` に依存）、精査は特徴点＋相似変換＋NCC。結果は `framegrab_matches` と `dup_groups`/`dup_members` に書く |
| `people/decisions.py` | 現行の「人物」は DB に無く、`people_decisions` を union-find でまとめて毎回組み立てている |
| `people/source.py`, `folders.py`, `cluster.py` | 顔の足切り（det_score・face_px・yaw・blur）、顔のまとまり（`group_faces`）、フォルダの種類判定（single/multi/mixed/few/none） |
| `lookup/build.py`, `match.py`, `view.py`, `index.py` | watch 小窓の中身。Pre ファイルごとに上位 3 人（`lookup_files`）を作り、フォルダ単位の判定（`judge`）は小窓側で計算。同じ中身（full_hash/fp 一致）のファイルは確実な候補として扱う |
| `lookup/window.py`, `explorer.py` | tkinter 小窓。エクスプローラーの前面ウィンドウのフォルダと選択を Shell COM で読む |
| `scan/scanner.py`, `fs/fingerprint.py`, `fs/naming.py`, `fs/winmove.py` | 走査・動画の指紋・名前キー（NFC＋casefold）・連番の名前・`MoveFileExW(flags=0)`（上書きしない・コピーに逃げない） |
| `search/engine.py` | 顔検索は落とされた画像から顔を出し、保存済みの顔ベクトルと比べる。DB には書かない |

持ち主の NAS とこれまでの決まりで、設計に効くもの:

- **人物別ルートは、持ち主が作った分類フォルダ（ジャンル）で分かれている**。分類は 2 段以上になることがあり、人物フォルダの深さは決まっていない。人物別ルートの中では、写真・動画は基本的にフォルダの中にだけある（分類フォルダに直接は置かれない）
- 1a で退避した重複の実体はもう消えている
- 実データを開発中の画面・テストで使わない。新アプリの画面確認も作り物のデータだけで行う

用語: この設計書の**「分類フォルダ」**は、人物別ルートの中で人物をジャンル分けしているフォルダを指す。設定の `kind = "genre"` のルート（現行の「ジャンルルート」）とは別物。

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
│ serve（顔の抽出・検索）/ migrate                                            │
└──────┬─────────────────────────────────────────────────────────────────┘
       ▼
  data_dir/  pmm.sqlite（WAL）・features/{face,dino}/*.f16・thumbs/・crops/・logs/・backups/
```

走査はワーカー（Python）に置く。NAS の走査は SMB の待ち時間がほとんどで言語による差がなく、現行の走査（331 行とテスト）がそのまま使えるため。Rust がファイルシステムを書き換えるのは、持ち主の操作（移動・リネーム・退避・フォルダ操作）だけ。

---

## 2. 新 SQLite スキーマ（15 表）

### 2.1 方針

1. **新しい DB ファイルを別の data_dir に作る**。現行の `pmm.sqlite` と `data_dir` は読むだけにして残す（凍結。困ったときに戻る先）
2. `files`/`frames`/`faces`/`feature_shards` は**列も id もそのまま**持ってくる。`faces.emb_shard/emb_row`・`frames.dino_shard/dino_row` がシャードの行を指しているので、id と行番号を変えなければ GPU 再解析が要らない
3. **持ち主のこれまでの判断は引き継がない**（2.6 節。例外なし）。人物は、フォルダの構成と顔から推定し、持ち主が一度確かめて作る
4. 「人物」を表として持つ（`persons`）。フォルダには役割（分類・人物・グループ・振り分け・中身）を 1 つ持たせる（`folders.role`）
5. 計算で作り直せるもの（候補・提案・推定）と、持ち主の判断（verdicts・持ち主が決めた役割・move_log）を分ける。前者は消して作り直してよく、後者は消さない
6. スキーマの正本は 1 つ（`schema/pmm.sql`）。**版の上げ下げは Rust 側が持つ**。ワーカーは版を確かめて、合わなければ止まるだけ

### 2.2 表の一覧

| # | 表 | 由来 | 書くのは | 作り直してよいか |
|---|---|---|---|---|
| 1 | `meta` | 現行 | 両方 | – |
| 2 | `files` | 現行（列を 2 つ減らす） | ワーカー（走査・解析）・Rust（移動） | いいえ |
| 3 | `frames` | 現行そのまま | ワーカー | 再解析で入れ替え |
| 4 | `faces` | 現行そのまま | ワーカー | 再解析で入れ替え |
| 5 | `feature_shards` | 現行（kind を 2 つに） | ワーカー | いいえ |
| 6 | `persons` | 新規 | Rust | いいえ |
| 7 | `folders` | 新規（`people_folders` の考えを広げる） | ワーカー（行・推定・統計）・Rust（持ち主の役割・人物） | 推定と統計だけ作り直す |
| 8 | `verdicts` | 新規 | Rust | いいえ |
| 9 | `match_candidates` | `lookup_files` の考え | ワーカー | はい |
| 10 | `person_pairs` | `people_proposals`（pairs）の考え | ワーカー | はい |
| 11 | `member_outliers` | `people_proposals`（files/mix）の考え | ワーカー | はい |
| 12 | `framegrab_matches` | 現行（`group_id` をやめ `status` を足す） | ワーカー（作る）・Rust（status） | いいえ |
| 13 | `framegrab_checked` | 現行そのまま | ワーカー | はい |
| 14 | `move_log` | 新規（`batches`/`move_ops`/`dir_ops` の代わり） | Rust | いいえ |
| 15 | `worker_runs` | 新規（`people_runs`・`lookup_runs` などの代わり） | ワーカー | いいえ（履歴） |

### 2.3 DDL

```sql
-- 開く側が毎回: PRAGMA journal_mode=WAL; foreign_keys=ON; busy_timeout=5000

CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
-- 鍵: schema_version='1', migrated_from_v25 (JSON: 元 DB のパス・サイズ・mtime・各表の件数),
--     data_version (数: 候補の作り直しが要る変更のたびに +1。6.4 節),
--     video_fp_settings (JSON: 動画の指紋を取ったときの [analysis] の設定。scan が書く)

-- ===== 解析の核（現行と互換。id はそのまま持ってくる） =====
CREATE TABLE files (
    id                  INTEGER PRIMARY KEY,
    root                TEXT NOT NULL,          -- 設定の [[roots]] name
    rel_path            TEXT NOT NULL,          -- "\" 区切り
    kind                TEXT NOT NULL CHECK (kind IN ('image','video','sidecar','other')),
    parent_id           INTEGER NULL REFERENCES files(id),   -- サイドカーの親
    size                INTEGER,
    mtime_ns            INTEGER,
    fp                  TEXT NULL,              -- 動画: "size:blake2b128"（走査時）、画像: "b2:blake2b256"（解析時）
    full_hash           TEXT NULL,
    width INTEGER, height INTEGER, duration REAL, codec TEXT,
    keyframe_interval_s REAL, frame_interval_s REAL, audio_bps INTEGER NULL,
    analysis_state      TEXT NOT NULL DEFAULT 'pending' CHECK (analysis_state IN ('pending','done','error')),
    analysis_error      TEXT,
    model_failures      INTEGER NOT NULL DEFAULT 0,
    analyzed_at         TEXT NULL,
    present             INTEGER NOT NULL DEFAULT 1,
    UNIQUE (root, rel_path)
);
-- 現行から外す列: detail_q, detail_fp（重複検出だけが使っていた）
CREATE INDEX idx_files_fp        ON files(fp);
CREATE INDEX idx_files_full_hash ON files(full_hash);
CREATE INDEX idx_files_parent    ON files(parent_id);
CREATE INDEX idx_files_state     ON files(analysis_state);

CREATE TABLE frames (                                  -- 現行と同じ
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id),
    idx INTEGER NOT NULL, pts REAL NULL, phash INTEGER,
    dino_shard INTEGER, dino_row INTEGER,
    UNIQUE (file_id, idx)
);
CREATE INDEX idx_frames_file ON frames(file_id);

CREATE TABLE faces (                                   -- 現行と同じ
    id INTEGER PRIMARY KEY,
    file_id  INTEGER NOT NULL REFERENCES files(id),
    frame_id INTEGER NOT NULL REFERENCES frames(id),
    x1 REAL, y1 REAL, x2 REAL, y2 REAL,
    det_score REAL, face_px REAL, blur REAL, yaw REAL, pitch REAL, roll REAL,
    emb_shard INTEGER, emb_row INTEGER
);
CREATE INDEX idx_faces_file  ON faces(file_id);
CREATE INDEX idx_faces_frame ON faces(frame_id);

CREATE TABLE feature_shards (                          -- 現行と同じ。kind から 'siglip' を外す
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('dino','face')),
    path TEXT NOT NULL,                                -- "00001.f16"（data_dir/features/<kind>/ からの名前）
    dim INTEGER,
    committed_rows INTEGER
);

-- ===== 人物とフォルダ =====
CREATE TABLE persons (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,          -- 画面に出す名前 = 主フォルダの末尾の名前（名前を変えるとフォルダも変える）
    cover_face_id INTEGER NULL,           -- 代表の顔（REFERENCES なし: 再解析で faces.id が変わる。無ければ選び直す）
    merged_into   INTEGER NULL REFERENCES persons(id),   -- 統合された側。行は消さない
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX idx_persons_merged ON persons(merged_into);
-- フォルダを 1 つも持たない人物（役割を人物から外した等）は画面に出さない

-- 人物別ルート（kind=person）の中のすべてのフォルダ。走査が行を作り、消えたら present=0（行は消さない）
CREATE TABLE folders (
    id          INTEGER PRIMARY KEY,
    root        TEXT NOT NULL,
    rel_dir     TEXT NOT NULL,                 -- "" はルートそのもの
    present     INTEGER NOT NULL DEFAULT 1,
    role        TEXT NOT NULL DEFAULT 'unset' CHECK (role IN (
                    'category',   -- 分類フォルダ（人物をジャンル分けしている）
                    'person',     -- 人物フォルダ（その下はすべてこの人の中身）
                    'content',    -- 人物フォルダの中のサブフォルダ
                    'group',      -- 複数人のまま残すフォルダ（撮影元でまとめたものも。行き先には選べる。照合の参照には入れない）
                    'sort',       -- 中身を各人物へ振り分けて空にするフォルダ（寄せ集め・振り分けると決めた複数人）
                    'unset')),    -- まだ決まっていない（推定前）
    role_source TEXT NOT NULL DEFAULT 'estimated' CHECK (role_source IN ('estimated','owner')),
    needs_check INTEGER NOT NULL DEFAULT 0,    -- 推定が自信なし（複数人・寄せ集めで、グループか振り分けか決められない等）
    person_id   INTEGER NULL REFERENCES persons(id),   -- role='person' のときだけ
    is_primary  INTEGER NOT NULL DEFAULT 0,             -- 人物の移動先になるフォルダ（人物ごとに 1 つ）
    -- ここから下は folder-stats が作り直す統計（推定の材料・画面の表示用）
    n_direct      INTEGER,     -- このフォルダに直接ある写真・動画
    n_tree        INTEGER,     -- その下すべての写真・動画
    n_faced_tree  INTEGER,
    top_share     REAL,        -- その下の顔のあるファイルのうち、いちばん大きな顔のまとまりの割合
    second_share  REAL,
    n_clusters    INTEGER,     -- multi_share 以上の顔のまとまりの数
    top_face_ids  TEXT,        -- 上位 3 つのまとまりの代表の顔（JSON）。「誰と誰のフォルダか」を見せる
    stats_at      TEXT,
    UNIQUE (root, rel_dir)
);
CREATE INDEX idx_folders_person ON folders(person_id);
CREATE INDEX idx_folders_role   ON folders(role);
CREATE UNIQUE INDEX idx_folders_primary ON folders(person_id) WHERE is_primary = 1;

-- 新しいアプリで持ち主がした判断。作り直さない。同じ対象への判断は上書き（UNIQUE）、取り消しは revoked_at
CREATE TABLE verdicts (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN (
                    'different',     -- 人物 a と b は別人（統合候補に二度と出さない）
                    'member',        -- ファイルは人物 a の人（混入候補に二度と出さない）
                    'not_member',    -- ファイルは人物 a ではない（振り分け候補・混入判定で除く）
                    'skip')),        -- ファイルを見送った（中身が変わるまで振り分けの「候補あり」に出さない）
    a_person    INTEGER NULL REFERENCES persons(id),   -- skip のときは NULL
    b_person    INTEGER NOT NULL DEFAULT 0,             -- different のときだけ。a < b にそろえる
    file_id     INTEGER NOT NULL DEFAULT 0,             -- member / not_member / skip
    file_fp     TEXT,                                   -- 判断したときの中身。変わったら判断は効かない
    decided_at  TEXT NOT NULL,
    revoked_at  TEXT NULL,
    UNIQUE (kind, a_person, b_person, file_id)
);
CREATE INDEX idx_verdicts_file ON verdicts(file_id);

-- ===== 計算した候補（ワーカーが丸ごと作り直す） =====
CREATE TABLE match_candidates (       -- 振り分ける側のファイル（Pre と role='sort' のフォルダ）の「この人かも」上位 3 人
    file_id     INTEGER NOT NULL,
    rank        INTEGER NOT NULL,
    person_id   INTEGER NOT NULL,
    score       REAL NOT NULL,
    via         TEXT NOT NULL CHECK (via IN ('face','same_content')),   -- 同じ中身のファイルが人物側にある
    q_face_id   INTEGER, ref_face_id INTEGER,          -- 一番似ていた顔の組（画面で並べて見せる）
    run_id      INTEGER NOT NULL REFERENCES worker_runs(id),
    PRIMARY KEY (file_id, rank)
);
CREATE INDEX idx_match_person ON match_candidates(person_id);

CREATE TABLE person_pairs (           -- 統合候補: 同じ人らしい人物の組
    a_person INTEGER NOT NULL, b_person INTEGER NOT NULL,
    score REAL NOT NULL, n_matched INTEGER, n_reps INTEGER,
    a_face_id INTEGER, b_face_id INTEGER,
    run_id INTEGER NOT NULL REFERENCES worker_runs(id),
    PRIMARY KEY (a_person, b_person), CHECK (a_person < b_person)
);

CREATE TABLE member_outliers (        -- 混入候補: 人物フォルダの中の、その人らしくないファイル
    file_id INTEGER PRIMARY KEY,
    person_id INTEGER NOT NULL,
    own_score REAL,                   -- その人物の代表顔との一番高い似ている度合い（顔なしは NULL）
    best_other_person INTEGER NULL, best_other_score REAL NULL,
    reason TEXT NOT NULL CHECK (reason IN ('other_person','minority')),
    run_id INTEGER NOT NULL REFERENCES worker_runs(id)
);
CREATE INDEX idx_outliers_person ON member_outliers(person_id);

-- ===== 切り抜き =====
CREATE TABLE framegrab_matches (
    id INTEGER PRIMARY KEY,
    image_id INTEGER NOT NULL REFERENCES files(id),
    video_id INTEGER NOT NULL REFERENCES files(id),
    pts REAL, coarse_sim REAL, ncc REAL, inliers INTEGER, scale REAL,
    not_grab INTEGER,                 -- 画像のほうが大きい（切り抜きではなさそう）
    frame_thumb TEXT,                 -- "thumbs/framegrab/<id>.jpg"
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','retreated','dismissed')),
    decided_at TEXT NULL
);
CREATE INDEX idx_fgm_image  ON framegrab_matches(image_id);
CREATE INDEX idx_fgm_video  ON framegrab_matches(video_id);
CREATE INDEX idx_fgm_status ON framegrab_matches(status);

CREATE TABLE framegrab_checked (      -- 現行と同じ。kind は版 4 で足した（M4 計画 4.1）
    image_id INTEGER PRIMARY KEY REFERENCES files(id),
    fp TEXT, checked_at TEXT, matched INTEGER,
    kind TEXT NOT NULL CHECK (kind IN ('dino','dinov3'))  -- 'dino' は旧 pmm（DINOv2）が調べたもの
);

-- ===== 記録 =====
CREATE TABLE move_log (
    id          INTEGER PRIMARY KEY,
    batch       INTEGER NOT NULL,          -- 1 回の操作（ボタン 1 回・キー 1 回）。取り消しの単位
    seq         INTEGER NOT NULL,
    action      TEXT NOT NULL CHECK (action IN (
                    'move',        -- ファイルを移す
                    'retreat',     -- ファイルを退避先へ移す（切り抜き・ごみファイル）
                    'move_dir',    -- フォルダごと移す（人物を別の分類へ・統合で中身のサブフォルダごと）
                    'rename_dir',  -- フォルダの名前を変える（人物の名前の変更）
                    'mkdir',       -- フォルダを作った
                    'rmdir')),     -- 空になったフォルダを消した（RemoveDirectoryW: 中身があれば必ず失敗する）
    file_id     INTEGER NULL,
    src         TEXT NOT NULL,             -- 絶対パス
    dst         TEXT NOT NULL,             -- 絶対パス（連番リネーム後の実際の名前。rmdir では空）
    state       TEXT NOT NULL CHECK (state IN ('planned','done','failed','undone','undo_failed')),
    error       TEXT NULL,
    reason      TEXT NOT NULL DEFAULT '',  -- 'sort','merge','split','category','rename','framegrab','cleanup','manual'
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX idx_move_log_batch ON move_log(batch, seq);
CREATE INDEX idx_move_log_file  ON move_log(file_id);
CREATE INDEX idx_move_log_src   ON move_log(src);
CREATE INDEX idx_move_log_dst   ON move_log(dst);

CREATE TABLE worker_runs (
    id          INTEGER PRIMARY KEY,
    command     TEXT NOT NULL,             -- 'scan','analyze','folder-stats','match-people','framegrab','migrate' ...
    args_json   TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT NULL,
    status      TEXT NOT NULL CHECK (status IN ('running','done','failed','cancelled','aborted')),
    data_version INTEGER NULL,             -- 計算に使った meta.data_version（古さの判定）
    summary_json TEXT NULL
);
```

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
- 役割が人物でなくなったフォルダは `person_id` を外す。人物の行は残すが、フォルダが無ければ画面に出さない
- 同期は 1 つのトランザクションで行い、何か変わったときだけ `meta.data_version` を上げる。消えたフォルダ（`present=0`）には人物を作らない。人物に戻したフォルダには新しい人物ができる（前の人物とはつながない）

**人物の操作**

| 操作 | 何が起きるか |
|---|---|
| 名前を変える | 主フォルダの名前を変える（`rename_dir`）。同じ名前が既にあれば変えずに知らせる（人物名に連番を付けない） |
| 分類を変える | 人物フォルダごと別の分類フォルダへ移す（`move_dir`）。同じ名前が既にあれば移さずに知らせる |
| 統合（B を A へ） | ① 判断を記録する（B の `merged_into=A`）。② B のフォルダの中身を、**サブフォルダの階層を保ったまま** A の主フォルダへ移す（名前がぶつかれば連番）。① と ② は別の操作として記録し、② が失敗しても ① は残る（画面に「統合済み・移動待ち」）。どちらの名前と分類を残すかは選べる（既定はファイルの多いほう） |
| 統合の移動ができない | 別のデータセットにまたがると `MoveFileExW(flags=0)` は失敗する。その場合は B のフォルダを A の副フォルダとして残す。行は B の主フォルダのまま書き換えず、B の `merged_into` で A につながる（取り消しは `merged_into` を空にするだけで、B が元どおりになる）。「統合済み・移動待ち」は、統合された人物にまだフォルダがあること |
| 外へ出す（混入直し） | 選んだファイルを、別の人物の主フォルダ・新しい人物・Pre の決めた場所のどれかへ移す |
| 新しい人物 | 名前と、作る場所（分類フォルダ）を選ぶ。フォルダを作り（`mkdir`）、そこへ移す |

**複数人と寄せ集め**

- 寄せ集め（その下の顔がばらばら）→ `role='sort'`。Pre と同じ振り分け画面で中身を各人物へ移して空にする
- 複数人（2〜3 人のまとまりが大きい）→ 推定では `role='sort'`・`needs_check=1` にし、持ち主が「グループとして残す（`group`）」か「振り分ける（`sort`）」かを選ぶ。選ぶ画面には、上位 3 つの顔のまとまりを顔の帯で並べる
- `group` のフォルダは振り分けの行き先として名前で選べるが、照合の参照には入れない（別人の顔が混ざって候補の精度が落ちるため）
- `group` は 2〜3 人のフォルダに限らない。持ち主の NAS には、写っている人は別々だが**撮影元が同じなのでまとめている**フォルダが例外的にある。これも `group` として残す。顔はばらばらなので、推定だけでは寄せ集めと見分けられない。そこで次の 2 つを両方行う
  - **持ち主が先に決められる**：フォルダの役割の画面で、解析の前でも後でも `G` で `group` にできる（`role_source='owner'`）。推定はこれを上書きしない
  - **推定は寄せ集めを決めきらない**：顔がばらばらなフォルダも `needs_check=1` にする。`needs_check=1` の振り分けフォルダは、持ち主が `R`（振り分ける）か `G`（残す）を選ぶまで、振り分けの画面に出さず、照合（`match-people` の `pre`）にも入れない
- `group` のフォルダの下は、すべてそのグループの中身として扱う。サブフォルダの役割は推定しない（1 人だけのサブフォルダがあっても人物にしない）。人物ではないので、混入候補・統合候補・人物の代表顔にも出ない
- 撮影元でまとめたフォルダについて、まだ決まっていないこと（持ち主に確かめる）：フォルダの数と置き場所、写っている人が自分の人物フォルダも持つときに写真を人物フォルダ側へ写すか移すか（今は何もしない）、名前で見分けられるか（見分けられるなら推定で `needs_check=1` の理由として知らせる）
- **2026-12-17 の変更（移行のリハーサルの結果）**：人物別の中の顔がばらばらなフォルダは、推定では**人物**にし、確かめる印も付けない（旧 pmm と同じく、フォルダの名前で人物を表しているとみなす）。リハーサルでは、加工のありなしなどで 1 人の顔がいくつものまとまりに割れ、1 人のフォルダが 345 個「振り分け・確かめる」に外れたため。2〜3 人に分かれて見えるフォルダ（81 個）も、持ち主が見ると加工写真で割れた 1 人のフォルダで、人物別の中に 2 人組・グループのフォルダは無い。そのため、推定は人物別の中で**振り分けを出さない**（分類でなければ人物）。グループで残すフォルダは持ち主が `G` で決め、人物のフォルダに入った別人の写真は M3 の混入候補（`outliers`）で見つける

### 2.5 空になったフォルダの片付け

- アプリ自身の移動で空になったフォルダだけを、移動の直後に自動で片付ける
- 中にごみファイル（`Thumbs.db`・`desktop.ini`・`.DS_Store`。設定で変えられる）だけが残っていれば、それを**退避先へ移す**（消さない。`retreat`）
- そのうえで `RemoveDirectoryW` でフォルダを消す（`rmdir`）。中身が 1 つでもあると必ず失敗するので、写真・動画を巻き込むことは仕組みとしてありえない
- 取り消しでは、フォルダを作り直し、退避したごみファイルを戻す

### 2.6 現行 DB（v25）からの移行

**持ち主のこれまでの判断は引き継がない**。人物は、移行後にフォルダの構成と顔から推定し直し、持ち主が「フォルダの役割」画面で一度確かめて作る。引き継ぐのは解析の結果と切り抜きの結果だけ。

| 引き継ぐもの | 理由 |
|---|---|
| `files`・`frames`・`faces`・`feature_shards` と特徴量シャード、サムネ | GPU 再解析を避ける |
| `framegrab_matches`・`framegrab_checked` | 切り抜き探しのやり直しを避ける。結果だけを持ってきて、旧 pmm で「違う」とした組（dismissed）も `open` に戻す（判断は引き継がない） |

引き継がないもの: `people_decisions`・1c の `persons`/`person_folders`/`combos`/`categories`・`pre_*` の判断・`main_choices`・`bp_*`・`leftover_skips`・`lump_*`・`dup_*`・移動と退避の記録（`batches`/`move_ops`/`dir_ops`）。これらは凍結した旧 DB に残るので、必要になれば見られる。

**置き場所**: `pmm-worker migrate`（Python）。特徴量ストアの扱いを現行コードからそのまま使えるため。判断を引き継がないので、中身は SQL の写しとファイルのコピーだけになる。切り替えが済んだら M5 で消す。

```
pmm-worker migrate --from <旧 pmm.sqlite> --from-data <旧 data_dir> --to-data <新 data_dir> --config <新設定> [--dry-run]
```

**守ること**

- 旧 DB は `?mode=ro&immutable=1` で開く。旧 data_dir には書かない（WAL の DB は `mode=ro` だけでも隣に `-shm`・`-wal` ができるので `immutable` を付ける）。その代わり、旧 DB に中身のある `-wal` があれば始めずに止まり（旧 pmm が開いている）、終わったときに旧 DB の大きさ・更新時刻・`-wal` が始めと違えば名前を変えずに止まる
- 新 data_dir は既にある空のフォルダにする（`pmm.toml` とロックのファイルはあってよい）。`pmm.sqlite` が既にあれば止まる（上書きしない）。前の試しの残り（`pmm.sqlite.partial`・`features/`・`thumbs/`）があっても止まる。新 DB はまず `pmm.sqlite.partial` に作り、最後の検査が通ってから名前を変える
- `hello` の `run_id` は `null`（その時点では新 DB がない）。`worker_runs` の行は手順 2 で作り、その id は `result` の `run_id` で返す
- 旧 DB の版が `25` でなければ止まる
- 何度でもやり直せる（毎回、新しい data_dir に作る）。本番の切り替えまでは、この移行を**リハーサル**として繰り返す

**特徴量シャードをコピーする理由**: `FeatureStore` の書き手は、開いたときにシャードを**自分の DB の committed_rows まで切り詰める**。新旧で同じファイルを共有すると互いのデータを消し合う。ハードリンクも同じ実体なので不可。サムネ（`thumbs/`）は書き込みが必ず `os.replace` なので**ハードリンクでよい**。そのため新 data_dir は旧 data_dir と同じドライブに作る。

**手順**（各手順の件数を JSON Lines で出す。4.4 節の形式）

1. 検査: 旧 DB の `meta.schema_version='25'`、`PRAGMA integrity_check`、新 data_dir の空き容量 ≥ シャードの合計 × 1.1
2. 新 DB を作り `schema/pmm.sql` を流す。旧 DB を読み取り専用で `ATTACH`
3. `files`: 全行を id ごと写す（`present=0` や `\x00gone:` 付きの行も残す。frames・faces が指しているため）。`detail_q`/`detail_fp` は捨てる
4. `frames`・`faces`: 全行そのまま
5. `feature_shards`: `kind IN ('dino','face')` を id ごと写す。シャードファイルは **committed_rows × dim × 2 バイトだけ**コピーし、コピー後にその長さか確かめる。足りないファイルがあれば止まる
6. `thumbs/`（`framegrab/` 含む）と `models/`（顔と場面のモデルファイル）をハードリンク（別のドライブならコピー）。新しい設定の `[analysis] models_dir` が空でなければ、`models/` は写さない（2026-12-16 に決めた。12 章 Q12）
7. `framegrab_matches`: status は「その画像が旧 pmm で退避済み → 写さない」「それ以外 → `open`」（旧 pmm で「違う」とした組も `open`）。`framegrab_checked` はそのまま（写した組は再び探さなくても画面に出るので、探し直しは要らない）
8. `worker_runs` に `command='migrate'` の 1 行、`meta.migrated_from_v25` に元 DB の情報と各表の件数。旧 DB の `meta.video_fp_settings` を写す（写した指紋と同じ設定で走査させるため）
9. 検査:
   - `PRAGMA integrity_check`・`PRAGMA foreign_key_check` が空
   - 各表の件数が旧 DB と一致
   - 顔ベクトルを 1,000 件無作為に選び、旧シャードと新シャードで同じ値か
   - すべての `faces.emb_shard/emb_row` と `frames.dino_shard/dino_row` が committed_rows の範囲内か
10. `pmm.sqlite.partial` → `pmm.sqlite` に名前を変える

移行のあと、新しいアプリで `scan`（folders の行を作る）→ `folder-stats`（役割の推定）→ 持ち主が役割を確かめる → `match-people`、の順に進める。

`--dry-run` は手順 1 と各表の件数だけを出し、何も書かない。

**テスト**: `worker/tests/fixtures/schema_v25.sql`（`git show HEAD:src/pmm/schema.sql` で作る。旧 pmm の `tests/` は変えないのでワーカーの側に置く）と作り物の行・作り物のシャードで旧 DB を組み、移行の結果を確かめる。本物の DB は使わない。

---

## 3. 新しい設定ファイル

`pmm.toml`（新 data_dir に置く。旧 `config.toml` から必要な節だけ写した下書きを `pmm-core` の `config::draft_from_old` が作り、持ち主が確かめる。「処理」画面の移行のリハーサルが、`migrate` の前に呼ぶ。`migrate` は `--config` にこの下書きを受け取る）。下書きでは、写さなかった旧キーを先頭のコメントに並べる。節は、使うコードができたときに既定値と一緒に足し、そのとき旧キーからの写し方も足す。

```toml
data_dir = "D:\\pmm-data2"

[[roots]]        # 現行と同じ。kind = person | unsorted | genre
name = "人物"
path = "\\\\nas\\share\\人物別"
kind = "person"

[move]
retreat_dir = ""                              # 空なら各ルートの retreat_base
retreat_framegrab_dirname = "_フレーム切り抜き退避"
retreat_junk_dirname = "_ごみファイル退避"
junk_names = ["Thumbs.db", "desktop.ini", ".DS_Store"]

[analysis]   # 現行と同じキー（frame_interval_s, max_frames_per_video, video_fp_points, video_fp_chunk_bytes, io_threads, decode_workers, gpu_threads, use_fp16）と models_dir（空なら data_dir/models）
[faces]      # min_det_score, min_face_px, max_abs_yaw, min_blur（現行 [people] の足切り）
[people]     # cluster_sim, multi_share, cluster_majority, min_faced_files（現行 [folder] から）, reps_per_person, knn_k, partners_per_person, propose_threshold, review_threshold（M3 3.1）
[lookup]     # high, mid, folder_share, scene_min
[framegrab]  # coarse_top_k, coarse_min_sim, fine_min_inliers, fine_min_ncc, not_grab_scale, gpu_search
[scan]       # exclude_dirnames
[media]      # image_exts, video_exts, sidecar_exts
[backup]     # keep_days = 7（1 日 1 回の VACUUM INTO）
```

捨てる節: `[pre]`・`[scene]`・`[cleanup]`（`junk_names` は `[move]` へ）・`[dup]`・`[snapshot]`・`[web]`・`[search]`・`[tags]`・`[people] target_dir/unknown_dir/genre_unsorted/bulk_*`。

Rust と Python の両方がこのファイルを読む。**設定の正本は Rust 側の型**（`pmm-core::config`）。Python 側は自分が使うキーだけを読み、知らないキーは無視する。Rust 側は既定値にないキーを止める（書き間違いを黙って捨てないため）。既定値は `schema/config_defaults.toml` に 1 つ置き、両方のテストで突き合わせる。

---

## 4. `pmm-worker`（Python CLI）のインターフェース

### 4.1 現行コードから切り出すもの・捨てるもの

| 現行 | 扱い | 新しい場所 |
|---|---|---|
| `analysis/pipeline.py`, `models.py`, `features.py`, `store.py`, `thumbs.py` | そのまま持ってくる。`progress` を JSON Lines に差し替える。書く前に size/mtime を確かめる 1 行を足す（5.3 節） | `pmm_worker/analysis/` |
| `scan/scanner.py` | 持ってくる。`move_ops` を見る部分（`moved_away`）を外し、`folders` の行の作成と `present` の更新を足す | `pmm_worker/scan.py` |
| `media/frames.py` | そのまま | `pmm_worker/media/` |
| `fs/fingerprint.py`, `fs/naming.py` | そのまま（Rust 版の答え合わせの正本にもなる） | `pmm_worker/fs/` |
| `pool.py`, `dims.py` | そのまま | `pmm_worker/` |
| `dup/knn.py` の `gpu_top_k` と `GpuSearchUnavailable` だけ | 切り出す（framegrab と people が使う） | `pmm_worker/knn.py` |
| `framegrab/coarse.py`, `fine.py` | `dup_groups`/`dup_members` への書き込みを外し、`framegrab_matches` だけに書く | `pmm_worker/framegrab/` |
| `people/cluster.py`, `folders.py`, `source.py`（`load_faces`, `usable_face_files`）, `score.py`（`top_k`, `pair_score`, `pair_proposals` の核） | 持ってくる。`retreated_ids` は外す（退避したファイルは走査で人物別ルートの外になるので、`present` と場所だけで足りる） | `pmm_worker/people/` |
| `lookup/match.py`（`file_top_people`） | そのまま | `pmm_worker/people/match.py` |
| `lookup/index.py` の `same_files` | 考え方を持ってくる（`via='same_content'`） | `pmm_worker/people/match.py` |
| `search/engine.py` | モデルの読み込み・遊休で手放す・GPU が使えなければ CPU、の部分を持ってくる | `pmm_worker/serve.py` |
| `people/face_crop.py` | 持ってくる（`crops`） | `pmm_worker/crops.py` |
| `config.py`, `db.py` | 小さな版に書き直す（版を上げるのは Rust） | `pmm_worker/config.py`, `db.py` |
| それ以外（`web/`, `menu/`, `dup/`（knn 以外）, `lumps/`, `structure/`, `tags/`, `move/`, `people/` の残り, `lookup/` の残り, `search/index.py`, `cleanup.py`, `next_step.py`, `progress.py`, `runlog.py`, `envcheck.py`, `fpsettings.py`, `cli.py`） | 捨てる | – |

切り出した後のワーカーは、見込みで 5,000 行前後。

### 4.2 呼び出しの共通の形

```
pmm-worker <コマンド> --data-dir <パス> [--config <パス>] [コマンドの引数]
```

- `--config` を省くと `<data-dir>/pmm.toml`。DB は `<data-dir>/pmm.sqlite`。開いたら `meta.schema_version` を確かめ、合わなければ終了コード 5
- **stdout は JSON Lines だけ**（1 行 1 オブジェクト、UTF-8、`\n`）。InsightFace の読み込み表示などは stderr へ回す（起動直後に `sys.stdout` を専用の書き手に差し替える）
- stderr はログ。Rust 側が `data_dir/logs/worker-<run_id>.log` に保存し、失敗時に「ログを開く」で見せる
- **取り消し**: Rust が stdin に `{"t":"cancel"}` を 1 行書く。ワーカーはファイル 1 つの区切りで止まり、書き終えたものは残す。10 秒で止まらなければ Rust がプロセスツリーを止める（Job Object）
- ワーカー側でも `data_dir/worker-gpu.lock`（GPU コマンド）・`worker-fs.lock`（scan）を取り、取れなければ終了コード 6

| 終了コード | 意味 |
|---|---|
| 0 | 終わった |
| 1 | 失敗（想定外の例外。最後に `error` 行を出す） |
| 2 | GPU の失敗で止めた（現行 `AnalysisAborted`） |
| 3 | 取り消しで止めた |
| 4 | 引数・設定の誤り |
| 5 | DB の版が合わない |
| 6 | 別のワーカーが動いている |

### 4.3 サブコマンド

| コマンド | 何をするか | 読む | 書く |
|---|---|---|---|
| `probe` | CUDA・モデルファイル・PyAV の確認。GPU 名・VRAM・各モデルの読み込み時間 | モデル | なし |
| `scan [--roots 名前,...]` | ルートを歩いて `files` を NAS に合わせる（現行 `pmm scan`）。人物別ルートのフォルダの `folders` 行を作り、消えたフォルダは `present=0` | NAS | files（場所と指紋の列）, folders（行と present） |
| `analyze [--file-ids <JSON>\|-] [--limit N]` | `analysis_state='pending'` を解析（現行 `pmm analyze`） | files, NAS | files（解析の列）, frames, faces, frame_vecs, face_vecs, feature_shards, thumbs/ |
| `reembed [--limit N]` | 解析済みのファイルを読み直し、新しいモデルの特徴だけを足す（`docs/rewrite-models-plan.md` 3.18）。`faces`・`frames` の行は変えない。顔やコマが合わないファイルは書かずに数える（`unmatched`） | files, frames, faces, NAS | frame_vecs, face_vecs, feature_shards, files.model_failures |
| `compare-models [--cpu]` | 新旧の顔のモデルで人物の当て直し・候補作りを同じようにして、数字だけを並べる。場面のモデルの当て直しも測る（`docs/rewrite-models-plan.md` 3.20）。候補の表には書かない | files, folders, persons, verdicts, faces, face_vecs, frame_vecs | –（数字は `worker_runs.summary_json`） |
| `folder-stats` | 人物別ルートのフォルダの統計と、役割の推定（下記）。顔の特徴は `meta.face_model` のもの（`match-people` も同じ） | files, faces, face_vecs, 顔のシャード, folders | folders（統計と推定の列）, worker_runs |
| `match-people [--what pre,pairs,outliers] [--scene]` | 既定は全部。`pre`: 振り分ける側のファイルの候補（`match_candidates`。`--scene` を付けると、比べられる顔のないファイルに場面の似ている人物も出す）、`pairs`: 統合候補、`outliers`: 混入候補。丸ごと作り直す。`verdicts` の別人・not_member の組は出さない | files, faces, face シャード, folders, persons, verdicts | 上の 3 表, worker_runs |
| `framegrab` | 切り抜きの粗探索＋精査（現行 `pmm framegrab`） | files, frames, dino シャード, NAS | framegrab_matches, framegrab_checked, thumbs/framegrab/ |
| `thumbs --file-ids <JSON>\|-` | 未解析のファイルのサムネだけを作る（CPU）。あるサムネは置き換えない（解析が作った動画の 3×3 は顔の切り抜きの元なので、ほかのコマで作り直さない） | NAS | thumbs/ |
| `crops --face-ids <JSON>\|- [--size 160]` | 顔の切り抜きを `data_dir/crops/<id//1000>/<id>_<size>.jpg` に作る（元のファイルから）。解析済みのファイルの顔だけ（変わったファイルの顔は位置がわからないので `failed`） | faces, NAS | crops/ |
| `serve` | 常駐して stdin の要求に答える（4.5 節） | faces, face シャード, persons, folders | なし |
| `migrate ...` | 2.6 節 | 旧 DB, 旧 data_dir | 新 DB, 新 data_dir |

**`folder-stats` の役割の推定**（現行 `people/cluster.py`・`folders.py` の考えを、フォルダの下全体に広げる）

1. 各フォルダについて、その下すべての顔（足切り後。動画 1 本からは 1 人につき 5 顔まで、フォルダごとに質の高い順に 3000 顔まで）を `group_faces` でまとめ、`top_share`・`second_share`・`n_clusters`・`top_face_ids` を出す
2. ルートから下へたどり、`role_source='owner'` の行はそのまま残して、その下だけを推定する。人物・中身・グループ・振り分けの下は（推定でも持ち主の決めた役割でも）推定せず、すべて**中身**にする。推定する行は次の順に当てはめる
   1. その下（子と、分類の子の下）に人物と推定されるものがあり、**別人**が 2 人以上いる → **分類**。子フォルダへ進む。人物ごとに一番大きなまとまりの顔の平均を取り、`cluster_sim` 以上似ていれば同じ人とみなす（年ごとのサブフォルダに分けた人物のフォルダは、人物のまま）
   2. 顔のあるファイルが `min_faced_files` 未満 → **人物**（名前で人物を表しているとみなす）。`needs_check=1`
   3. `top_share ≥ cluster_majority` → **人物**。その下はすべて**中身**。`second_share ≥ multi_share` なら `needs_check=1`（いつも 2 人で写っているフォルダはこの形になる）
   4. 顔が 2〜3 人に分かれている（`top_share ≥ multi_share` かつ `second_share ≥ multi_share`）→ **振り分け**（`needs_check=1`。グループかどうかは持ち主が選ぶ）
   5. 顔がばらばら → **振り分け**（`needs_check=1`。撮影元でまとめたグループかもしれないので、持ち主が選ぶ。2.4 節）
3. 分類フォルダにファイルが直接ある場合（持ち主の NAS では基本的に無い）と、分類の下の顔の `top_share ≥ cluster_majority` の場合（人物のフォルダに別人のサブフォルダがあるのかもしれない）は `needs_check=1` にして画面で知らせる
4. 統計と役割はメモリの上で決め、最後に 1 つのトランザクションで書く（取り消せば何も書かない）。役割を書くのは、そのときまだ `role_source='estimated'` の行だけ

（2026-12-17 に変えた。2.4 節）分類でない推定の行は、上の 2〜5 の代わりに、すべて**人物**（`needs_check=0`）にし、その下はすべて**中身**にする。`cluster_majority` と `min_faced_files` は、分類の確かめる印（上の 3）にだけ使う

**`match-people` の中身**

1. 人物ごとの代表顔: 人物のフォルダ（中身を含む）の顔を足切りし、`group_faces` で一番大きなまとまりから `pick_reps`。`group` のフォルダは使わない
2. `pre`: Pre ルートと `role='sort'` のフォルダ（`needs_check=1` のものは除く）の顔を問い合わせ、人物の全顔を参照にして `file_top_people`。`not_member` の組は除く。同じ中身（`full_hash` か `fp` が一致）のファイルを持つ人物は `via='same_content'`・`score=1.0` で先頭に入れる
   - ファイルがどの人物のものかは、その上で一番近い「中身」以外のフォルダの行で決める（`person` で `person_id` があればその人物。統合された人物は `merged_into` の先）。代表顔（`pick_reps`）は `pre` では使わず、`pairs`・`outliers` と一緒に M3 で足す
   - `not_member` は、取り消されておらず、決めたときの中身（`file_fp`）が今の `files.fp` と同じあいだだけ効く（`file_fp` が空なら中身によらず効く）。同じ中身の候補にも効く
   - `skip` のファイルにも候補は作る（「候補あり」から外すのは画面の側）。同じ中身は解析の前のファイルにも出す
   - 候補は 1 つのトランザクションで丸ごと書き換え（取り消せば何も書かない）、走り始めに読んだ `meta.data_version` を `worker_runs.data_version` に残す
   - 近傍探索は GPU（`pmm_worker/knn.py`。旧 `dup/knn.py`）で、使えなければ numpy で同じ答えを出す。`--cpu` で GPU を使わない
   - `--scene`: 解析済みで、足切りを通った顔が 1 つもないファイルに、場面（SigLIP2）の似ている人物を `via='scene'` で足す。人物のフォルダの写真と動画のコマを参照にし、`[lookup] scene_min` 以上の人物を、同じ中身の候補と合わせて 3 人まで。`not_member` は顔と同じく効く。`q_face_id`・`ref_face_id` には、一番似ていた組の `frames.id` を入れる。外れが多いので、画面では顔の候補に数えない。場面の印を知らない古いアプリが顔の候補と取り違えないように、アプリが頼んだときだけ作る
3. `pairs`: 人物の代表顔どうしで `pair_proposals` の核。`review_threshold` 以上、`different` の組は除く
4. `outliers`: 人物の各ファイルについて、自分の人物の代表顔との最高の似ている度合いと、他の人物との最高を比べる。別の人物のほうが `mid` 以上かつ自分より高い → `other_person`、まとまりの外 → `minority`。`member` 判断のあるファイルは出さない
   - 顔ごとに比べる。自分の人物の顔（別の人物のものでなく、自分の代表に `review_threshold` 以上似た顔）が 1 つでもあれば、ほかの人と写っていても出さない
   - `minority` は、一番大きなまとまりの外で、どの代表とも `review_threshold` 未満のもの。顔のあるファイルが `min_faced_files` より少ない人物には出さない。「もっと似ている人物」は空
   - 代表どうしが `propose_threshold` 以上似た 2 人（統合候補の「普通」）は、`different` の判断がなければ同じ人とみなし、互いを「別の人物」に数えない（1 人が 2 つのフォルダに分かれていると、半分のファイルが混入に見えるため）
   - `member` と `not_member` は、取り消されておらず中身が同じあいだだけ効く。`not_member` は、その人物を「もっと似ている人物」に出さず、自分の人物についての判断ならファイルごと出さない

### 4.4 JSON Lines 進捗の形式

すべての行に共通: `v`（形式の版、今は 1）・`t`（種類）・`ts`（ISO 8601、ミリ秒）。

| t | いつ | 中身 |
|---|---|---|
| `hello` | 起動して DB を開いた直後に 1 回 | `cmd`, `run_id`（`migrate` は `null`）, `worker_version`, `schema_version`, `pid` |
| `phase` | 段階が変わるとき | `id`（機械用の名前）, `label`（画面に出す日本語）, `total`（わからなければ null） |
| `progress` | 最短 200ms おき | `phase`, `done`, `total`, `rate`（任意）, `eta_s`（任意）, `counts`（例 `{"ok":120,"error":2,"retry":1}`） |
| `item` | エラー・警告を 1 件ずつ（成功は出さない） | `level`（`warn`/`error`）, `file_id`, `path`, `message`, `retry` |
| `result` | 終わる直前に 1 回 | コマンドごとの集計 |
| `error` | 失敗で終わるとき | `code`, `kind`（`gpu`,`db`,`config`,`busy`（ロックが取れない）,`internal`）, `message`（日本語）, `detail`（英語の例外文） |
| `bye` | 最後の行 | `status`（`done`/`failed`/`cancelled`/`aborted`）, `elapsed_s` |

```jsonl
{"v":1,"t":"hello","ts":"2026-12-15T10:00:00.000","cmd":"analyze","run_id":42,"worker_version":"2.0.0","schema_version":"1","pid":1234}
{"v":1,"t":"phase","ts":"...","id":"load_models","label":"モデルを読み込み中","total":null}
{"v":1,"t":"phase","ts":"...","id":"analyze","label":"解析","total":1830}
{"v":1,"t":"progress","ts":"...","phase":"analyze","done":120,"total":1830,"rate":14.2,"eta_s":120,"counts":{"ok":118,"error":1,"retry":1}}
{"v":1,"t":"item","ts":"...","level":"error","file_id":9012,"path":"\\\\nas\\...\\a.mp4","message":"デコードできません","retry":false}
{"v":1,"t":"result","ts":"...","done":1825,"errors":3,"retried":2,"timings":{"files_per_s":13.9}}
{"v":1,"t":"bye","ts":"...","status":"done","elapsed_s":131.5}
```

`result` の中身: `scan` は `{new, changed, unchanged, missing, renamed, moved, unreachable, errors, folders:{new, gone}}`（`unreachable` は届かなかったルートの名前。届かなくても終了コードは 0 で、`item` の `error` 行も出す）、`folder-stats` は `{folders, by_role:{category, person, sort, ...}, needs_check}`、`match-people` は `{pre:{files, files_with_rows}, reps:{persons, faces}, pairs:{pairs, propose}, outliers:{files, other_person, minority}, persons, ref_faces, query_faces}`（`reps` は `person_reps` に書いた人物と顔の数、`pairs` は `person_pairs` に書いた組の数と、そのうち `propose_threshold` 以上の数、`outliers` は `member_outliers` に書いたファイルの数と理由ごとの内訳）（作らなかったものは `null`）、`framegrab` は `{min_sim, k, images, candidates, pairs, processed, processed_pairs, matched, not_grab, nomatch, errors, skipped, left, left_pairs, fine_s, s_per_image, s_per_pair, timings}`（`images` は調べる画像、`candidates` はそのうち候補の動画がある画像、`pairs` はその組の数。`left`・`left_pairs` は `--limit` や取り消しで残った数。`s_per_image`・`s_per_pair` は精査の速さ（M4 計画 4.3）。`--measure` のときは M4 計画 4.2 の形）、`thumbs`/`crops` は `{made, skipped, failed}`（`skipped` は、`thumbs` では解析済み・サムネがある・画像と動画の行がないもの、`crops` では DB にない顔。`failed` は 1 件ずつ `item` の `warn` も出す）、`migrate` は `{dry_run, counts:{files, frames, faces, feature_shards, framegrab_matches, framegrab_checked}, framegrab_skipped, shards:{files, bytes}, free_bytes, unknown_roots, fp_settings_differ}`（`--dry-run` でないときは加えて `run_id, thumbs:{linked, copied}, fp_settings_copied, vectors_checked`。`unknown_roots` は新しい設定の `[[roots]]` にない旧 DB のルート、`fp_settings_differ` は動画の指紋の設定が旧 DB と違うこと。どちらも `item` の `warn` 行も出し、止まらない）。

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
- 書き込みは短いトランザクションで `BEGIN IMMEDIATE`（ワーカーは 1 ファイル 1 トランザクション、Rust は操作 1 回 1 トランザクション）
- Rust の画面の読み込みは読み取り専用の接続を別に持つ

### 5.2 書いてよい列の持ち分

| 表・列 | Rust | ワーカー |
|---|---|---|
| `files`: root, rel_path, present（移動のとき） | ○ | – |
| `files`: 場所・種類・size・mtime・present・動画の fp・full_hash（走査のとき） | – | ○（scan） |
| `files`: 解析の列・画像の fp | – | ○（analyze） |
| `frames`, `faces`, `feature_shards` | – | ○ |
| `folders`: 行の作成・present | ○（mkdir・move_dir・rename_dir のとき） | ○（scan） |
| `folders`: role・role_source='owner'・person_id・is_primary | ○ | – |
| `folders`: 統計・role（`role_source='estimated'` の行だけ）・needs_check | – | ○（folder-stats） |
| `persons`, `verdicts`, `move_log` | ○ | – |
| `match_candidates`, `person_pairs`, `member_outliers`, `framegrab_checked`, `worker_runs` | – | ○ |
| `framegrab_matches` | status, decided_at | 行を作る |
| `meta` | schema_version, data_version | video_fp_settings（scan が最初に 1 回。違えば止まる） |

### 5.3 動いている最中にぶつかるとき

- **走査と移動**: どちらも `files` の場所の列を書くので、**同時には走らせない**（Rust の順番待ちで、走査中は移動のボタンを止める。逆に、移動中は走査を待たせる）
- **解析中に移動する**: ワーカーは古いパスで読もうとして見つからず、一時的な失敗として `pending` のまま次回に回る。害はない
- **解析中に走査する**: 走査は中身の変わったファイルを `pending` に戻す。ワーカーが同じファイルを書き終えると `done` で上書きされ、変更を見落とすおそれがある → ワーカーは書く前に `size, mtime_ns` が読み始めたときと同じか確かめ、違えば書かずに `pending` のまま残す
- **候補を作っている最中に移動・統合する**: 候補が少し古くなるだけ。Rust は移動のたびに `meta.data_version` を +1 し、`worker_runs.data_version` と比べて「候補が古い（N 回変わったあと）」と出す。移動済みのファイルは場所で候補の表示から外す

### 5.4 Rust 側の順番待ち

- GPU 枠（analyze, reembed, folder-stats, match-people, compare-models, framegrab, serve）: 同時に 1 つ
- ファイル枠（scan と、持ち主の移動操作）: 同時に 1 つ
- CPU 枠（thumbs, crops）: 同時に 1 つ
- 移行（migrate）はファイル枠に入れる。持ち主の移動と取り消しは待たない: ファイル枠でワーカーが動いているか待っているあいだはボタンと小窓の `1` `2` `3` を止め、動かしているあいだはファイル枠を押さえて走査を待たせる（`pmm-worker-client` の `Queue::hold`）
- 「処理」画面に順番待ちを出し、並べ替え・取り消しできる。「全部まとめて」ボタンは scan → analyze → folder-stats → （人物の行を作る）→ match-people を続けて流す

---

## 6. Rust + GPUI 側の構成

### 6.1 リポジトリの形

```
person-media-merger/
├─ app/                          Rust ワークスペース
│  ├─ Cargo.toml
│  ├─ crates/
│  │  ├─ pmm-core/      設定の型・パスとルートの対応・name_key・連番の名前・エラー型。UI も DB も知らない
│  │  ├─ pmm-db/        rusqlite。schema/pmm.sql を include_str! で持ち、版を上げる。画面ごとの読み取り関数
│  │  ├─ pmm-fs/        MoveFileExW(flags=0)・RemoveDirectoryW・退避・move_log と組で動かす「操作」・取り消し・起動時の後始末
│  │  ├─ pmm-worker-client/  ワーカーの起動・JSON Lines・取り消し・Job Object・serve・順番待ち
│  │  ├─ pmm-shell/     前面エクスプローラーのフォルダと選択（Shell COM, windows クレート）・「エクスプローラーで開く」
│  │  ├─ pmm-media/     サムネと顔の切り抜きの読み込み・LRU・サムネからの即席の顔切り抜き
│  │  ├─ pmm-domain/    振り分けの判定（lookup/view.judge の移植）・統合と分離と分類変更の計画・人物の行の同期
│  │  └─ pmm-ui/        GPUI の画面と部品
│  └─ pmm-app/          実行ファイル（main・窓の管理・全体ショートカット）
├─ worker/                       Python（uv）。パッケージ名 pmm_worker
├─ schema/
│  ├─ pmm.sql                    スキーマの正本
│  ├─ worker_protocol.json       JSON Lines の JSON Schema
│  └─ config_defaults.toml       設定の既定値
├─ tests/golden/                 Rust と Python で同じ答えになるべき例
└─ src/pmm/                      旧 pmm（本番の切り替えまで動く状態で残し、M5 で取り除く）
```

依存の向き: `pmm-app → pmm-ui → pmm-domain → {pmm-db, pmm-fs, pmm-media, pmm-shell, pmm-worker-client} → pmm-core`。下のクレートは上を知らない。`pmm-domain` までは GPUI に依存させず、普通の `cargo test` で確かめる。こうしておけば、M0 で GPUI が合わなかったときも画面のクレートだけを差し替えられる。

### 6.2 Python と答えを合わせる部分

走査を Python に置いたので、Rust で答えを合わせるのは移動に要る部分だけ。

| 処理 | 現行 | 合わせ方 |
|---|---|---|
| `name_key` | `unicodedata.normalize("NFC", s).casefold()` | `unicode-normalization` の NFC ＋ `caseless` の case folding。`tests/golden/name_key.json` |
| 連番の名前 | `name (2).ext`…、UTF-8 で 255 バイトまで、100 回まで | `tests/golden/numbering.json` |
| フォルダ単位の候補の判定 | `lookup/view.judge` | `tests/golden/judge.json`（入力の候補と出力） |
| パスとルートの対応 | `move/relocate.split` | `tests/golden/path_root.json`（Windows で作る。`ntpath.normcase` は OS の規則で小文字にする） |

golden は `scripts/export_golden.py` が旧 pmm のコードで作る（旧 pmm の環境で動かす。入力はすべてその中の作り物）。`check.ps1` が `--check` で、今のファイルが書き出し直しと同じかを確かめる。JSON は ASCII（`\u` で書く）にして、エディタなどが名前の正規化を変えられないようにする。

### 6.3 画面の構成

画面の方針（DESIGN.md は引き継がず、ここで決める）:

- **写真が主役**: 背景は暗い無彩色。文字は小さめ、写真と顔は大きく。サムネの大きさは Ctrl+ホイールで 5 段階
- **キーボードだけで最後までさばける**。マウスでも同じことができる。使えるキーは画面の下に常に出す
- **選ぶ → 行き先を決める → 動く → 下に「元に戻す」が数秒出る**、の流れをすべての移動で同じにする
- 一覧はすべて仮想化（見えている行だけ描く）。10 万件でも 60fps を目標
- 長い処理は「処理」画面と、窓の下の細い進捗帯に出す。画面は止めない

**メイン窓**（左に細い縦の切り替え、右が作業の場）

| 画面 | 中身 | 主なキー |
|---|---|---|
| 振り分け | 左: 振り分ける場所の木（Pre と、人物別の中の振り分けフォルダ。`needs_check=1` のものは役割が決まるまで出さない。候補ありの印・件数）。中央: サムネの格子（顔ありなしの印、未解析は灰色）。右: 候補の人物 3 人（似ている度合い、こちらの顔と人物側の顔を並べる、「同じファイルあり」）。下: 顔のないファイルも、フォルダで決まった人物へ一緒に移すかを既定で選んだ状態で見せる。「残り」の切り替えで、候補のないフォルダとファイルだけを並べる | `1`/`2`/`3` 候補へ移す、`/` 人物を名前で探す、`N` 新しい人物、`S` 見送り、`J`/`K` 次・前の候補ありフォルダ、`A` 全部選ぶ、`Space` 大きく見る、`Ctrl+Z` 元に戻す |
| 人物 | 人物の一覧（代表の顔・名前・分類・件数・混入候補の数）。選ぶと右に中身の格子（サブフォルダごとに区切る）。混入候補は枠の色で示す | `F2` 名前を変える、`G` 分類を変える、`M` 統合、`X` 選んだファイルを外へ、`Enter` 中身を開く |
| フォルダの役割 | 人物別ルートの入れ子の木。各フォルダに役割の印（分類・人物・中身・グループ・振り分け）と件数。`needs_check` のものは目立たせ、「確かめる」の切り替えでそれだけを出す。選んだフォルダの右に、上位 3 つの顔のまとまりの顔の帯 | `C` 分類、`P` 人物、`G` グループとして残す、`R` 振り分ける、`↑`/`↓`/`←`/`→` 木の移動 |
| 統合候補 | 2 人の顔の帯を上下に並べる（各 8 枚）。似ている度合い・件数・それぞれの分類。統合済みで移動待ちのものは先頭に | `Y` 同じ人（どちらを残すかを確かめて統合。移動待ちなら残りを移す）、`N` 別人（移動待ちなら統合をやめる）、`S` 見送り（アプリを閉じるまで。`V` で見送ったものも出す）、`←`/`→`/`Home`/`End` 前後、`Enter` 2 人のフォルダを開く、`Ctrl+Z` 戻す |
| 混入候補 | 人物ごとに、その人らしくないファイルの格子。各ファイルに「もっと似ている人物」 | `X` 外へ（もっと似ている人物が先頭）、`K` この人で合っている、`S` 見送り（アプリを閉じるまで）、`V` 見送ったものも出す、`←`/`→` ファイル、`Space` 大きく見る、`Ctrl+Z` 元に戻す |
| 切り抜き | 左に画像、右に動画のその時刻のフレーム、間に NCC・一致点の数・倍率。「切り抜きではなさそう」の印 | `R` 退避、`D` 違う、`O` 動画をその時刻で開く |
| 検索 | 画像を落とす → 顔が並ぶ → 1 つ選ぶ → 似ている人物とファイル（同じ中身のファイルがあれば先頭）。結果から人物を開ける | `Ctrl+V` 貼り付けた画像かファイルで探す、`←`/`→` 顔、`↑`/`↓` 人物、`Enter` 人物を開く、`O` ファイルをエクスプローラーで開く |
| 記録 | move_log を操作ごとに新しい順。戻せるものに「元に戻す」、戻せないものに理由 | `Ctrl+Z` 最後の操作を戻す |
| 処理 | 走査・解析・推定・候補作り・切り抜き探しの実行、「全部まとめて」、順番待ち、履歴、ログを開く | – |

**watch 小窓**（常に手前、200×360px 前後、位置と大きさを覚える）

- 前面のエクスプローラーが開いているフォルダ（選択があれば選んだファイル）を 0.5 秒ごとに読み、振り分ける場所（Pre か振り分けフォルダ）の中なら候補 3 人を顔つきで出す。外なら「振り分ける場所の外」とだけ出す
- `1`/`2`/`3`（小窓に焦点があるとき）またはボタンで移動 → 結果を 1 行で出し、「元に戻す」を数秒出す
- 「次の候補フォルダ」でエクスプローラーをそこへ移す。「メインで開く」で振り分け画面の同じフォルダを開く
- メイン窓と同じプロセスなので、状態（候補・取り消し）は共有

### 6.4 データの読み方

- 起動時に振り分ける側のファイル一覧と `match_candidates` をメモリに読む（現行 `LookupIndex` と同じ考え。小窓は NAS を読まない）
- `meta.data_version` を 2 秒おきに見て、変わったら必要な部分を読み直す（Rust 自身の書き込みで上げる）。ワーカーが終わったときは上げずに、アプリが順番待ちで終わりを見て読み直す（`match-people` の完了で上げると、作ったばかりの候補が「古い」になるため）
- サムネは `thumbs/<id//1000>/<id>.jpg` をそのまま読む。無ければ灰色の枠を出し、見えている未解析ファイルの id をまとめて `thumbs` に頼む
- 顔は `crops/` にあればそれ、無ければサムネから bbox で即席に切り抜いて出し、裏で `crops` に頼む

### 6.5 移動・退避・取り消しの決まり（最小限の安全機構）

1. 動かす前に計画を作る: 行き先のフォルダの今の名前一覧を読み、`name_key` で比べ、ぶつかれば連番。サイドカーは親と一緒に、親と同じ名前の付け方で
2. 計画を `move_log` に `state='planned'` で 1 トランザクションで書く
3. 1 件ずつ `MoveFileExW(src, dst, 0)`（上書きしない・コピーに逃げない）。成功したら同じトランザクションで `move_log.state='done'` と `files.root/rel_path` の付け替え（現行 `relocate.set_place` と同じ: そこに古い行があれば `\x00gone:<id>` を付けて `present=0`）。フォルダの操作（`move_dir`・`rename_dir`）では、その下のすべての `files` と `folders` の行を付け替え、人物の主フォルダの名前が変われば `persons.name` も変える（取り消しでも同じ）。フォルダの操作は人物のルートの中どうしだけで、行き先に `name_key` で同じ名前があれば動かさない
4. 失敗（行き先がある・元が無い・別のデータセット）は `failed` と理由を書き、残りは続ける。最後に「N 件動かした / M 件動かせなかった（理由ごと）」
5. 移動で空になったフォルダは 2.5 節の決まりで片付ける（同じ操作の一部として記録）
6. 起動時に `planned` のまま残った行があれば（途中で落ちた）、元と先のどちらにあるかを見て `done` / `failed` に直す。両方にある・どちらにも無いときは直さずに画面で知らせる
7. **取り消し**は操作（batch）単位。**後の操作がその操作のファイルやフォルダに触っていなければ、どの操作でも戻せる**。触っているかどうかは、`move_log` を `file_id` と、`src`/`dst` のパスの重なりで引いて調べる。触っていれば、先に戻すべき操作を示す。パスは同じ場所どうしで比べ、片方がフォルダの操作（`move_dir`・`rename_dir`・`rmdir`、後の操作なら `mkdir` も）のときだけ「中にある」も重なりとみなす。前の操作が作ったフォルダ（`mkdir`）へ後の操作がファイルを入れただけなら止めない（退避先のフォルダは 1 度作られて多くの操作が使うため）。そのフォルダは空でないので、取り消しでは残り、`undo_failed` になる
8. 戻すのも `MoveFileExW(dst, src, 0)`（`rmdir` はフォルダを作り直す）。元の場所に何かあれば戻さず `undo_failed`
9. 退避は「`<retreat_dir>\<dirname>\<ルート名>\<元の相対パス>`」へ移すだけ（現行と同じ形）。消さない

作らないもの: TrueNAS のスナップショット確認、移動ごとの DB の丸ごとバックアップ、中断した続きからの再開、曖昧なときの解決画面。DB のバックアップは起動時に 1 日 1 回、`data_dir/backups/` に `VACUUM INTO` で取り、7 世代残す。

---

## 7. 段階的な実装計画

**本番の切り替えは M2 の後**。M1 の時点では解析と候補作りがまだ無く、新しく届いたファイルを解析できないため。それまでの本番は旧 pmm のまま使い、新しいアプリは作り物のデータと、移行のリハーサルで作った新 DB で確かめる。リハーサルの新 DB では、**実際の NAS のファイルは動かさない**（移動を止める設定 `--dry-moves` で起動する）。

### M0 技術の見極め（1〜2 週）— 済み。GPUI に決まった（12 章）

GPUI を本命として試作で確かめる。日本語入力と常に手前の窓の 2 点は egui でも同時に試して比べる（半日程度）。合格しなければ代わり（第一候補 egui、次に Slint）を、比較と一緒に持ち主に出す。

| 確かめること | 合格の目安 |
|---|---|
| Windows で `gpui` をビルドして窓を出す（crates.io 版か git の固定リビジョンか決める） | 手元で `cargo run` が通る |
| 窓 2 枚（メイン＋常に手前の小窓）。小窓の位置・大きさの保存 | 小窓が他のアプリの手前に残る |
| JPEG サムネ 10 万件の仮想化した格子 | スクロールで 60fps 近く、メモリ 1GB 以下 |
| 入れ子の木（開け閉め・キー移動）を 1 万フォルダで | 固まらない |
| 日本語の入力（IME）で名前を変える | 変換中の文字が正しく出て、確定できる |
| エクスプローラーからのファイルのドロップ | パスが受け取れる |
| `windows` クレートで前面エクスプローラーのフォルダと選択を読む | 現行 `ShellExplorer.current()` と同じ答え |
| 子プロセスの stdout を読みながら画面を更新 | 毎秒 5 回の進捗で画面が固まらない |

### M1 移行 ＋ 走査 ＋ watch 小窓 ＋ 基本の移動 ＋ move_log

到達点: 作り物のデータ（とリハーサルの新 DB）で、watch 小窓から振り分ける側のファイルを人物フォルダへ移し、記録し、取り消せる。走査で DB が NAS に追いつく。

順番と確かめ方は [rewrite-m1-plan.md](rewrite-m1-plan.md)。下の表より先に、M0 で要った回り道（IME の候補の窓・画像を手放す数・短い名前を長い名前に直す・窓の部品）と TestApp のテストを共通の部品にする（計画書の段 A）。

| # | タスク | 場所 | 確かめ方 |
|---|---|---|---|
| 1.1 | `schema/pmm.sql`・`schema/config_defaults.toml`・`schema/worker_protocol.json` | schema/ | Rust と Python の両方のテストで読める |
| 1.2 | `worker/` の骨組み（uv、`pmm_worker`、`db.py`・`config.py`、JSON Lines の書き手、取り消し、終了コード、ロック） | worker/ | pytest |
| 1.3 | `pmm-worker scan`（現行 scanner の移植、folders の行と present） | worker/ | 現行の走査のテストを移植。作り物のフォルダ木 |
| 1.4 | `pmm-worker migrate`（2.6 節） | worker/ | 作り物の v25 DB とシャードでのテスト。件数・ベクトル一致・FK 検査 |
| 1.5 | golden を書き出す仕組み（`name_key`・連番・`judge`・パスとルートの対応） | worker/ tests/golden/ | – |
| 1.6 | Rust ワークスペースの骨組み、`pmm-core`（設定、ルートとパス、`name_key`、連番） | app/crates/pmm-core | golden と一致 |
| 1.7 | `pmm-db`: 接続、版の確認と上げ方の枠、読み取りの問い合わせ（振り分ける側のファイル、候補、人物、フォルダ）、`data_version` | app/crates/pmm-db | 一時 DB でのテスト |
| 1.8 | `pmm-fs` 移動: `MoveFileExW(flags=0)`（長いパスの `\\?\`）、計画 → 実行 → 記録、`set_place` 相当、起動時の `planned` の後始末、`--dry-moves` | app/crates/pmm-fs | 一時フォルダでのテスト（行き先あり・元なし） |
| 1.9 | `pmm-fs` 片付け: ごみファイルの退避、`RemoveDirectoryW`、記録 | app/crates/pmm-fs | 一時フォルダ（中身が残っていれば消えないこと） |
| 1.10 | `pmm-fs` 取り消し（後の操作が触っていなければどれでも戻せる、触っていれば先に戻す操作を示す） | app/crates/pmm-fs | 同上 |
| 1.11 | `pmm-worker-client`（最小限: 起動・JSON Lines・取り消し・Job Object・ファイル枠の順番待ち。scan と migrate を流せる） | app/crates/pmm-worker-client | 作り物のワーカー（決まった行を出すスクリプト）でのテスト |
| 1.12 | `pmm-shell`: 前面エクスプローラーのフォルダと選択、指定のフォルダへ移す、ドライブ文字 → UNC | app/crates/pmm-shell | 手で確かめる手順を docs に |
| 1.13 | `pmm-domain`: 振り分けの判定（`judge`）、次の候補フォルダ | app/crates/pmm-domain | golden と一致 |
| 1.14 | `pmm-media`: サムネの読み込み・LRU、サムネからの顔の即席切り抜き | app/crates/pmm-media | 作り物の JPEG |
| 1.15 | `pmm-ui`: watch 小窓 | app/crates/pmm-ui | デモ DB で手で確かめる |
| 1.16 | `pmm-ui`: メイン窓の枠、「記録」画面、「処理」画面（走査・移行のリハーサル） | app/crates/pmm-ui | 同上 |
| 1.17 | 作り物のデモ DB と、NAS 代わりのデモフォルダ（分類フォルダが 2 段以上ある形）を作るスクリプト | worker/ か scripts/ | – |
| 1.18 | `scripts/check.ps1` を新しい形に（ruff・pytest・`cargo fmt --check`・`cargo clippy -D warnings`・`cargo test`）、pre-push フック | scripts/ .githooks/ | 通る |
| 1.19 | 手順書: 移行のリハーサル（読むだけで試す）の手順 | docs/ | 持ち主が読んで実行できる |

### M2 解析・役割・候補 ＋ 振り分け画面 → **本番の切り替え**

順番と確かめ方は [rewrite-m2-plan.md](rewrite-m2-plan.md)。

- `pmm-worker` に `analyze`・`folder-stats`・`match-people`（pre）・`thumbs`・`crops`・`probe` を切り出す
- 人物の行の同期（`folder-stats` の後）と「フォルダの役割」画面
- 振り分け画面（Pre と振り分けフォルダ、「残り」、顔なしファイルのフォルダ単位の扱い）
- 「全部まとめて」の流れと GPU 枠の順番待ち
- **切り替えの手順書と実施**: 旧 pmm を止める → 旧 data_dir に `FROZEN.txt` を置く → 最後の移行 → 新しいアプリで走査・推定 → 役割を確かめる → 候補作り

### M3 人物の品質

順番と確かめ方は [rewrite-m3-plan.md](rewrite-m3-plan.md)。

- 人物画面（名前を変える、分類を変える、統合、外へ出す）
- 統合候補・混入候補の画面と `verdicts`
- `match-people` の `pairs`・`outliers`
- モデルの切り替え（顔は AdaFace ViT-B KPRPE、場面の候補は SigLIP2-base、M4 の切り抜き探しは DINOv3-base）。場面の候補は `match-people` の `pre` に入れる。順番と確かめ方は [rewrite-models-plan.md](rewrite-models-plan.md)（2026-12-20 に決めた）

### M4 切り抜きと検索

順番と確かめ方は [rewrite-m4-plan.md](rewrite-m4-plan.md)。

- `pmm-worker framegrab`、切り抜き画面と退避
- `pmm-worker serve`、検索画面

### M5 片付け

順番と確かめ方は [rewrite-m5-plan.md](rewrite-m5-plan.md)。

- 旧 `src/pmm/`・旧テスト・旧 `DESIGN.md`・旧 docs を取り除く（消す前にタグ `v25-final`）
- `README.md`・`PRODUCT.md`・`CLAUDE.md` を書き直す
- 移行スクリプトを取り除く
- 使わなくなったモデルと特徴（buffalo_l の `w600k_r50`、DINOv2）と、設定の `use_fp16` を取り除く（[rewrite-models-plan.md](rewrite-models-plan.md) の 2 章）

---

## 8. テストと確かめ方の決まり

- 本物の写真・動画・設定・DB に触るテストやデモは書かない。作り物の DB・フォルダ木・動画（`%TEMP%\pmm-test-clips` の考えを引き継ぐ）だけを使う
- GPU が要るテストは Python は `@pytest.mark.gpu`、Rust は `#[ignore]` ＋ `cargo test -- --ignored` で分ける
- Rust と Python で答えが同じであるべきものは `tests/golden/` で突き合わせる（6.2 節）
- 画面の確かめは作り物のデモ DB で行う。M0 の T9 の結果（[rewrite-m0-result.md](rewrite-m0-result.md) 13 章）から、3 つの段で確かめる:
  - 窓を出さないテスト（GPUI の `TestApp`）で、キー操作のあとの状態と描いた結果を確かめる。`cargo test` に入れ、`check.ps1` で回す
  - 本物の描画の絵（`render_to_image`）は `#[ignore]` にして、画面を大きく変えたときに持ち主の機械で撮って見比べる
  - IME・ドロップ・エクスプローラー・常に手前は、本物のキーとマウスを送る道具と手順書で確かめる
- CI は今と同じく持たない。`check.ps1` と pre-push フックで確かめる。作業はブランチを切って 1 タスク 1 PR

---

## 9. 捨てる機能と、その代わり

| 捨てるもの | 代わり |
|---|---|
| 完全一致・類似画像・類似動画・部分一致の重複検出とレビュー | czkawka、Video Duplicate Finder |
| lumps・Pre の 5 画面・P 番号と特徴タグでの命名・新構成への一括移行 | 振り分け画面と watch 小窓だけ |
| TrueNAS のスナップショット確認 | 持ち主が NAS 側で定期スナップショットを取る |
| 移動ごとの DB の丸ごとバックアップ | 1 日 1 回の `VACUUM INTO` |
| バッチの中断再開・曖昧さ解決の画面 | 起動時の `planned` の後始末（直せないものは知らせるだけ） |
| これまでの判断 | 引き継がない。人物は推定し直して持ち主が確かめる（2.6 節） |
| 場面で顔なしファイルを結ぶ（scene_pairs） | M2 はフォルダ単位・同じ中身・「残り」一覧。必要なら M3 で足す |
| 精度の計測（lookup_accuracy） | 必要になったら `match-people --what accuracy` として足す |
| SigLIP の特徴量 | 持ってこない（シャードもコピーしない） |

---

## 10. 危ないところ

| 危ないところ | 影響 | 手当て |
|---|---|---|
| GPUI が単体アプリ向けに安定していない | M1 以降が止まる | M0 で確かめた（8 項目すべて合格）。crates.io 版を `Cargo.lock` で固定し、上げるときはまとめて直す。`pmm-domain` 以下を UI から切り離しておく。M0 で要った回り道（IME の候補の窓の位置・小窓の HWND・画像を手放す数）は M1 の最初に共通の部品にする |
| 役割の推定が持ち主の思う形と違う（分類と人物の取り違え） | 人物がずれ、候補がずれる | 持ち主が決めた役割は推定で変えない。「確かめる」の切り替えで自信のないものだけを見せる。リハーサルで何度でもやり直せる |
| シャードのコピーに時間と容量がかかる | 移行に時間がかかる | 顔 1 つ 1KB・フレーム 1 枚 768 バイトなので数 GB 程度の見込み。手順 1 で容量を確かめる。`--dry-run` で先に件数を見る |
| 2 プロセスの同時書き込み | ロック待ち・取りこぼし | 列の持ち分（5.2 節）、走査と移動を同時に走らせない、解析の書き込み前の size/mtime の確認 |
| 統合がデータセットをまたいで移せない | 1 人 1 フォルダにならない | 副フォルダとして紐付けたまま残し、画面で知らせる |

---

## 11. 現行コードとのずれ（設計で決めたこと）

1. 人物を表にした。統合・分離・名前の変更・分類の変更を直接扱うため
2. 人物フォルダを階層の位置ではなく役割で決める。分類フォルダの段の数が決まっていないため
3. 候補の単位を「フォルダ」から「人物」に変えた
4. `retreated_ids` をやめた。退避したファイルは走査で場所が変わるので、`present` と場所だけで足りる
5. 解析の書き込み前に size/mtime を確かめる。現行は解析と走査が同じプロセスの順番なので要らなかった
6. 人物の名前を変える = 主フォルダの名前を変える
7. 取り消しは、後の操作が触っていなければどれでも戻せる（現行の `undo_blockers` と同じ考えを move_log で行う）
8. 空のフォルダの片付けで、ごみファイルを消さずに退避する（現行は消していた）

---

## 12. 決まったこと

| # | 論点 | 決定 |
|---|---|---|
| Q1 | 人物の統合 | ファイルを実際に移す。判断の記録と移動を別の操作にし、移せないとき（データセットをまたぐ）は副フォルダとして紐付けて残す。中身は階層を保って移す |
| Q2 | 複数人・寄せ集め | 人物にしない。寄せ集めは振り分けて空にする。複数人は持ち主が「グループとして残す」か「振り分ける」かを選ぶ |
| Q3 | 空になったフォルダ | アプリ自身の移動で空になったものだけを片付ける。ごみファイルは退避し、`RemoveDirectoryW` で消して記録する |
| Q4 | data_dir と旧 pmm | 新しい data_dir を旧と同じドライブに別に作る。シャードはコピー、サムネはハードリンク。本番の切り替えは M2 の後。切り替え後は旧 pmm を凍結する |
| Q5 | 走査 | Python のワーカーに置く |
| Q6 | GPUI の代わり | 考えてよい。M0 で egui と比べ、合わなければ代わりを提案する |
| Q7 | 取り消し | 後の操作が触っていなければ、どの操作でも戻せる |
| Q8 | 顔のないファイル | フォルダ単位で一緒に移す、同じ中身、「残り」一覧。場面の候補も足す（SigLIP2-base。2026-12-20 に決めた） |
| Q9 | リポジトリ | 同じリポジトリの `app/` と `worker/`。名前は `pmm` のまま |
| Q10 | 人物フォルダの階層 | 分類フォルダが 2 段以上ある。役割（分類・人物・中身・グループ・振り分け）を顔から推定し、持ち主が一度確かめる |
| Q11 | 画面の基盤 | **GPUI**（2026-12-15、M0 の結果を見て持ち主が決めた）。crates.io の `gpui`・`gpui_platform` 0.3.0 を `Cargo.lock` で固定し、上げるときはまとめて直す。決め手は日本語の名前の入力（見た目の 1 文字ごとの移動と削除・変換中の下線）で、egui は劣った（[rewrite-m0-result.md](rewrite-m0-result.md) 12・14 章） |
| Q12 | モデルファイルの置き場所 | 新しい設定の `[analysis] models_dir`（空なら `data_dir/models`）。`migrate` が旧 data_dir の `models/` をハードリンクする（別のドライブならコピー）（2026-12-16） |
| – | これまでの判断 | 例外なく引き継がない（切り抜きの「違う」も `open` に戻す） |

## 13. まだ決まっていないこと

| # | 内容 | いつまでに |
|---|---|---|
| 1 | 旧 data_dir のドライブと空き容量（`features` フォルダのサイズ） | M1 の移行のリハーサルまで |

（GPUI を使うかは決まった。12 章の Q11）

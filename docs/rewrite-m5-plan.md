# M5 計画：片付け

- 日付: 2026-12-22
- 元の設計書: [rewrite-design.md](rewrite-design.md)（7 章 M5）
- M4 の計画: [rewrite-m4-plan.md](rewrite-m4-plan.md)（作る作業は済み。4.13〜4.15 の持ち主の確かめが残る。M3 の 3.13 も同じ。M5 と並べて進めてよい）
- 状態: 3 章の ★ は 2026-12-22 に持ち主が決めた。5.0 は済み。次は 5.1

## 1. 何をするか

到達点: **リポジトリに新しいアプリ（`app/`）とワーカー（`worker/`）だけが残り、文書がそれに合い、使わない古いモデルと特徴が DB・data_dir・コードからなくなる。**

M5 で作らないもの: 新しい機能。画面は、使わなくなった部分（移行・新旧の比較・切り替え）がなくなるだけ。

## 2. 守ること

M1〜M4 の 2 章をそのまま守る。M5 で足すこと:

- **消してよいのは、道具が作ったものだけ。** 古い特徴のファイルと、古いモデルのファイル。写真・動画・`move_log`・`verdicts` は消さない
- 取り除く前のものは、タグ `v25-final`（`66f7c89`）にすべて入っている
- 取り除く PR と、動きを変える PR を混ぜない
- 本物の DB の版が上がるのは、持ち主が新しい `pmm.exe` を開いたとき。上げる前のバックアップ（`pmm-v4-<日時>.sqlite`）は自動で残る

## 3. 決めたこと

★ は持ち主が決めたもの（2026-12-22）。

| 何を | どうする | 理由 |
|---|---|---|
| ★ 旧 pmm のコード | 持ち主の確かめ（3.13・4.13〜4.15）を待たずに取り除く | 新しいアプリで足りている。「旧 pmm へ戻る道」はなくなる |
| ★ 使わない特徴（新しい data_dir の `dino`・`face`） | アプリ（ワーカー）が消す | 切り替えのあと読むところがない。戻せない |
| ★ 旧 data_dir と `config.toml.frozen` | 消す | 新しい data_dir は独立している（5.0） |
| `tests/golden` の旧 pmm の答え | 今の答えのまま固定する。書き出すスクリプトは旧コードと一緒に取り除く | Rust と Python の答えが同じことは、これからも確かめたい。旧 pmm はもう変わらない |
| 作り直しの計画と結果（`docs/rewrite-m0`〜`m4` など） | 残す | 決めた理由の記録。コードのコメントが指している |
| 人が書いた `pmm.toml` に残る `use_fp16` | 読み飛ばす（知らないキーのエラーにしない） | 本番の `pmm.toml` に書いてあると、アプリが開かなくなる |
| buffalo_l のうち残すもの | `det_10g`（顔を見つける）と `1k3d68`（顔の向き）は使い続ける。外すのは `w600k_r50` だけ | 今の解析が使っている |

## 4. 作業（順番どおり）

| # | 何を | 確かめ方 |
|---|---|---|
| 5.0 | タグ `v25-final` を付け、旧 data_dir と `config.toml.frozen` を消す | 済み（2026-12-22）。消す前に、新しい data_dir から旧側を指すリンクも設定もないこと、毎晩の取り込みが新しいアプリのものだけであることを確かめた。モデルとサムネはハードリンクなので、新しい側に残っている（数と大きさが前と同じ）。`reports`・`journal`（旧 pmm の移動の記録）・`truenas.key` は残し、持ち主が決める（7 章） |
| 5.1 | 旧 pmm を取り除く: `src/pmm`・`tests/`（`golden/` を除く）・`tools/ui`・旧スクリプト・`menu.cmd`・`config.example.toml`・旧 `DESIGN.md`・ルートの `pyproject.toml` と `uv.lock`・`app/tools/t6_compare.py`。`check.ps1` と `setup_env.ps1` を `app/` と `worker/` だけにする。残すスクリプト（`copy_models.py` など）の lint は `worker/` の ruff で見る | `check.ps1` が通る。残ったファイルに、取り除いたものへの参照がない。作り直した環境（`setup_env.ps1`）で通る |
| 5.2 | 文書を書き直す: `README.md`・`PRODUCT.md`・`CLAUDE.md`・`docs/README.md`・設計書の状態。`docs/runbook-lumps.md`・`docs/rewrite-cutover.md`・`docs/rewrite-migration-rehearsal.md` を取り除く。画面の見た目の決まりは設計書 6.3 節を指す | リンク切れがない。README の手順のコマンドが実際にある |
| 5.3 | 移行を取り除く: ワーカーの `migrate`、`draft_from_old`、「処理」画面の移行の欄、走査しない移行の作業の種類。**「実際に動かす」の帯と `meta` の印（`migrated_from_v25`・`real_moves_confirmed`）の読み取りも外す** | 移行で作った DB（印の付いたもの）が、そのまま開いて動かせる。`--dry-moves` は変わらない |
| 5.4 | 古い顔のモデルを使うコードを取り除く: `compare-models`・`reembed`・切り替えの画面・`w600k_r50` の読み込み・`use_fp16`。先にデモと作り物のテストの特徴を `face_kprpe` に移す（今は `faces.emb_*` を使っている） | `det_10g`・`1k3d68` だけで解析できる（`gpu` のテスト）。`use_fp16` の書いてある `pmm.toml` が読める。デモの通しの確かめが前と同じ |
| 5.5 | schema の版を 5 に上げる: `faces.emb_shard`・`emb_row`、`frames.dino_shard`・`dino_row` と、`feature_shards` の `dino`・`face` の行をなくし、CHECK からも外す。`framegrab_checked.kind` の `dino`（旧 pmm で調べた記録）は残す | 作り物の版 4 の DB が上がり、ほかの行の数と中身が変わらない。`meta.face_model` が `buffalo_l` の DB は上げずに、理由を出して止まる |
| 5.6 | 古い特徴とモデルのファイルを消す: `features\dino`・`features\face`、`models\dinov2-small`・`models\siglip2`（旧 pmm の検索用）・`w600k_r50.onnx`・`buffalo_l.zip` など。`pmm-worker prune`（`--dry-run` で一覧と大きさだけ）と「処理」のボタン | 作り物の data_dir で、消えるのは決めた名前だけ。DB が版 5 で、`feature_shards` が指していないものだけを消す。リンクの先はたどらない。2 回目は何もしない |
| 5.7 | 持ち主が新しい `pmm.exe` で開き（版が 5 に上がる）、`--dry-run` の一覧を見てから消す。振り分け・検索・切り抜きがいつもどおり動くことを見る | 持ち主の目 |

## 5. 確かめ方

- 各 PR: `check.ps1`
- 5.4 は `gpu` のテストも手元で流す（ほかの GPU の作業が動いていないとき）

## 6. PR の分け方

1 タスク 1 PR。5.5（schema の版を上げる PR）はほかと混ぜない。5.4 は、デモの特徴を移す PR と、取り除く PR に分ける。

## 7. 持ち主に頼むこと

- 旧 data_dir に残した `reports`・`journal`・`truenas.key` をどうするか。`truenas.key` は旧 pmm が TrueNAS のスナップショットを確かめるための API キーで、新しいアプリは使わない。消すなら、TrueNAS の側でもキーを無効にする
- `D:\Tools\pmm-rehearsal-1`（移行のリハーサルで作った data_dir）を消してよいか
- 5.7: 本物での確かめ

## 8. 危ないところ

| 危ないところ | 手当て |
|---|---|
| 旧 pmm に戻れない | 持ち主が了承済み。コードはタグにあるが、旧 DB はもうない。新しい DB は 1 日 1 回のバックアップがある |
| 取り除きすぎて、使っているものが壊れる | 1 つずつ PR を分け、毎回 `check.ps1` を通す。モデルは `gpu` のテストで見る |
| 版 5 に上げたあとで不具合が見つかる | 上げる前のバックアップと、版 4 で動くコード（git）で戻せる。特徴のファイルを消す 5.6 は、版を上げる 5.5 と分ける |
| 本番の `pmm.toml` が読めなくなる | `use_fp16` は読み飛ばし、テストで確かめる |

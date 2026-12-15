# spikes — 作り直しの M0 の試作

GPUI が使えるかを確かめるための、使い捨ての試作です。計画は [docs/rewrite-m0-plan.md](../docs/rewrite-m0-plan.md)、結果は [docs/rewrite-m0-result.md](../docs/rewrite-m0-result.md) にあります。

- `check.ps1` では確かめません。M1 の終わりに取り除きます。
- 使うのは、試作が `%TEMP%\pmm-m0\` に作る作り物のデータだけです。NAS・本物の DB・`config.toml`・写真・動画は読みません。
- `%TEMP%\pmm-m0\` は消してもかまいません。次に動かしたときに作り直します。

## m0-gpui（T0〜T7・T9）

単独の cargo のプロジェクトです。GPUI は crates.io の 0.3.0 を使います。

```
cd spikes\m0-gpui
cargo build --release
target\release\m0-gpui.exe                 # メイン窓（格子と木）と、常に手前の小窓
target\release\m0-gpui.exe --bench grid    # T2 の計測。結果は %TEMP%\pmm-m0\results\grid.jsonl
target\release\m0-gpui.exe --bench tree    # T3 の計測。結果は %TEMP%\pmm-m0\results\tree.jsonl
target\release\m0-gpui.exe --explorer      # T6: 前面のエクスプローラーを 0.5 秒ごとに読んで上の行に出す
target\release\m0-gpui.exe --worker slow   # T7: 作り物のワーカーを子プロセスで動かす（slow・flood・crash）
target\release\m0-gpui.exe --bench grid --worker flood   # T7: 毎秒 1,000 行を読みながら T2 の計測
```

初めて動かすときは、作り物のサムネを 10 万枚作ります。およそ 1 分かかり、大きさは 522MB です（`--gen-only` を付けると作るだけで終わります）。あわせて、エクスプローラーで試すための作り物のフォルダ `%TEMP%\pmm-m0\explorer\`（日本語・空白・絵文字・濁点・サロゲートペア・260 文字を超えるパス・1,000 件のフォルダ）を作ります。中にある `manifest.txt` が、作ったパスの一覧です。

### 確かめる道具（scripts）

どれも試作と作り物のフォルダだけを使います。T4〜T6 は本物のキーやマウスを動かすので、動いている間（1 分ほど）はパソコンに触らないでください。

| 道具 | 確かめること |
|---|---|
| `pwsh -File scripts\t1-check.ps1 target\release\m0-gpui.exe` | T1: 小窓が常に手前か、位置と大きさが戻るか、画面の外の位置が見える所へ戻るか。`%TEMP%\pmm-m0\window.json` だけを書き換える。egui の試作は `..\m0-egui\target\release\m0-egui.exe window-egui.json` |
| `pwsh -File scripts\t4-ime.ps1 target\release\m0-gpui.exe [撮る先]` | T4: Microsoft IME で木の行の名前を変える（変換中の Enter と Esc、絵文字・濁点・サロゲートペアを打つ・貼り付ける）。入力欄の変化は `results\ime.jsonl`。撮る先を付けると、変換中の画面と候補の窓を撮り、窓の位置を出す。貼り付けの間だけクリップボードを使い、終わったら元の文字に戻す。egui の試作の exe も渡せる |
| `pwsh -File scripts\t5-drop.ps1 target\release\m0-gpui.exe` | T5: エクスプローラーから格子へ 7 通りのドロップをする。受け取ったものは `results\drop.jsonl` |
| `..\..\.venv\Scripts\python scripts\t6_compare.py target\release\m0-gpui.exe --auto` | T6: Rust 版と今の Python 版（`ShellExplorer`）の答えを 22 の場面で突き合わせる。`--auto` を外すと、60 秒の間、手で開いたエクスプローラーを読んで突き合わせる |
| `pwsh -File scripts\t7-check.ps1 target\release\m0-gpui.exe` | T7: 窓を閉じたとき・強制終了したときに子プロセスも止まるか、子が落ちたら記録されるか |
| `pwsh -File scripts\capture-window.ps1 m0-gpui <保存先>` | 試作の窓だけを撮る（ほかの窓に隠れていても撮れる。デスクトップ全体は撮らない） |

### メイン窓のキー

| キー | 動き |
|---|---|
| `G` / `T` | 格子と木を切り替える |
| 格子で `1`〜`5`、`Ctrl`+ホイール、`Ctrl`+`=`/`-` | サムネの大きさ（64・96・128・192・256px） |
| 格子で `A` | 自動スクロールを 10 秒行い、フレームの時間を上の行に出す |
| 格子で `End` / `Home` | 一番下・一番上へ飛ぶ |
| 木で `↑` `↓` `←` `→` | 移動・閉じる・開く |
| 木で `*` / `-` | 全部開く・全部閉じる |
| 木で `F2` | 選んだ行の名前を変える（`Enter` で決める、`Esc` で取り消す。変わるのは作り物の木の中だけ） |
| 格子へエクスプローラーからドロップ | 受け取ったパスを調べて、上の行に件数を出す |

### 計測のつまみ（環境変数）

- `M0_AUTO_SECS`: 自動スクロールの秒数（既定は 10）
- `M0_FIRST_LEVEL`: `--bench grid` を何段階目から始めるか（0〜4）
- `M0_DROP_LIMIT`: キャッシュから外した画像を、1 フレームに何枚まで手放すか（既定は 64。0 で無制限＝前の動き）
- `M0_PYTHON`: 作り物のワーカーを動かす python（既定は PATH の `python`）
- `--print-mem`: 作業セットと確保したメモリの量を 1 秒ごとに出す

### 自動のテスト（T9）

```
cargo test                                   # 窓を出さないテスト（GPUI の TestApp）。木のキー操作・F2 の名前の変更・変換中の下線
cargo test snapshot -- --ignored --nocapture # 本物の描画（Direct3D）で木の絵を撮る。%TEMP%\pmm-m0\results\snapshot-tree.png
```

2 つめは、窓を作った直後に画面のずっと外へ動かしてから描くので、画面には出ません。

## m0-egui（T8）

egui（eframe 0.38）で、T1 の常に手前の小窓と T4 の名前の変更だけを作った比べ用の試作です。

```
cd spikes\m0-egui
cargo build --release
target\release\m0-egui.exe              # メイン窓（作り物の名前が 5 行）と、常に手前の小窓
target\release\m0-egui.exe --mini none  # 小窓なし
```

`↑` `↓` で行を選び、`F2` で名前を変えます（`Enter` で決める、`Esc` で取り消す）。小窓の位置は `%TEMP%\pmm-m0\window-egui.json` に書きます。確かめる道具は m0-gpui の `t1-check.ps1`・`t4-ime.ps1` をそのまま使います。

## fake-worker（T7）

`fake-worker\fake_worker.py` は、進捗を JSON Lines で出すだけの作り物のワーカーです。部品は使わず、ファイルにも触りません。`--rate`（毎秒の行数）・`--seconds`・`--crash-at`（その行数で終了コード 3 で終わる）を指定できます。

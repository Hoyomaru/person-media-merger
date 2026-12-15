# spikes — 作り直しの M0 の試作

GPUI が使えるかを確かめるための、使い捨ての試作です。計画は [docs/rewrite-m0-plan.md](../docs/rewrite-m0-plan.md)、結果は [docs/rewrite-m0-result.md](../docs/rewrite-m0-result.md) にあります。

- `check.ps1` では確かめません。M1 の終わりに取り除きます。
- 使うのは、試作が `%TEMP%\pmm-m0\` に作る作り物のデータだけです。NAS・本物の DB・`config.toml`・写真・動画は読みません。
- `%TEMP%\pmm-m0\` は消してもかまいません。次に動かしたときに作り直します。

## m0-gpui（T0〜T3）

単独の cargo のプロジェクトです。GPUI は crates.io の 0.3.0 を使います。

```
cd spikes\m0-gpui
cargo build --release
target\release\m0-gpui.exe                 # メイン窓（格子と木）と、常に手前の小窓
target\release\m0-gpui.exe --bench grid    # T2 の計測。結果は %TEMP%\pmm-m0\results\grid.jsonl
target\release\m0-gpui.exe --bench tree    # T3 の計測。結果は %TEMP%\pmm-m0\results\tree.jsonl
powershell -NoProfile -File scripts\t1-check.ps1 target\release\m0-gpui.exe   # T1 の確かめ
```

初めて動かすときは、作り物のサムネを 10 万枚作ります。およそ 1 分かかり、大きさは 522MB です（`--gen-only` を付けると作るだけで終わります）。

### メイン窓のキー

| キー | 動き |
|---|---|
| `G` / `T` | 格子と木を切り替える |
| 格子で `1`〜`5`、`Ctrl`+ホイール、`Ctrl`+`=`/`-` | サムネの大きさ（64・96・128・192・256px） |
| 格子で `A` | 自動スクロールを 10 秒行い、フレームの時間を上の行に出す |
| 格子で `End` / `Home` | 一番下・一番上へ飛ぶ |
| 木で `↑` `↓` `←` `→` | 移動・閉じる・開く |
| 木で `*` / `-` | 全部開く・全部閉じる |

### 計測のつまみ（環境変数）

- `M0_AUTO_SECS`: 自動スクロールの秒数（既定は 10）
- `M0_FIRST_LEVEL`: `--bench grid` を何段階目から始めるか（0〜4）
- `--print-mem`: 作業セットと確保したメモリの量を 1 秒ごとに出す

### scripts

- `t1-check.ps1`: 小窓が常に手前にあるか、位置と大きさが戻るか、画面の外の位置が見える所へ戻るかを確かめる。`%TEMP%\pmm-m0\window.json` だけを書き換える
- `capture-window.ps1`: 試作の窓だけを撮る（ほかの窓に隠れていても撮れる。デスクトップ全体は撮らない）

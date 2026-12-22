# docs の案内

| 文書 | 内容 |
|---|---|
| [../README.md](../README.md) | インストールとふだんの使い方 |
| [../PRODUCT.md](../PRODUCT.md) | このツールが何のためのものか |
| [design.md](design.md) | 設計書（今の作り）。DB の形、アプリとワーカーのやりとり、画面とキー、移動と取り消しの決まり |
| [models.md](models.md) | 顔と場面のモデル（役割・置き場所・配布元と SHA-256） |

## 記録（history/）

作り直し（2026-12-15〜22）の計画と結果です。決めた理由の記録で、今の作りに合わせた直しはしません。

| 文書 | コメントでの呼び方 | 内容 |
|---|---|---|
| [rewrite-design.md](history/rewrite-design.md) | – | 作り直しの設計書。旧 pmm との比べ・移行・決めた経緯・段階の計画 |
| [rewrite-m0-plan.md](history/rewrite-m0-plan.md) | M0 plan | GPUI が使えるかを試作で確かめる計画 |
| [rewrite-m0-result.md](history/rewrite-m0-result.md) | M0 results | その結果（GPUI に決めた） |
| [rewrite-m1-plan.md](history/rewrite-m1-plan.md) | M1 plan | 走査・小窓・基本の移動・記録 |
| [rewrite-m2-plan.md](history/rewrite-m2-plan.md) | M2 plan | 解析・役割・候補・振り分け画面と、本番の切り替え |
| [rewrite-m3-plan.md](history/rewrite-m3-plan.md) | M3 plan | 人物・統合候補・混入候補 |
| [rewrite-models-plan.md](history/rewrite-models-plan.md) | models plan | 顔と場面のモデルを選んだ根拠と切り替え |
| [rewrite-m4-plan.md](history/rewrite-m4-plan.md) | M4 plan | 切り抜きと検索 |
| [rewrite-m5-plan.md](history/rewrite-m5-plan.md) | M5 plan | 旧 pmm・移行・古いモデルと特徴の片付け |

コードのコメントの「M4 plan 4.2」は、M4 の計画の作業の番号 4.2 を指します。M1 の番号（1.1〜1.19）の表だけは、作り直しの設計書の 7 章にあります。「design doc 6.3」は、今の設計書（[design.md](design.md)）の節です。

作り直す前の pmm の文書とコードは、タグ `v25-final` にあります。

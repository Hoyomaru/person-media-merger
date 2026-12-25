# 顔と場面のモデル

解析と検索が使うモデルの、役割・置き場所・配布元です。選んだ根拠（比べた数字）と切り替えの経緯は [history/rewrite-models-plan.md](history/rewrite-models-plan.md) にあります。

## 役割

| 役割 | モデル | 特徴の種類（`kind`） | 次元 |
|---|---|---|---|
| 顔を見つける・顔の向き | InsightFace buffalo_l の `det_10g`・`1k3d68` | – | – |
| 顔を見分ける | AdaFace ViT-B KPRPE（WebFace12M） | `face_kprpe` | 512 |
| 顔のないファイルの候補（場面） | SigLIP2-base（224px、画像側だけ） | `siglip2` | 768 |
| 切り抜き探し | DINOv3-base（ViT-B/16） | `dinov3` | 768 |

- 解析には 4 つとも要ります。足りないと `probe` が止まり、足りないファイルを知らせます
- 違うモデルの特徴どうしは、次元が同じでも比べられません。どのモデルの特徴かは、DB の `kind` と `meta.face_model` に残ります
- 場面の 2 つには、縦横比を保たず、全体を 224px の正方形に縮めて渡します

## ファイルと配布元

置き場所は data_dir の `models`（`pmm.toml` の `[analysis] models_dir` で変えられます）です。下のフォルダは、そこからの場所です。

| ファイル | 大きさ | 配布元（Hugging Face） | SHA-256 |
|---|---|---|---|
| `insightface\models\buffalo_l\det_10g.onnx` | 17 MB | InsightFace の `buffalo_l`（GitHub の `deepinsight/insightface`） | `5838f7fe053675b1c7a08b633df49e7af5495cee0493c7dcf6697200b85b5b91` |
| `insightface\models\buffalo_l\1k3d68.onnx` | 144 MB | 同じ | `df5c06b8a0c12e422b2ed8947b8869faa4105387f199c477af038aa01f9a45cc` |
| `adaface-vitb-kprpe-wf12m\model.onnx` | 462 MB | `minchul/cvlface_adaface_vit_base_kprpe_webface12m` を手元で ONNX に変換 | `1b697f85195deced9ea08e9f6e71d171aaf37527aee739b2ea70f8f0cf9254d7` |
| `siglip2-base\model.onnx` | 372 MB | `onnx-community/siglip2-base-patch16-224-ONNX` の `onnx/vision_model.onnx` | `c0573e3f4140c3a7c4e9cc5912bd6b26a033b46a6a8e8af26cbea262b163bcad` |
| `dinov3-base\model.onnx` | 0.1 MB | `onnx-community/dinov3-vitb16-pretrain-lvd1689m-ONNX` の `onnx/model.onnx` | `0d68aa8f33d21a5616a468239dbe80608abe53619a2663f05e269785eaceb746` |
| `dinov3-base\model.onnx_data` | 343 MB | 同じ（上のファイルと同じフォルダに要る） | `6f292af27497d258257d256bf5eee4151edb67d92f586196beaa182767060353` |

この 6 つの SHA-256 は `scripts/copy_models.py` にも書いてあります。モデルを替えるときは両方を直します。

ファイルが足りないとき、ワーカーは止まって知らせます。自動でダウンロードすることはありません。

モデルのファイルはリポジトリに入れません。それぞれの配布元の条件に従ってください（buffalo_l は非商用の研究目的に限られます）。

"""Feature sizes, in one place (no imports: the review app and the menu read them without loading models)."""

FACE_DIM = 512  # ArcFace (buffalo_l) face embedding
KPRPE_DIM = 512  # AdaFace ViT-B KPRPE face embedding (the same size, but never comparable with buffalo_l's)
SIGLIP2_DIM = 768  # SigLIP2-base, per image or frame
DINOV3_DIM = 768  # DINOv3-base, per image or frame

# feature_shards.kind of the vectors analysis makes, and their size. 'face' (buffalo_l) has its place in
# faces.emb_*, the others in face_vecs and frame_vecs. The kind 'dino' (DINOv2) is only left from before.
FACE_VEC_DIMS = {"face_kprpe": KPRPE_DIM}
FRAME_VEC_DIMS = {"siglip2": SIGLIP2_DIM, "dinov3": DINOV3_DIM}
KIND_DIMS = {"face": FACE_DIM, **FACE_VEC_DIMS, **FRAME_VEC_DIMS}

"""Feature sizes, in one place (no imports: read without loading models)."""

FACE_DIM = 512  # AdaFace ViT-B KPRPE face embedding
SIGLIP2_DIM = 768  # SigLIP2-base, per image or frame
DINOV3_DIM = 768  # DINOv3-base, per image or frame

# feature_shards.kind of the vectors analysis makes, and their size: per face in face_vecs, per picture or frame in
# frame_vecs. The kinds 'face' (buffalo_l) and 'dino' (DINOv2) are only left from before; nothing reads them.
FACE_VEC_DIMS = {"face_kprpe": FACE_DIM}
FRAME_VEC_DIMS = {"siglip2": SIGLIP2_DIM, "dinov3": DINOV3_DIM}
KIND_DIMS = {**FACE_VEC_DIMS, **FRAME_VEC_DIMS}

"""Feature sizes, in one place (no imports: the review app and the menu read them without loading models)."""

DINO_DIM = 384  # DINOv2-small, per image or frame
FACE_DIM = 512  # ArcFace (buffalo_l) face embedding
KPRPE_DIM = 512  # AdaFace ViT-B KPRPE face embedding (the same size, but never comparable with buffalo_l's)
SIGLIP2_DIM = 768  # SigLIP2-base, per image or frame
DINOV3_DIM = 768  # DINOv3-base, per image or frame

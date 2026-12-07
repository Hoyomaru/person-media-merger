from __future__ import annotations

import av
from PIL import Image

from tests.fixtures.make_media import make_image, make_video


def test_make_video_has_duration(media_dir):
    path = make_video(media_dir / "a.mp4", seconds=10)
    with av.open(str(path)) as c:
        duration = c.duration / av.time_base
    assert 9.9 <= duration <= 10.1


def test_make_image_size_and_determinism(media_dir):
    a = make_image(media_dir / "a.jpg", size=(320, 240), seed=1)
    b = make_image(media_dir / "b.jpg", size=(320, 240), seed=1)
    c = make_image(media_dir / "c.jpg", size=(320, 240), seed=2)
    assert Image.open(a).size == (320, 240)
    assert a.read_bytes() == b.read_bytes()
    assert a.read_bytes() != c.read_bytes()

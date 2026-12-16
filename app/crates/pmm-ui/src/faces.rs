//! Faces as the screens show them: cut from the file's thumbnail at once (design doc 6.4), a grey square while
//! there is none.

use std::path::Path;
use std::sync::{Arc, Mutex};

use gpui::{Div, ImageSource, ObjectFit, RenderImage, StyledImage, div, img, prelude::*, px, rgb};
use rusqlite::Connection;

use pmm_media::face::{FACE_PX, Face, Source, face_from_thumb, thumb_path};

/// Reads the faces `ids` from their thumbnails (`None`: not there). Slow: call it on the background executor.
pub fn load(
    ro: &Mutex<Connection>,
    data_dir: &Path,
    ids: Vec<i64>,
) -> Vec<(i64, Option<Arc<RenderImage>>)> {
    ids.into_iter()
        .map(|id| {
            let spot = pmm_db::sorting::face_spot(&ro.lock().unwrap(), id)
                .ok()
                .flatten();
            let image = spot.and_then(|f| {
                let face = Face {
                    source: if f.kind == "video" {
                        Source::Video {
                            idx: f.frame_idx,
                            frames: f.frames,
                        }
                    } else {
                        Source::Image
                    },
                    width: f.width.unwrap_or(0).max(0) as u32,
                    height: f.height.unwrap_or(0).max(0) as u32,
                    bbox: f.bbox,
                };
                let (frame, _) = face_from_thumb(&thumb_path(data_dir, f.file_id), &face, FACE_PX)?;
                Some(Arc::new(RenderImage::new(vec![frame])))
            });
            (id, image)
        })
        .collect()
}

/// A face `size` pixels square, or a grey square without one.
pub fn face_box(image: Option<Arc<RenderImage>>, size: f32) -> Div {
    div()
        .size(px(size))
        .flex_none()
        .bg(rgb(0x3a3a3a))
        .when_some(image, |d, image| {
            d.child(
                img(ImageSource::Render(image))
                    .size_full()
                    .object_fit(ObjectFit::Cover),
            )
        })
}

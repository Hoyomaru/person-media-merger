//! Faces as the screens show them (design doc 6.4): the sharp crop from `crops/` when there is one, else cut from
//! the file's thumbnail at once while `crops` is asked for it in the background; a grey square while there is
//! neither. The whole pictures and video frames of the scene candidates are read here too, from the thumbnails.

use std::collections::{HashMap, HashSet, VecDeque};
use std::path::Path;
use std::sync::{Arc, Mutex};

use gpui::{
    App, Context, Div, Entity, ImageSource, ObjectFit, RenderImage, StyledImage, Subscription,
    Window, div, img, prelude::*, px, rgb,
};
use rusqlite::Connection;

use pmm_domain::lookup::Cand;
use pmm_media::face::{
    CROP_PX, FACE_PX, Face, Source, crop_path, face_from_thumb, frame_from_sheet, thumb_path,
};
use pmm_media::release::RELEASE_PER_FRAME;
use pmm_media::thumb::decode_thumb;

use crate::session::Session;

/// One face as read.
pub struct Loaded {
    pub id: i64,
    pub image: Option<Arc<RenderImage>>,
    /// the face is known but has no crop yet (the image, if any, is cut from the thumbnail)
    pub wants_crop: bool,
}

/// Reads the faces `ids`: their crops, or else cut from their thumbnails. Slow: call it on the background
/// executor.
pub fn load(ro: &Mutex<Connection>, data_dir: &Path, ids: Vec<i64>) -> Vec<Loaded> {
    ids.into_iter()
        .map(|id| {
            let spot = pmm_db::sorting::face_spot(&ro.lock().unwrap(), id)
                .ok()
                .flatten();
            let Some(f) = spot else {
                return Loaded {
                    id,
                    image: None,
                    wants_crop: false,
                };
            };
            if let Some((frame, _)) = decode_thumb(&crop_path(data_dir, id, CROP_PX), CROP_PX) {
                return Loaded {
                    id,
                    image: Some(Arc::new(RenderImage::new(vec![frame]))),
                    wants_crop: false,
                };
            }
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
            let image = face_from_thumb(&thumb_path(data_dir, f.file_id), &face, FACE_PX)
                .map(|(frame, _)| Arc::new(RenderImage::new(vec![frame])));
            Loaded {
                id,
                image,
                wants_crop: true,
            }
        })
        .collect()
}

/// Reads the picture or video frame `id` (`frames.id`) from its file's thumbnail. Slow, like [`load`].
fn load_frame(ro: &Mutex<Connection>, data_dir: &Path, id: i64) -> Option<Arc<RenderImage>> {
    let f = pmm_db::sorting::frame_spot(&ro.lock().unwrap(), id).ok()??;
    let thumb = thumb_path(data_dir, f.file_id);
    let (frame, _) = if f.kind == "video" {
        frame_from_sheet(&thumb, f.idx, f.frames)?
    } else {
        decode_thumb(&thumb, CROP_PX)?
    };
    Some(Arc::new(RenderImage::new(vec![frame])))
}

/// The faces a screen has read. Faces without a crop are asked of `crops` through the session, and read
/// again when such a job ended ([`Session::pictures`]). Screens observe it to draw what came in.
pub struct FaceCache {
    session: Entity<Session>,
    /// `None`: neither a crop nor the thumbnail
    images: HashMap<i64, Option<Arc<RenderImage>>>,
    asked: HashSet<i64>,
    /// the same, in the order asked
    order: VecDeque<i64>,
    /// faces shown without a crop
    cut: HashSet<i64>,
    /// the pictures and frames read (`None`: not yet, or no thumbnail)
    frames: HashMap<i64, Option<Arc<RenderImage>>>,
    /// the same, in the order asked
    frame_order: VecDeque<i64>,
    pictures: u64,
    _sub: Subscription,
}

impl FaceCache {
    pub fn new(session: Entity<Session>, cx: &mut Context<Self>) -> Self {
        let sub = cx.observe(&session, |this: &mut Self, s, cx| {
            let p = s.read(cx).pictures;
            if p != this.pictures {
                this.pictures = p;
                let again: Vec<i64> = this.cut.iter().copied().collect();
                if !again.is_empty() {
                    this.load(again, cx);
                }
            }
        });
        FaceCache {
            pictures: session.read(cx).pictures,
            session,
            images: HashMap::new(),
            asked: HashSet::new(),
            order: VecDeque::new(),
            cut: HashSet::new(),
            frames: HashMap::new(),
            frame_order: VecDeque::new(),
            _sub: sub,
        }
    }

    /// The face `id` as read (`None`: not yet, or nothing to show).
    pub fn get(&self, id: i64) -> Option<Arc<RenderImage>> {
        self.images.get(&id).cloned().flatten()
    }

    /// Whether face `id` is shown cut from its thumbnail, waiting for its crop.
    pub fn is_cut(&self, id: i64) -> bool {
        self.cut.contains(&id)
    }

    /// Reads the faces not read yet.
    pub fn want(&mut self, ids: impl IntoIterator<Item = i64>, cx: &mut Context<Self>) {
        let new: Vec<i64> = ids.into_iter().filter(|i| self.asked.insert(*i)).collect();
        if !new.is_empty() {
            self.order.extend(&new);
            self.load(new, cx);
        }
    }

    /// Reads what the candidates `cands` show: their faces, or the pictures they were found by.
    pub fn want_of(&mut self, cands: &[Cand<i64>], cx: &mut Context<Self>) {
        let faces = cands.iter().flat_map(|c| [c.pre_face, c.ref_face]);
        self.want(faces.flatten(), cx);
        for id in cands
            .iter()
            .filter_map(|c| c.frames)
            .flat_map(|(a, b)| [a, b])
        {
            if self.frames.contains_key(&id) {
                continue;
            }
            self.frames.insert(id, None);
            self.frame_order.push_back(id);
            let s = self.session.read(cx);
            let (ro, data_dir) = (s.ro(), s.data_dir.clone());
            let work = cx
                .background_executor()
                .spawn(async move { load_frame(&ro, &data_dir, id) });
            cx.spawn(async move |this, cx| {
                let got = work.await;
                let _ = this.update(cx, |c, cx| {
                    // (not when it was forgotten meanwhile)
                    if let Some(f) = c.frames.get_mut(&id) {
                        *f = got;
                        cx.notify();
                    }
                });
            })
            .detach();
        }
    }

    /// The picture or frame `id` as read (`None`: not yet, or nothing to show).
    pub fn frame(&self, id: i64) -> Option<Arc<RenderImage>> {
        self.frames.get(&id).cloned().flatten()
    }

    /// Forgets the faces asked for longest ago, but none of `shown`, until `limit` are left; they are read again
    /// when wanted again. Their images leave the GPU, so it does a frame's share at a time: call it in every
    /// drawing. Only screens that can show more faces than should stay in memory need it.
    pub fn trim(&mut self, shown: &[i64], limit: usize, window: &mut Window) {
        let mut left = RELEASE_PER_FRAME;
        for _ in 0..self.order.len().saturating_sub(limit) {
            if left == 0 {
                break;
            }
            let Some(id) = self.order.pop_front() else {
                break;
            };
            if shown.contains(&id) {
                self.order.push_back(id);
                continue;
            }
            self.asked.remove(&id);
            self.cut.remove(&id);
            if let Some(Some(image)) = self.images.remove(&id) {
                left -= 1;
                // an image the renderer no longer knows needs nothing more
                let _ = window.drop_image(image);
            }
        }
    }

    /// [`FaceCache::trim`] for a screen that shows the candidates `cands`: the pictures and frames of the scene
    /// candidates are forgotten in the same way, down to `limit` of them.
    pub fn trim_of(&mut self, cands: &[Cand<i64>], limit: usize, window: &mut Window) {
        let faces = cands.iter().flat_map(|c| [c.pre_face, c.ref_face]);
        let faces: Vec<i64> = faces.flatten().collect();
        self.trim(&faces, limit, window);
        let shown = |id| {
            let mut frames = cands.iter().filter_map(|c| c.frames);
            frames.any(|(a, b)| a == id || b == id)
        };
        let mut left = RELEASE_PER_FRAME;
        for _ in 0..self.frame_order.len().saturating_sub(limit) {
            if left == 0 {
                break;
            }
            let Some(id) = self.frame_order.pop_front() else {
                break;
            };
            if shown(id) {
                self.frame_order.push_back(id);
                continue;
            }
            if let Some(Some(image)) = self.frames.remove(&id) {
                left -= 1;
                let _ = window.drop_image(image);
            }
        }
    }

    /// How many faces are kept.
    pub fn kept(&self) -> usize {
        self.images.len()
    }

    /// How many pictures and frames of the scene candidates are kept.
    pub fn frames_kept(&self) -> usize {
        self.frames.len()
    }

    fn load(&mut self, ids: Vec<i64>, cx: &mut Context<Self>) {
        let s = self.session.read(cx);
        let (ro, data_dir) = (s.ro(), s.data_dir.clone());
        let work = cx
            .background_executor()
            .spawn(async move { load(&ro, &data_dir, ids) });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |c, cx| {
                let mut no_crop = Vec::new();
                for f in got {
                    if !c.asked.contains(&f.id) {
                        continue; // forgotten meanwhile
                    }
                    if f.wants_crop {
                        c.cut.insert(f.id);
                        no_crop.push(f.id);
                    } else {
                        c.cut.remove(&f.id);
                    }
                    c.images.insert(f.id, f.image);
                }
                if !no_crop.is_empty() {
                    c.session.update(cx, |s, cx| s.ask_crops(no_crop, cx));
                }
                cx.notify();
            });
        })
        .detach();
    }
}

/// What tells a candidate, side by side: the file's and the person's face, or (by the scene) picture.
pub fn pair_boxes(cache: &Entity<FaceCache>, c: &Cand<i64>, size: f32, cx: &App) -> [Div; 2] {
    let cache = cache.read(cx);
    match c.frames {
        Some((a, b)) => [a, b].map(|i| image_box(cache.frame(i), size, ObjectFit::Contain)),
        None => [c.pre_face, c.ref_face].map(|i| face_box(i.and_then(|i| cache.get(i)), size)),
    }
}

/// A face `size` pixels square, or a grey square without one.
pub fn face_box(image: Option<Arc<RenderImage>>, size: f32) -> Div {
    image_box(image, size, ObjectFit::Cover)
}

fn image_box(image: Option<Arc<RenderImage>>, size: f32, fit: ObjectFit) -> Div {
    div()
        .size(px(size))
        .flex_none()
        .bg(rgb(0x3a3a3a))
        .when_some(image, |d, image| {
            d.child(img(ImageSource::Render(image)).size_full().object_fit(fit))
        })
}

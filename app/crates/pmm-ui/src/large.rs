//! Files shown large: over a screen's grid, and side by side on 切り抜き. An image is read from the file itself, others
//! (videos among them) from their thumbnail.
//!
//! GPUI keeps every picture `img(path)` ever showed, whole. Here they are read on the background executor, no bigger
//! than a screen ([`LARGE_PX`]), and only the one shown and those next to it are kept ([`LargePictures`]).

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;

use gpui::{
    AnyElement, Context, ImageSource, ObjectFit, RenderImage, StyledImage, Task, Window, div, img,
    prelude::*,
};
use pmm_media::picture::decode_picture;

use crate::theme;

/// Files shown from the file itself.
const IMAGE_EXTS: [&str; 6] = ["jpg", "jpeg", "png", "gif", "webp", "bmp"];

/// The longer side a picture is kept at.
pub const LARGE_PX: u32 = 2560;

/// A picture to show: the file, or, when it is no image or cannot be read, another picture of it.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Ask {
    file: Option<PathBuf>,
    thumb: Option<PathBuf>,
}

impl Ask {
    pub fn new(file: Option<PathBuf>, thumb: Option<PathBuf>) -> Self {
        let is_image = |p: &PathBuf| {
            let ext = p.extension().unwrap_or_default().to_string_lossy();
            IMAGE_EXTS.contains(&ext.to_lowercase().as_str())
        };
        Ask {
            file: file.filter(is_image),
            thumb,
        }
    }

    /// Slow: on the background executor.
    fn read(self) -> Option<Arc<RenderImage>> {
        let read = |p: PathBuf| decode_picture(&p, LARGE_PX);
        let (frames, _) = self
            .file
            .and_then(read)
            .or_else(|| self.thumb.and_then(read))?;
        Some(Arc::new(RenderImage::new(frames)))
    }
}

enum Slot {
    /// dropped when it is no longer wanted, which stops one that has not begun
    Reading(#[allow(dead_code)] Task<()>),
    /// `None`: neither could be read
    Read(Option<Arc<RenderImage>>),
}

/// The pictures of a screen that are shown large, or may be next.
#[derive(Default)]
pub struct LargePictures {
    kept: HashMap<Ask, Slot>,
    /// no longer wanted; they leave the GPU with the next drawing
    gone: Vec<Arc<RenderImage>>,
}

impl LargePictures {
    /// Reads those of `asks` not read yet, and lets go of all others. Call it in every drawing.
    pub fn want(&mut self, asks: Vec<Ask>, window: &mut Window, cx: &mut Context<Self>) {
        for (_, slot) in self.kept.extract_if(|a, _| !asks.contains(a)) {
            if let Slot::Read(Some(image)) = slot {
                self.gone.push(image);
            }
        }
        for image in self.gone.drain(..) {
            // an image the renderer no longer knows needs nothing more
            let _ = window.drop_image(image);
        }
        for ask in asks {
            if self.kept.contains_key(&ask) {
                continue;
            }
            let (work, key) = (ask.clone(), ask.clone());
            let work = cx.background_executor().spawn(async move { work.read() });
            let task = cx.spawn(async move |this, cx| {
                let got = work.await;
                let _ = this.update(cx, |p, cx| {
                    if let Some(slot) = p.kept.get_mut(&key) {
                        *slot = Slot::Read(got);
                        cx.notify();
                    }
                });
            });
            self.kept.insert(ask, Slot::Reading(task));
        }
    }

    /// The picture (`None`: it is still being read, or not wanted; `Some(None)`: it cannot be read).
    pub fn get(&self, ask: &Ask) -> Option<Option<Arc<RenderImage>>> {
        match self.kept.get(ask)? {
            Slot::Reading(_) => None,
            Slot::Read(image) => Some(image.clone()),
        }
    }

    /// How many pictures are read, or being read.
    pub fn kept(&self) -> usize {
        self.kept.len()
    }
}

/// Place `at` of `n`, and the one after and the one before it, going round.
pub fn around(at: usize, n: usize) -> Vec<usize> {
    let mut out: Vec<usize> = Vec::new();
    for i in [at, at + 1, at + n.saturating_sub(1)] {
        if n > 0 && !out.contains(&(i % n)) {
            out.push(i % n);
        }
    }
    out
}

/// The picture filling its box, or `missing` when it cannot be read.
pub fn picture(got: Option<Option<Arc<RenderImage>>>, missing: &str) -> AnyElement {
    let say = |t: String| {
        div()
            .text_sm()
            .text_color(theme::dim())
            .child(t)
            .into_any_element()
    };
    match got {
        Some(Some(image)) => img(ImageSource::Render(image))
            .size_full()
            // else a portrait one is laid out by its own shape, higher than the box
            .max_h_full()
            .object_fit(ObjectFit::Contain)
            .into_any_element(),
        Some(None) => say(missing.to_owned()),
        None => say("読んでいます…".to_owned()),
    }
}

pub fn large_box(got: Option<Option<Arc<RenderImage>>>, caption: String) -> AnyElement {
    div()
        .id("large")
        .absolute()
        .inset_0()
        .flex()
        .flex_col()
        .bg(theme::bg())
        .child(
            div()
                .flex_1()
                .min_h_0()
                .overflow_hidden()
                .p_2()
                .flex()
                .justify_center()
                .child(picture(got, "画像を読めません")),
        )
        .child(
            div()
                .flex()
                .flex_row()
                .gap_2()
                .p_1()
                .text_sm()
                .child(div().min_w_0().truncate().child(caption))
                .child(
                    div()
                        .flex_none()
                        .text_xs()
                        .text_color(theme::dim())
                        .child("← → 前・次 · Space / Esc 戻る"),
                ),
        )
        .into_any_element()
}

#[cfg(test)]
mod tests {
    use super::*;
    use gpui::{Render, TestApp};

    /// Draws the pictures asked for, as the screens do.
    struct Shows {
        pictures: gpui::Entity<LargePictures>,
        asks: Vec<Ask>,
    }

    impl Render for Shows {
        fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
            let asks = self.asks.clone();
            self.pictures.update(cx, |p, cx| p.want(asks, window, cx));
            let p = self.pictures.read(cx);
            let all = self.asks.iter().map(|a| picture(p.get(a), "なし"));
            div().size_full().children(all.collect::<Vec<_>>())
        }
    }

    #[test]
    fn only_what_is_wanted_is_kept_and_no_bigger_than_a_screen() {
        let (t, parts) = crate::test_support::make("large");
        drop(parts);
        let file = |name: &str, px: u32| {
            let path = t.0.join(name);
            crate::test_support::write_jpeg(&path, px);
            path
        };
        let big = Ask::new(Some(file("大きい.jpg", 3000)), None);
        // a video is shown by its thumbnail, and so is a picture that cannot be read
        let video = Ask::new(Some(t.0.join("v.mp4")), Some(file("thumb.jpg", 30)));
        let broken = Ask::new(Some(t.0.join("無い.jpg")), Some(file("thumb2.jpg", 20)));
        let none = Ask::new(Some(t.0.join("無い.png")), None);

        let mut app = TestApp::new();
        let pictures = app.update(|cx| cx.new(|_| LargePictures::default()));
        let shows = Shows {
            pictures: pictures.clone(),
            asks: vec![big.clone(), video.clone(), broken.clone(), none.clone()],
        };
        let mut win = app.open_window(|_, _| shows);
        win.draw();
        app.run_until_parked();
        win.draw();
        let width = |app: &TestApp, a: &Ask| {
            app.read(|cx| {
                let got = pictures.read(cx).get(a).unwrap()?;
                Some(got.size(0).width.0)
            })
        };
        assert_eq!(width(&app, &big), Some(LARGE_PX as i32));
        assert_eq!(width(&app, &video), Some(30));
        assert_eq!(width(&app, &broken), Some(20));
        assert_eq!(width(&app, &none), None);

        win.update(|w, _, cx| {
            w.asks.truncate(1);
            cx.notify();
        });
        win.draw();
        app.read(|cx| {
            let p = pictures.read(cx);
            assert_eq!(p.kept(), 1);
            assert!(p.get(&video).is_none() && p.get(&big).is_some());
        });
    }

    #[test]
    fn the_one_shown_and_those_next_to_it() {
        assert_eq!(around(0, 5), [0, 1, 4]);
        assert_eq!(around(4, 5), [4, 0, 3]);
        assert_eq!(around(1, 2), [1, 0]);
        assert_eq!(around(0, 1), [0]);
        assert!(around(0, 0).is_empty());
    }
}

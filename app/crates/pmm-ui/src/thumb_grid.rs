//! A virtualised grid of thumbnails (M1 plan A3, from M0's `grid.rs`).
//!
//! Thumbnails are decoded on background threads, the ones on screen first; the cache is limited by
//! the total size of its images; and images that leave the cache are released from the GPU at most
//! [`RELEASE_PER_FRAME`] per frame (M0 results 5.1). The queue logic itself lives in `pmm-media`.

use std::ops::Range;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use gpui::{
    App, Context, FocusHandle, Focusable, ImageSource, KeyDownEvent, ObjectFit, RenderImage,
    ScrollDelta, ScrollEvent, ScrollStrategy, StyledImage, UniformListScrollHandle, Window, div,
    img, prelude::*, px, rgb, uniform_list,
};
use pmm_media::cache::{ByteLru, CACHE_LIMIT_BYTES};
use pmm_media::loader::{LOADER_THREADS, Loader};
use pmm_media::release::{RELEASE_PER_FRAME, ReleaseQueue};
use pmm_media::thumb::decode_thumb;

/// The five cell sizes, in pixels.
pub const LEVELS: [u32; 5] = [64, 96, 128, 192, 256];
const GAP: f32 = 4.0;
const PAD: f32 = 8.0;
/// Room for the scroll bar.
const SCROLLBAR: f32 = 14.0;
/// How often finished decodes are taken in.
const POLL: Duration = Duration::from_millis(8);

/// Where the thumbnail of item `id` is.
pub type ThumbPath = Arc<dyn Fn(u32) -> PathBuf + Send + Sync>;

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
struct Key {
    id: u32,
    px: u32,
}

/// A decoded image and its size in bytes.
type Image = (Arc<RenderImage>, usize);

pub struct ThumbGrid {
    count: usize,
    level: usize,
    scroll: UniformListScrollHandle,
    loader: Loader<Key, Arc<RenderImage>>,
    cache: ByteLru<Key, Image>,
    release: ReleaseQueue<Key, Image>,
    /// Older copies of a key that came back while the key was still waiting to be released; they go
    /// with the next frame's share.
    release_extra: Vec<Arc<RenderImage>>,
    frame_no: u64,
    cols: usize,
    visible_rows: Range<usize>,
    visible_loaded: (usize, usize),
    pending_scroll_item: Option<usize>,
    focus: FocusHandle,
    _poll: gpui::Task<()>,
}

impl ThumbGrid {
    /// A grid of `count` items whose thumbnails are at `path(id)`.
    pub fn new(count: usize, path: ThumbPath, cx: &mut Context<Self>) -> Self {
        let loader = Loader::new(LOADER_THREADS, move |k: &Key| {
            let (frame, bytes) = decode_thumb(&path(k.id), k.px)?;
            Some((Arc::new(RenderImage::new(vec![frame])), bytes))
        });
        let poll = cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor().timer(POLL).await;
                let alive = this.update(cx, |g, cx| {
                    if g.take_finished() {
                        cx.notify();
                    }
                });
                if alive.is_err() {
                    break;
                }
            }
        });
        Self {
            count,
            level: 2,
            scroll: UniformListScrollHandle::new(),
            loader,
            cache: ByteLru::new(CACHE_LIMIT_BYTES),
            release: ReleaseQueue::new(),
            release_extra: Vec::new(),
            frame_no: 0,
            cols: 1,
            visible_rows: 0..0,
            visible_loaded: (0, 0),
            pending_scroll_item: None,
            focus: cx.focus_handle(),
            _poll: poll,
        }
    }

    /// The index into [`LEVELS`] of the cell size shown.
    pub fn level(&self) -> usize {
        self.level
    }

    /// Changes the cell size, keeping the first item on screen in view.
    pub fn set_level(&mut self, level: usize, cx: &mut Context<Self>) {
        let level = level.min(LEVELS.len() - 1);
        if level == self.level {
            return;
        }
        self.pending_scroll_item = Some(self.visible_rows.start * self.cols);
        self.level = level;
        cx.notify();
    }

    pub fn scroll_handle(&self) -> &UniformListScrollHandle {
        &self.scroll
    }

    pub fn cols(&self) -> usize {
        self.cols
    }

    pub fn total_rows(&self) -> usize {
        self.count.div_ceil(self.cols)
    }

    /// The rows drawn in the last frame.
    pub fn visible_rows(&self) -> Range<usize> {
        self.visible_rows.clone()
    }

    /// Of the cells drawn in the last frame: how many had their image, and how many there were.
    pub fn visible_loaded(&self) -> (usize, usize) {
        self.visible_loaded
    }

    /// The total size of the cached images.
    pub fn cache_bytes(&self) -> usize {
        self.cache.bytes()
    }

    /// How many images wait to be released from the GPU.
    pub fn waiting_release(&self) -> usize {
        self.release.len() + self.release_extra.len()
    }

    /// Moves finished decodes into the cache. Returns true if anything changed.
    fn take_finished(&mut self) -> bool {
        let mut changed = false;
        for done in self.loader.finished() {
            if let Some((image, bytes)) = done.value {
                if let Some((old, _)) =
                    self.cache
                        .insert(done.key, (image, bytes), bytes, self.frame_no)
                {
                    self.release_extra.push(old);
                }
                changed = true;
            }
        }
        for (key, image) in self.cache.evict(self.frame_no) {
            if let Some((old, _)) = self.release.push(key, image) {
                self.release_extra.push(old);
            }
            changed = true;
        }
        changed
    }

    /// Hands this frame's share of the waiting images back to the renderer.
    fn release_some(&mut self, window: &mut Window) {
        let extra = self.release_extra.len().min(RELEASE_PER_FRAME);
        let mut out: Vec<Arc<RenderImage>> = self.release_extra.drain(..extra).collect();
        out.extend(
            self.release
                .take(RELEASE_PER_FRAME - extra)
                .into_iter()
                .map(|(image, _)| image),
        );
        for image in out {
            // An image the renderer no longer knows needs nothing more.
            let _ = window.drop_image(image);
        }
    }

    fn render_rows(&mut self, range: Range<usize>) -> Vec<gpui::AnyElement> {
        let cell = LEVELS[self.level] as f32;
        let px_key = LEVELS[self.level];
        let cols = self.cols;
        let count = self.count;
        let frame = self.frame_no;
        self.visible_rows = range.clone();
        let screen = range.len().max(1);

        // Wanted: what is on screen, then two screens below and one above.
        let keys_in = |rows: Range<usize>| {
            rows.flat_map(move |row| (0..cols).map(move |c| row * cols + c))
                .take_while(move |id| *id < count)
                .map(move |id| Key {
                    id: id as u32,
                    px: px_key,
                })
        };
        let below = range.end..(range.end + screen * 2).min(self.total_rows());
        let above = range.start.saturating_sub(screen)..range.start;
        let mut wanted = Vec::new();
        for key in keys_in(range.clone())
            .chain(keys_in(below))
            .chain(keys_in(above))
        {
            if self.cache.contains(&key) {
                continue;
            }
            // Still waiting to be released: take it back instead of decoding it again.
            if let Some((image, bytes)) = self.release.reclaim(&key) {
                self.cache.insert(key, (image, bytes), bytes, frame);
                continue;
            }
            wanted.push(key);
        }
        self.loader.set_wanted(wanted);

        let (mut loaded, mut shown) = (0, 0);
        let mut rows = Vec::with_capacity(range.len());
        for row in range {
            let mut row_el = div().flex().flex_row().gap(px(GAP)).h(px(cell + GAP));
            for key in keys_in(row..row + 1) {
                shown += 1;
                let mut cell_el = div().size(px(cell)).bg(rgb(0x3a3a3a));
                if let Some((image, _)) = self.cache.get(&key, frame) {
                    loaded += 1;
                    cell_el = cell_el.child(
                        img(ImageSource::Render(image.clone()))
                            .size_full()
                            .object_fit(ObjectFit::Contain),
                    );
                }
                row_el = row_el.child(cell_el);
            }
            rows.push(row_el.into_any_element());
        }
        self.visible_loaded = (loaded, shown);
        rows
    }

    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        match (k.modifiers.control, k.key.as_str()) {
            (true, "=" | "+" | "up") => self.set_level(self.level + 1, cx),
            (true, "-" | "down") => self.set_level(self.level.saturating_sub(1), cx),
            (false, "1" | "2" | "3" | "4" | "5") => {
                let n: usize = k.key.parse().unwrap_or(1);
                self.set_level(n - 1, cx);
            }
            (false, "home") => {
                self.scroll.scroll_to_item(0, ScrollStrategy::Top);
                cx.notify();
            }
            (false, "end") => {
                self.scroll
                    .scroll_to_item(self.total_rows().saturating_sub(1), ScrollStrategy::Bottom);
                cx.notify();
            }
            _ => return,
        }
        cx.stop_propagation();
    }

    fn on_wheel(&mut self, ev: &ScrollEvent, _: &mut Window, cx: &mut Context<Self>) {
        if !ev.modifiers.control {
            return;
        }
        let dy = match ev.delta {
            ScrollDelta::Pixels(p) => f32::from(p.y),
            ScrollDelta::Lines(l) => l.y,
        };
        if dy > 0.0 {
            self.set_level(self.level + 1, cx);
        } else if dy < 0.0 {
            self.set_level(self.level.saturating_sub(1), cx);
        }
        cx.stop_propagation();
    }
}

impl Focusable for ThumbGrid {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for ThumbGrid {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        self.frame_no += 1;
        self.release_some(window);
        let cell = LEVELS[self.level] as f32;
        let width = f32::from(window.viewport_size().width) - PAD * 2.0 - SCROLLBAR;
        self.cols = ((width + GAP) / (cell + GAP)).floor().max(1.0) as usize;
        if let Some(item) = self.pending_scroll_item.take() {
            self.scroll
                .scroll_to_item(item / self.cols, ScrollStrategy::Top);
        }
        if self.waiting_release() > 0 {
            window.request_animation_frame();
        }
        div()
            .id("thumb-grid")
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .on_scroll(cx.listener(Self::on_wheel))
            .size_full()
            .p(px(PAD))
            .bg(rgb(0x1e1e1e))
            .child(
                uniform_list(
                    "thumbs",
                    self.total_rows(),
                    cx.processor(|this, range: Range<usize>, _, _| this.render_rows(range)),
                )
                .track_scroll(&self.scroll)
                .size_full(),
            )
    }
}

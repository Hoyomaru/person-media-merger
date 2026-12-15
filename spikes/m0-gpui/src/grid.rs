//! T2: virtualised grid of 100k thumbnails with background decoding and an LRU.

use std::collections::{HashMap, HashSet, VecDeque};
use std::ops::Range;
use std::sync::mpsc;
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

use gpui::{
    App, Context, ExternalPaths, FocusHandle, Focusable, ImageSource, KeyDownEvent, ObjectFit, RenderImage,
    ScrollDelta, ScrollEvent, ScrollStrategy, StyledImage, UniformListScrollHandle, Window, div,
    img, point, prelude::*, px, rgb, uniform_list,
};

use crate::data::{self, THUMB_COUNT};
use crate::dropcheck;
use crate::stats::{self, FrameStats, Summary};

pub const LEVELS: [u32; 5] = [64, 96, 128, 192, 256];
const GAP: f32 = 4.0;
const PAD: f32 = 8.0;
const CACHE_CAP_BYTES: usize = 256 << 20;
const AUTOSCROLL_PX_PER_S: f32 = 3000.0;
const AUTOSCROLL_SECS: u64 = 10;
const LOADER_THREADS: usize = 6;

#[derive(Clone, Copy, PartialEq, Eq, Hash)]
struct Key {
    id: u32,
    px: u32,
}

struct Loaded {
    key: Key,
    image: Option<Arc<RenderImage>>,
    bytes: usize,
}

#[derive(Default)]
struct Queue {
    items: VecDeque<Key>,
    in_flight: HashSet<Key>,
}

struct Loader {
    shared: Arc<(Mutex<Queue>, Condvar)>,
    rx: mpsc::Receiver<Loaded>,
}

impl Loader {
    fn new() -> Self {
        let shared: Arc<(Mutex<Queue>, Condvar)> = Arc::default();
        let (tx, rx) = mpsc::channel();
        for _ in 0..LOADER_THREADS {
            let shared = shared.clone();
            let tx = tx.clone();
            std::thread::spawn(move || {
                loop {
                    let key = {
                        let (lock, cv) = &*shared;
                        let mut q = lock.lock().unwrap();
                        loop {
                            if let Some(k) = q.items.pop_front() {
                                q.in_flight.insert(k);
                                break k;
                            }
                            q = cv.wait(q).unwrap();
                        }
                    };
                    let (image, bytes) = match decode(key) {
                        Some((i, b)) => (Some(i), b),
                        None => (None, 0),
                    };
                    if tx.send(Loaded { key, image, bytes }).is_err() {
                        return;
                    }
                }
            });
        }
        Self { shared, rx }
    }

    /// Replace the pending queue; visible items come first, then prefetch.
    fn set_wanted(&self, wanted: Vec<Key>) {
        let (lock, cv) = &*self.shared;
        let mut q = lock.lock().unwrap();
        q.items.clear();
        for k in wanted {
            if !q.in_flight.contains(&k) {
                q.items.push_back(k);
            }
        }
        cv.notify_all();
    }

    fn finished(&self, key: Key) {
        self.shared.0.lock().unwrap().in_flight.remove(&key);
    }
}

fn decode(key: Key) -> Option<(Arc<RenderImage>, usize)> {
    let bytes = std::fs::read(data::thumb_path(key.id)).ok()?;
    let decoded = image::load_from_memory_with_format(&bytes, image::ImageFormat::Jpeg).ok()?;
    let mut rgba = if decoded.width().max(decoded.height()) > key.px {
        decoded.thumbnail(key.px, key.px).to_rgba8()
    } else {
        decoded.to_rgba8()
    };
    // GPUI expects BGRA.
    for p in rgba.pixels_mut() {
        p.0.swap(0, 2);
    }
    let size = rgba.as_raw().len();
    let frame = image::Frame::new(rgba);
    Some((Arc::new(RenderImage::new(vec![frame])), size))
}

struct Entry {
    image: Arc<RenderImage>,
    bytes: usize,
    last_used: u64,
}

struct AutoScroll {
    started: Instant,
    last: Instant,
    stats: FrameStats,
    loaded_sum: f64,
    loaded_frames: usize,
    mem_max: u64,
}

#[derive(serde::Serialize)]
pub struct LevelResult {
    pub px: u32,
    pub cols: usize,
    pub autoscroll: Summary,
    pub visible_loaded_ratio: f64,
    pub end_jump_full_ms: f64,
    pub private_max_mb: u64,
    pub working_set_mb: u64,
    pub cache_mb: u64,
    /// fake-worker mode running beside the benchmark (T7), if any.
    pub worker: Option<String>,
}

enum BenchPhase {
    Warm(Instant),
    Auto,
    Jump,
}

pub struct Bench {
    level_idx: usize,
    phase: BenchPhase,
    current: Option<LevelResult>,
    pub results: Vec<LevelResult>,
}

pub struct Grid {
    level: usize,
    scroll: UniformListScrollHandle,
    loader: Loader,
    cache: HashMap<Key, Entry>,
    cache_bytes: usize,
    to_drop: Vec<Arc<RenderImage>>,
    frame_no: u64,
    cols: usize,
    visible_rows: Range<usize>,
    visible_loaded: (usize, usize),
    focus: FocusHandle,
    auto: Option<AutoScroll>,
    jump_started: Option<Instant>,
    pending_scroll_item: Option<usize>,
    bench: Option<Bench>,
    pub status: String,
    _poll: gpui::Task<()>,
}

impl Grid {
    pub fn new(bench: bool, cx: &mut Context<Self>) -> Self {
        let poll = cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor()
                    .timer(Duration::from_millis(8))
                    .await;
                let alive = this.update(cx, |g, cx| {
                    if g.drain() {
                        cx.notify();
                    }
                });
                if alive.is_err() {
                    break;
                }
            }
        });
        Self {
            level: 2,
            scroll: UniformListScrollHandle::new(),
            loader: Loader::new(),
            cache: HashMap::new(),
            cache_bytes: 0,
            to_drop: Vec::new(),
            frame_no: 0,
            cols: 1,
            visible_rows: 0..0,
            visible_loaded: (0, 0),
            focus: cx.focus_handle(),
            auto: None,
            jump_started: None,
            pending_scroll_item: None,
            bench: bench.then(|| Bench {
                level_idx: 0,
                phase: BenchPhase::Warm(Instant::now() + Duration::from_millis(2500)),
                current: None,
                results: Vec::new(),
            }),
            status: String::new(),
            _poll: poll,
        }
    }

    fn cell(&self) -> f32 {
        LEVELS[self.level] as f32
    }

    /// Pull finished decodes into the cache. Returns true if anything changed.
    fn drain(&mut self) -> bool {
        let mut changed = false;
        while let Ok(done) = self.loader.rx.try_recv() {
            self.loader.finished(done.key);
            if let Some(image) = done.image {
                self.cache_bytes += done.bytes;
                if let Some(old) = self.cache.insert(
                    done.key,
                    Entry {
                        image,
                        bytes: done.bytes,
                        last_used: self.frame_no,
                    },
                ) {
                    self.cache_bytes -= old.bytes;
                    self.to_drop.push(old.image);
                }
                changed = true;
            }
        }
        if self.cache_bytes > CACHE_CAP_BYTES {
            self.evict();
            changed = true;
        }
        changed
    }

    fn evict(&mut self) {
        let target = CACHE_CAP_BYTES * 8 / 10;
        let mut keys: Vec<(u64, Key)> = self
            .cache
            .iter()
            .filter(|(_, e)| e.last_used + 1 < self.frame_no)
            .map(|(k, e)| (e.last_used, *k))
            .collect();
        keys.sort_unstable_by_key(|(t, _)| *t);
        for (_, k) in keys {
            if self.cache_bytes <= target {
                break;
            }
            if let Some(e) = self.cache.remove(&k) {
                self.cache_bytes -= e.bytes;
                self.to_drop.push(e.image);
            }
        }
    }

    pub fn set_level(&mut self, level: usize, cx: &mut Context<Self>) {
        let level = level.min(LEVELS.len() - 1);
        if level == self.level {
            return;
        }
        // Keep the first visible item in view across the change.
        let first = self.visible_rows.start * self.cols;
        self.level = level;
        self.pending_scroll_item = Some(first);
        cx.notify();
    }

    pub fn start_autoscroll(&mut self) {
        let now = Instant::now();
        self.auto = Some(AutoScroll {
            started: now,
            last: now,
            stats: FrameStats::default(),
            loaded_sum: 0.0,
            loaded_frames: 0,
            mem_max: 0,
        });
    }

    fn total_rows(&self) -> usize {
        (THUMB_COUNT as usize).div_ceil(self.cols)
    }

    fn render_rows(&mut self, range: Range<usize>) -> Vec<gpui::AnyElement> {
        let cell = self.cell();
        let px_key = LEVELS[self.level];
        let cols = self.cols;
        let total = THUMB_COUNT as usize;
        self.visible_rows = range.clone();
        let rows_on_screen = range.len().max(1);

        // Wanted: visible first, then a screen below and half a screen above.
        let mut wanted = Vec::new();
        let push_rows =|rows: Range<usize>, wanted: &mut Vec<Key>, cache: &HashMap<Key, Entry>| {
            for row in rows {
                for c in 0..cols {
                    let id = row * cols + c;
                    if id >= total {
                        break;
                    }
                    let key = Key { id: id as u32, px: px_key };
                    if !cache.contains_key(&key) {
                        wanted.push(key);
                    }
                }
            }
        };
        push_rows(range.clone(), &mut wanted, &self.cache);
        let below = range.end..(range.end + rows_on_screen * 2).min(self.total_rows());
        push_rows(below, &mut wanted, &self.cache);
        let above = range.start.saturating_sub(rows_on_screen)..range.start;
        push_rows(above, &mut wanted, &self.cache);
        self.loader.set_wanted(wanted);

        let mut loaded = 0;
        let mut shown = 0;
        let frame_no = self.frame_no;
        let mut rows = Vec::with_capacity(range.len());
        for row in range {
            let mut row_el = div().flex().flex_row().gap(px(GAP)).h(px(cell + GAP));
            for c in 0..cols {
                let id = row * cols + c;
                if id >= total {
                    break;
                }
                shown += 1;
                let key = Key { id: id as u32, px: px_key };
                let mut cell_el = div().size(px(cell)).bg(rgb(0x3a3a3a));
                if let Some(e) = self.cache.get_mut(&key) {
                    e.last_used = frame_no;
                    loaded += 1;
                    cell_el = cell_el.child(
                        img(ImageSource::Render(e.image.clone()))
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

    fn on_key(&mut self, ev: &KeyDownEvent, _w: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        match (k.modifiers.control, k.key.as_str()) {
            (true, "=") | (true, "+") | (true, "up") => self.set_level(self.level + 1, cx),
            (true, "-") | (true, "down") => self.set_level(self.level.saturating_sub(1), cx),
            (false, "1" | "2" | "3" | "4" | "5") => {
                let n = k.key.parse::<usize>().unwrap() - 1;
                self.set_level(n, cx);
            }
            (false, "a") => {
                self.start_autoscroll();
                cx.notify();
            }
            (false, "end") => {
                self.scroll
                    .scroll_to_item(self.total_rows() - 1, ScrollStrategy::Bottom);
                self.jump_started = Some(Instant::now());
                cx.notify();
            }
            (false, "home") => {
                self.scroll.scroll_to_item(0, ScrollStrategy::Top);
                cx.notify();
            }
            _ => return,
        }
        cx.stop_propagation();
    }

    fn on_wheel(&mut self, ev: &ScrollEvent, _w: &mut Window, cx: &mut Context<Self>) {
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

    /// Advance the autoscroll / bench state machine. Called once per frame.
    fn tick(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let now = Instant::now();
        let mut keep_animating = false;

        if let Some(auto) = &mut self.auto {
            let dt = now - auto.last;
            if auto.stats.samples_ms.is_empty() && dt.is_zero() {
                // first frame of the run
            } else {
                auto.stats.push(dt.as_secs_f64() * 1000.0);
            }
            auto.last = now;
            let (loaded, shown) = self.visible_loaded;
            if shown > 0 {
                auto.loaded_sum += loaded as f64 / shown as f64;
                auto.loaded_frames += 1;
            }
            auto.mem_max = auto.mem_max.max(stats::PRIVATE_BYTES.load(std::sync::atomic::Ordering::Relaxed));
            let base = self.scroll.0.borrow().base_handle.clone();
            let off = base.offset();
            let max = base.max_offset();
            let mut y = f32::from(off.y) - AUTOSCROLL_PX_PER_S * dt.as_secs_f32();
            if -y > f32::from(max.y) {
                y = 0.0;
            }
            base.set_offset(point(off.x, px(y)));
            let secs = std::env::var("M0_AUTO_SECS")
                .ok()
                .and_then(|s| s.parse().ok())
                .unwrap_or(AUTOSCROLL_SECS);
            if now - auto.started >= Duration::from_secs(secs) {
                let auto = self.auto.take().unwrap();
                let summary = auto.stats.summary();
                let ratio = if auto.loaded_frames > 0 {
                    auto.loaded_sum / auto.loaded_frames as f64
                } else {
                    0.0
                };
                self.status = format!(
                    "autoscroll {}px: median {:.1}ms p95 {:.1}ms max {:.1}ms, loaded {:.0}%",
                    LEVELS[self.level],
                    summary.median_ms,
                    summary.p95_ms,
                    summary.max_ms,
                    ratio * 100.0
                );
                eprintln!("[grid] {}", self.status);
                let last_row = self.total_rows() - 1;
                if let Some(b) = &mut self.bench {
                    b.current = Some(LevelResult {
                        px: LEVELS[self.level],
                        cols: self.cols,
                        autoscroll: summary,
                        visible_loaded_ratio: ratio,
                        end_jump_full_ms: 0.0,
                        private_max_mb: stats::mb(auto.mem_max),
                        working_set_mb: 0,
                        cache_mb: 0,
                        worker: crate::worker::mode_label(),
                    });
                    self.scroll
                        .scroll_to_item(last_row, ScrollStrategy::Bottom);
                    self.jump_started = Some(now);
                    b.phase = BenchPhase::Jump;
                }
            }
            keep_animating = true;
        }

        if let Some(started) = self.jump_started {
            let (loaded, shown) = self.visible_loaded;
            let at_end = self.visible_rows.end >= self.total_rows();
            if at_end && shown > 0 && loaded == shown {
                let ms = (now - started).as_secs_f64() * 1000.0;
                self.jump_started = None;
                self.status = format!("end jump: all visible loaded after {ms:.0}ms");
                eprintln!("[grid] {}", self.status);
                if let Some(b) = &mut self.bench
                    && let BenchPhase::Jump = b.phase
                {
                    let mut r = b.current.take().unwrap();
                    r.end_jump_full_ms = ms;
                    r.working_set_mb = stats::mb(stats::WORKING_SET.load(std::sync::atomic::Ordering::Relaxed));
                    r.cache_mb = stats::mb(self.cache_bytes as u64);
                    data::write_result(
                        "grid.jsonl",
                        &serde_json::to_string(&r).unwrap(),
                    );
                    b.results.push(r);
                    b.level_idx += 1;
                    if b.level_idx >= LEVELS.len() {
                        self.bench = None;
                        crate::worker::record_snapshot("grid bench end");
                        cx.quit();
                        return;
                    }
                    b.phase = BenchPhase::Warm(now + Duration::from_millis(1500));
                    let next = b.level_idx;
                    self.scroll.scroll_to_item(0, ScrollStrategy::Top);
                    self.level = next;
                }
            }
            keep_animating = true;
        }

        if let Some(b) = &mut self.bench {
            let first = std::env::var("M0_FIRST_LEVEL")
                .ok()
                .and_then(|s| s.parse().ok())
                .unwrap_or(0usize);
            if b.level_idx < first {
                b.level_idx = first;
            }
            self.level = b.level_idx;
            if let BenchPhase::Warm(until) = b.phase
                && now >= until
            {
                b.phase = BenchPhase::Auto;
                self.start_autoscroll();
            }
            keep_animating = true;
        }

        if keep_animating {
            window.request_animation_frame();
        }
    }
}

impl Focusable for Grid {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

/// How many evicted images to hand back to the renderer per frame. Dropping thousands of
/// small images in one frame (the first eviction, at the 128px level of the benchmark)
/// stalled a frame for ~135ms. M0_DROP_LIMIT=0 means no limit (the old behaviour).
fn drop_limit() -> usize {
    static LIMIT: std::sync::OnceLock<usize> = std::sync::OnceLock::new();
    *LIMIT.get_or_init(|| match std::env::var("M0_DROP_LIMIT").ok().and_then(|v| v.parse().ok()) {
        Some(0) => usize::MAX,
        Some(n) => n,
        None => 64,
    })
}

impl Render for Grid {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        self.frame_no += 1;
        let drop_started = Instant::now();
        let n = self.to_drop.len().min(drop_limit());
        for image in self.to_drop.drain(..n) {
            let _ = window.drop_image(image);
        }
        let drop_ms = drop_started.elapsed().as_secs_f64() * 1000.0;
        if drop_ms > 10.0 {
            eprintln!("[grid] dropped {n} images in {drop_ms:.1}ms ({} left)", self.to_drop.len());
        }
        let cell = self.cell();
        let width = f32::from(window.viewport_size().width) - PAD * 2.0 - 14.0;
        self.cols = ((width + GAP) / (cell + GAP)).floor().max(1.0) as usize;
        if let Some(item) = self.pending_scroll_item.take() {
            self.scroll
                .scroll_to_item(item / self.cols, ScrollStrategy::Top);
        }
        self.tick(window, cx);
        let rows = self.total_rows();
        div()
            .id("grid-root")
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .on_scroll(cx.listener(Self::on_wheel))
            .drag_over::<ExternalPaths>(|style, _, _, _| style.bg(rgb(0x1b2a4a)))
            .on_drop(cx.listener(|this, paths: &ExternalPaths, _w, cx| {
                let report = dropcheck::check(paths.paths());
                this.status = report.summary();
                data::write_result("drop.jsonl", &serde_json::to_string(&report).unwrap());
                cx.notify();
            }))
            .size_full()
            .p(px(PAD))
            .bg(rgb(0x1e1e1e))
            .child(
                uniform_list(
                    "grid",
                    rows,
                    cx.processor(|this, range: Range<usize>, _window, _cx| this.render_rows(range)),
                )
                .track_scroll(&self.scroll)
                .size_full(),
            )
    }
}

impl Grid {
    pub fn info(&self) -> String {
        format!(
            "格子 {}px ×{}列 / 行 {}..{} / 表示 {}/{} / キャッシュ {}件 {}MB / {}",
            LEVELS[self.level],
            self.cols,
            self.visible_rows.start,
            self.visible_rows.end,
            self.visible_loaded.0,
            self.visible_loaded.1,
            self.cache.len(),
            self.cache_bytes >> 20,
            self.status
        )
    }
}

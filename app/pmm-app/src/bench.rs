//! `pmm --bench grid`: M0's grid measurement, kept as a hidden option (M1 plan A3). For each of the
//! five cell sizes: scroll through 100,000 fake thumbnails at 3,000 px/s and time every frame, then
//! jump to the end and time until every cell on screen has its image. One line per size goes to
//! grid.jsonl in the results folder, then the program quits.
//!
//! What to look for (by hand, once at the end of M1): the 95th percentile around 16.7 ms and the
//! longest frame around 30 ms at every size.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use gpui::{
    App, Bounds, Context, Entity, ScrollStrategy, TitlebarOptions, Window, WindowBounds,
    WindowOptions, div, point, prelude::*, px, size,
};
use pmm_ui::thumb_grid::{LEVELS, ThumbGrid};

use crate::fake_data;

const SCROLL_PX_PER_S: f32 = 3000.0;
const WARM_UP: Duration = Duration::from_millis(1500);
/// How long each size scrolls; `PMM_BENCH_SECS` changes it.
const SCROLL_SECS: u64 = 10;

#[derive(serde::Serialize)]
struct LevelResult {
    px: u32,
    cols: usize,
    frames: usize,
    median_ms: f64,
    p95_ms: f64,
    max_ms: f64,
    /// The share of cells on screen that had their image, averaged over the frames.
    visible_loaded_ratio: f64,
    end_jump_full_ms: f64,
    cache_mb: usize,
}

enum Phase {
    Warm(Instant),
    Scroll {
        started: Instant,
        last: Instant,
        frames_ms: Vec<f64>,
        loaded_sum: f64,
    },
    Jump {
        started: Instant,
        partial: LevelResult,
    },
}

struct Bench {
    grid: Entity<ThumbGrid>,
    level: usize,
    phase: Phase,
    scroll_secs: u64,
    results: PathBuf,
}

fn percentile(sorted: &[f64], p: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let i = ((sorted.len() - 1) as f64 * p).round() as usize;
    sorted[i]
}

impl Bench {
    fn tick(&mut self, cx: &mut Context<Self>) {
        let now = Instant::now();
        let (loaded, shown, cols, rows, last_row_on_screen, cache) = {
            let g = self.grid.read(cx);
            let (l, s) = g.visible_loaded();
            (
                l,
                s,
                g.cols(),
                g.total_rows(),
                g.visible_rows().end >= g.total_rows(),
                g.cache_bytes(),
            )
        };
        match &mut self.phase {
            Phase::Warm(until) => {
                if now >= *until {
                    self.phase = Phase::Scroll {
                        started: now,
                        last: now,
                        frames_ms: Vec::new(),
                        loaded_sum: 0.0,
                    };
                }
            }
            Phase::Scroll {
                started,
                last,
                frames_ms,
                loaded_sum,
            } => {
                let dt = now - *last;
                *last = now;
                if !dt.is_zero() {
                    frames_ms.push(dt.as_secs_f64() * 1000.0);
                }
                if shown > 0 {
                    *loaded_sum += loaded as f64 / shown as f64;
                }
                let base = self
                    .grid
                    .read(cx)
                    .scroll_handle()
                    .0
                    .borrow()
                    .base_handle
                    .clone();
                let (off, max) = (base.offset(), base.max_offset());
                let mut y = f32::from(off.y) - SCROLL_PX_PER_S * dt.as_secs_f32();
                if -y > f32::from(max.y) {
                    y = 0.0;
                }
                base.set_offset(point(off.x, px(y)));
                if now - *started >= Duration::from_secs(self.scroll_secs) {
                    let mut sorted = std::mem::take(frames_ms);
                    sorted.sort_by(f64::total_cmp);
                    let partial = LevelResult {
                        px: LEVELS[self.level],
                        cols,
                        frames: sorted.len(),
                        median_ms: percentile(&sorted, 0.5),
                        p95_ms: percentile(&sorted, 0.95),
                        max_ms: sorted.last().copied().unwrap_or(0.0),
                        visible_loaded_ratio: *loaded_sum / sorted.len().max(1) as f64,
                        end_jump_full_ms: 0.0,
                        cache_mb: 0,
                    };
                    self.grid
                        .read(cx)
                        .scroll_handle()
                        .scroll_to_item(rows.saturating_sub(1), ScrollStrategy::Bottom);
                    self.phase = Phase::Jump {
                        started: now,
                        partial,
                    };
                }
            }
            Phase::Jump { started, partial } => {
                if last_row_on_screen && shown > 0 && loaded == shown {
                    partial.end_jump_full_ms = (now - *started).as_secs_f64() * 1000.0;
                    partial.cache_mb = cache >> 20;
                    let line = serde_json::to_string(&*partial).unwrap_or_default();
                    fake_data::write_result(&self.results, "grid.jsonl", &line);
                    self.level += 1;
                    if self.level >= LEVELS.len() {
                        cx.quit();
                        return;
                    }
                    let level = self.level;
                    self.grid.update(cx, |g, cx| {
                        g.scroll_handle().scroll_to_item(0, ScrollStrategy::Top);
                        g.set_level(level, cx);
                    });
                    self.phase = Phase::Warm(now + WARM_UP);
                }
            }
        }
    }
}

impl Render for Bench {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        self.tick(cx);
        window.request_animation_frame();
        div().size_full().child(self.grid.clone())
    }
}

pub fn run(results: PathBuf) {
    if let Err(e) = fake_data::ensure_thumbs() {
        eprintln!("[data] could not make the fake thumbnails: {e}");
        std::process::exit(1);
    }
    let scroll_secs = std::env::var("PMM_BENCH_SECS")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(SCROLL_SECS);
    gpui_platform::application().run(move |cx: &mut App| {
        let bounds = Bounds::centered(None, size(px(1280.), px(800.)), cx);
        let window = cx.open_window(
            WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(bounds)),
                titlebar: Some(TitlebarOptions {
                    title: Some("pmm 格子の計測".into()),
                    ..Default::default()
                }),
                // Measure what the grid can do: do not slow frames down when unfocused.
                inactive_frame_interval: None,
                ..Default::default()
            },
            move |_, cx| {
                let grid = cx.new(|cx| {
                    let mut g = ThumbGrid::new(
                        fake_data::THUMB_COUNT as usize,
                        Arc::new(fake_data::thumb_path),
                        cx,
                    );
                    g.set_level(0, cx);
                    g
                });
                cx.new(|_| Bench {
                    grid,
                    level: 0,
                    phase: Phase::Warm(Instant::now() + WARM_UP),
                    scroll_secs,
                    results,
                })
            },
        );
        window.detach_and_log_err(cx);
        cx.activate(true);
    });
}

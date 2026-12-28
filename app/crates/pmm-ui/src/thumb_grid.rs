//! A virtualised grid of thumbnails (M1 plan A3, from M0's `grid.rs`).
//!
//! Thumbnails are decoded on background threads, the ones on screen first; the cache is limited by
//! the total size of its images; and images that leave the cache are released from the GPU at most
//! [`RELEASE_PER_FRAME`] per frame (M0 results 5.1). The queue logic itself lives in `pmm-media`.
//!
//! With [`ThumbGrid::set_sections`] the cells are cut into titled parts. Title rows are lower than rows of cells,
//! which `uniform_list` cannot do, so there the rows are placed here: all heights are known, and only the rows in
//! view are made.

use std::cell::Cell;
use std::collections::{BTreeSet, HashSet};
use std::ops::Range;
use std::path::PathBuf;
use std::rc::Rc;
use std::sync::Arc;
use std::time::Duration;

use gpui::{
    App, Context, FocusHandle, Focusable, ImageSource, KeyDownEvent, MouseButton, MouseDownEvent,
    ObjectFit, RenderImage, Rgba, ScrollDelta, ScrollEvent, ScrollHandle, ScrollStrategy,
    SharedString, StyledImage, UniformListScrollHandle, Window, canvas, div, img, point,
    prelude::*, px, rgb, uniform_list,
};
use gpui_kit::component::scroll::ScrollableElement;
use pmm_media::cache::{ByteLru, CACHE_LIMIT_BYTES};
use pmm_media::loader::{LOADER_THREADS, Loader};
use pmm_media::release::{RELEASE_PER_FRAME, ReleaseQueue};
use pmm_media::thumb::decode_thumb;

#[cfg(test)]
mod poll_tests;

/// The five cell sizes, in pixels.
pub const LEVELS: [u32; 5] = [64, 96, 128, 192, 256];
const GAP: f32 = 4.0;
const PAD: f32 = 8.0;
/// The height of a section's title row.
const TITLE: f32 = 28.0;
/// How often finished decodes are taken in, while there are any to come.
const POLL: Duration = Duration::from_millis(8);
/// What a grid keeps while its screen is not the one shown: at the usual sizes several screenfuls, so coming back
/// shows the last one at once. (Each screen has a grid of its own, and each could else hold [`CACHE_LIMIT_BYTES`].)
const HIDDEN_BYTES: usize = 32 << 20;
/// Between the shares of images a hidden grid gives back; it draws no frames to do it in.
const RELEASE_EVERY: Duration = Duration::from_millis(16);

/// Where the thumbnail of item `id` is.
pub type ThumbPath = Arc<dyn Fn(u32) -> PathBuf + Send + Sync>;

/// A word drawn on a cell (e.g. whether the file has a face).
#[derive(Clone, Debug, PartialEq)]
pub struct Badge {
    pub text: SharedString,
    pub color: Rgba,
    /// the cell has a frame of the colour too
    pub framed: bool,
}

/// A titled part of the cells: those from `start` up to the next section's start, on rows of their own.
#[derive(Clone, Debug, PartialEq)]
pub struct Section {
    /// empty: no title row
    pub title: SharedString,
    pub start: usize,
    /// the title is one to choose by a click ([`GridEvent::TitleClicked`])
    pub mark: Option<Mark>,
}

impl Section {
    pub fn new(title: impl Into<SharedString>, start: usize) -> Self {
        Section {
            title: title.into(),
            start,
            mark: None,
        }
    }
}

/// How the title of a section to choose is drawn.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Mark {
    /// it is chosen
    pub on: bool,
    /// the keys are at it
    pub current: bool,
}

/// A row of a grid with sections: a title (the section's number, and no cells), or cells.
#[derive(Debug, Clone, PartialEq)]
struct Line {
    title: Option<usize>,
    cells: Range<usize>,
    top: f32,
    height: f32,
}

impl Line {
    fn bottom(&self) -> f32 {
        self.top + self.height
    }
}

/// The rows of `count` cells cut into `sections`, `cols` to a row, each row of cells `row` high.
fn lay_out(sections: &[Section], count: usize, cols: usize, row: f32) -> Vec<Line> {
    let mut out: Vec<Line> = Vec::new();
    let mut top = 0.0;
    let mut push = |title, cells, height| {
        out.push(Line {
            title,
            cells,
            top,
            height,
        });
        top += height;
    };
    for (n, s) in sections.iter().enumerate() {
        let end = sections.get(n + 1).map_or(count, |next| next.start);
        if !s.title.is_empty() {
            push(Some(n), s.start..s.start, TITLE);
        }
        let mut at = s.start;
        while at < end {
            let next = (at + cols).min(end);
            push(None, at..next, row);
            at = next;
        }
    }
    out
}

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
struct Key {
    id: u32,
    px: u32,
}

/// A decoded image and its size in bytes.
type Image = (Arc<RenderImage>, usize);

pub enum GridEvent {
    /// These items' thumbnails could not be read (not made yet, or broken); they are not looked for again
    /// until [`ThumbGrid::retry_missing`].
    Missing(Vec<u32>),
    /// The title of this section, one with a [`Mark`], was clicked.
    TitleClicked(usize),
}

impl gpui::EventEmitter<GridEvent> for ThumbGrid {}

pub struct ThumbGrid {
    count: usize,
    /// the ids of the cells; `None`: cell `i` is id `i`
    items: Option<Arc<Vec<u32>>>,
    badges: Vec<Option<Badge>>,
    /// empty: one grid without titles
    sections: Vec<Section>,
    /// the rows of `sections`, laid out again when the columns or the cell size change
    lines: Vec<Line>,
    /// the (columns, level) `lines` are for
    lines_for: Option<(usize, usize)>,
    /// where the sections are scrolled to
    area: ScrollHandle,
    /// the width the grid was last laid out at (`None` before the first frame: the window's is used)
    width: Rc<Cell<Option<f32>>>,
    number_keys: bool,
    /// the cells chosen (by click, `Ctrl`+click or [`ThumbGrid::select_all`]), and the last one clicked
    selected: BTreeSet<usize>,
    cursor: usize,
    /// the cursor is drawn (the keys move it)
    with_cursor: bool,
    level: usize,
    scroll: UniformListScrollHandle,
    loader: Loader<Key, Arc<RenderImage>>,
    cache: ByteLru<Key, Image>,
    release: ReleaseQueue<Key, Image>,
    /// Older copies of a key that came back while the key was still waiting to be released; they go
    /// with the next frame's share.
    release_extra: Vec<Arc<RenderImage>>,
    /// the items whose thumbnail could not be read
    missing: HashSet<u32>,
    frame_no: u64,
    cols: usize,
    visible_rows: Range<usize>,
    visible_loaded: (usize, usize),
    pending_scroll_item: Option<usize>,
    /// gives images back while the grid is hidden
    _letting_go: gpui::Task<()>,
    focus: FocusHandle,
    /// takes finished decodes in; `None` while none is to come, so a grid at rest (each screen has one, shown or
    /// not) does not wake the window up 60 times a second
    poll: Option<gpui::Task<()>>,
}

impl ThumbGrid {
    /// A grid of `count` items whose thumbnails are at `path(id)`.
    pub fn new(count: usize, path: ThumbPath, cx: &mut Context<Self>) -> Self {
        let loader = Loader::new(LOADER_THREADS, move |k: &Key| {
            let (frame, bytes) = decode_thumb(&path(k.id), k.px)?;
            Some((Arc::new(RenderImage::new(vec![frame])), bytes))
        });
        Self {
            count,
            items: None,
            badges: Vec::new(),
            sections: Vec::new(),
            lines: Vec::new(),
            lines_for: None,
            area: ScrollHandle::new(),
            width: Rc::new(Cell::new(None)),
            number_keys: true,
            selected: BTreeSet::new(),
            cursor: 0,
            with_cursor: false,
            level: 2,
            scroll: UniformListScrollHandle::new(),
            loader,
            cache: ByteLru::new(CACHE_LIMIT_BYTES),
            release: ReleaseQueue::new(),
            release_extra: Vec::new(),
            missing: HashSet::new(),
            frame_no: 0,
            cols: 1,
            visible_rows: 0..0,
            visible_loaded: (0, 0),
            pending_scroll_item: None,
            _letting_go: gpui::Task::ready(()),
            focus: cx.focus_handle(),
            poll: None,
        }
    }

    /// Takes finished decodes in from now on, until the last one asked for is there.
    fn poll_while_loading(&mut self, cx: &mut Context<Self>) {
        if self.poll.is_some() {
            return;
        }
        self.poll = Some(cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor().timer(POLL).await;
                let more = this.update(cx, |g, cx| {
                    if g.take_finished(cx) {
                        cx.notify();
                    }
                    let more = g.loader.busy();
                    if !more {
                        g.poll = None;
                    }
                    more
                });
                if !matches!(more, Ok(true)) {
                    break;
                }
            }
        }));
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
        self.pending_scroll_item = Some(self.row_cells(self.visible_rows.start).start);
        self.level = level;
        cx.notify();
    }

    /// How many rows there are, the titles among them.
    pub fn total_rows(&self) -> usize {
        if self.sections.is_empty() {
            self.count.div_ceil(self.cols)
        } else {
            self.lines.len()
        }
    }

    /// The cells of row `row` (none for a title).
    fn row_cells(&self, row: usize) -> Range<usize> {
        if self.sections.is_empty() {
            let end = |r: usize| (r * self.cols).min(self.count);
            end(row)..end(row + 1)
        } else {
            self.lines.get(row).map_or(0..0, |l| l.cells.clone())
        }
    }

    /// The row cell `i` is in.
    fn row_of(&self, i: usize) -> usize {
        if self.sections.is_empty() {
            i / self.cols.max(1)
        } else {
            // a title has the number of the cell after it, so the last such row is the one with the cell
            self.lines
                .partition_point(|l| l.cells.start <= i)
                .saturating_sub(1)
        }
    }

    /// Scrolls row `row` into view.
    fn scroll_to_row(&self, row: usize, strategy: ScrollStrategy) {
        if self.sections.is_empty() {
            self.scroll.scroll_to_item(row, strategy);
            return;
        }
        let Some(line) = self.lines.get(row) else {
            return;
        };
        // a section's first cells come with its title
        let top = match row.checked_sub(1).map(|r| &self.lines[r]) {
            Some(above) if above.title.is_some() => above.top,
            _ => line.top,
        };
        let view = f32::from(self.area.bounds().size.height);
        let now = -f32::from(self.area.offset().y);
        let lowest = line.bottom() - view;
        let to = match strategy {
            ScrollStrategy::Top => top,
            ScrollStrategy::Bottom => lowest,
            _ => now.max(lowest).min(top),
        };
        self.area.set_offset(point(px(0.), px(-to.max(0.))));
    }

    /// The rows drawn in the last frame.
    pub fn visible_rows(&self) -> Range<usize> {
        self.visible_rows.clone()
    }

    /// Of the cells drawn in the last frame: how many had their image, and how many there were.
    pub fn visible_loaded(&self) -> (usize, usize) {
        self.visible_loaded
    }

    /// How many images wait to be released from the GPU.
    pub fn waiting_release(&self) -> usize {
        self.release.len() + self.release_extra.len()
    }

    /// Moves finished decodes into the cache. Returns true if anything changed.
    fn take_finished(&mut self, cx: &mut Context<Self>) -> bool {
        let mut changed = false;
        let mut missing = Vec::new();
        for done in self.loader.finished() {
            if let Some((image, bytes)) = done.value {
                self.missing.remove(&done.key.id);
                if let Some((old, _)) =
                    self.cache
                        .insert(done.key, (image, bytes), bytes, self.frame_no)
                {
                    self.release_extra.push(old);
                }
                changed = true;
            } else if self.missing.insert(done.key.id) {
                missing.push(done.key.id);
            }
        }
        if !missing.is_empty() {
            cx.emit(GridEvent::Missing(missing));
        }
        for (key, image) in self.cache.evict(self.frame_no) {
            if let Some((old, _)) = self.release.push(key, image) {
                self.release_extra.push(old);
            }
            changed = true;
        }
        changed
    }

    /// The screen of this grid is no longer the one shown: loads nothing more, and gives the memory of all but the
    /// images drawn last back, a frame's share at a time.
    pub fn let_go(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.loader.set_wanted([]);
        for (key, image) in self.cache.shrink(HIDDEN_BYTES) {
            if let Some((old, _)) = self.release.push(key, image) {
                self.release_extra.push(old);
            }
        }
        if self.waiting_release() == 0 {
            return;
        }
        self._letting_go = cx.spawn_in(window, async move |this, cx| {
            while let Ok(true) = this.update_in(cx, |g, window, _| {
                g.release_some(window);
                g.waiting_release() > 0
            }) {
                cx.background_executor().timer(RELEASE_EVERY).await;
            }
        });
    }

    /// The size of the images kept, in bytes.
    pub fn kept_bytes(&self) -> usize {
        self.cache.bytes()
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

    /// Shows `items` (the ids the thumbnail paths are asked for) instead, with a badge per cell, from the top.
    /// Images already decoded for an id are kept.
    pub fn set_items(
        &mut self,
        items: Vec<u32>,
        badges: Vec<Option<Badge>>,
        cx: &mut Context<Self>,
    ) {
        self.count = items.len();
        self.items = Some(Arc::new(items));
        self.badges = badges;
        self.sections.clear();
        self.lines.clear();
        self.lines_for = None;
        self.visible_rows = 0..0;
        self.selected.clear();
        self.cursor = 0;
        self.scroll.scroll_to_item(0, ScrollStrategy::Top);
        self.area.set_offset(point(px(0.), px(0.)));
        cx.notify();
    }

    /// [`ThumbGrid::set_items`], cut into `sections`: the first starts at 0, and each after the one before.
    pub fn set_sections(
        &mut self,
        items: Vec<u32>,
        badges: Vec<Option<Badge>>,
        sections: Vec<Section>,
        cx: &mut Context<Self>,
    ) {
        self.set_items(items, badges, cx);
        self.sections = sections;
    }

    /// [`ThumbGrid::set_sections`] for the same files read again: the place, the cell size and the chosen files
    /// that are still there stay.
    pub fn replace_sections(
        &mut self,
        items: Vec<u32>,
        badges: Vec<Option<Badge>>,
        sections: Vec<Section>,
        cx: &mut Context<Self>,
    ) {
        let chosen: HashSet<u32> = self.selected_items().into_iter().collect();
        let (cursor, place) = (self.item(self.cursor), self.area.offset());
        self.set_sections(items, badges, sections, cx);
        self.selected = (0..self.count)
            .filter(|&i| self.item(i).is_some_and(|id| chosen.contains(&id)))
            .collect();
        self.cursor = (0..self.count)
            .find(|&i| self.item(i) == cursor)
            .unwrap_or(0);
        self.area.set_offset(place);
    }

    /// Changes the titles of the sections and their marks; the sections stay where they are.
    pub fn retitle(&mut self, titles: Vec<(SharedString, Mark)>, cx: &mut Context<Self>) {
        for (s, (title, mark)) in self.sections.iter_mut().zip(titles) {
            s.title = title;
            s.mark = Some(mark);
        }
        cx.notify();
    }

    /// The rows drawn in the last frame of a grid with sections, as (title, ids).
    pub fn shown_rows(&self) -> Vec<(Option<SharedString>, Vec<u32>)> {
        self.visible_rows
            .clone()
            .filter_map(|r| self.lines.get(r))
            .map(|l| {
                let title = l.title.map(|n| self.sections[n].title.clone());
                let ids = l.cells.clone().filter_map(|i| self.item(i)).collect();
                (title, ids)
            })
            .collect()
    }

    /// The id of cell `i`.
    pub fn item(&self, i: usize) -> Option<u32> {
        if i >= self.count {
            return None;
        }
        Some(self.items.as_ref().map_or(i as u32, |v| v[i]))
    }

    /// The ids of the chosen cells, in order.
    pub fn selected_items(&self) -> Vec<u32> {
        self.selected.iter().filter_map(|i| self.item(*i)).collect()
    }

    /// Chooses every cell, or none when all are chosen already.
    pub fn select_all(&mut self, cx: &mut Context<Self>) {
        if self.count > 0 && self.selected.len() == self.count {
            self.selected.clear();
        } else {
            self.selected = (0..self.count).collect();
        }
        cx.notify();
    }

    /// Chooses the cells `which` says, and no others.
    pub fn choose(&mut self, which: impl Fn(usize) -> bool, cx: &mut Context<Self>) {
        self.selected = (0..self.count).filter(|&i| which(i)).collect();
        cx.notify();
    }

    /// A click on cell `i`: it alone is chosen, or with `toggle` (`Ctrl`) it is added or taken out.
    pub fn click(&mut self, i: usize, toggle: bool, cx: &mut Context<Self>) {
        if i >= self.count {
            return;
        }
        if toggle {
            if !self.selected.remove(&i) {
                self.selected.insert(i);
            }
        } else {
            self.selected = BTreeSet::from([i]);
        }
        self.cursor = i;
        cx.notify();
    }

    /// The cell clicked last (the one `Space` shows large).
    pub fn cursor(&self) -> usize {
        self.cursor
    }

    /// Makes cell `i` the cursor and scrolls to it.
    pub fn set_cursor(&mut self, i: usize, cx: &mut Context<Self>) {
        if i < self.count {
            self.cursor = i;
            self.scroll_to_row(self.row_of(i), ScrollStrategy::Nearest);
            cx.notify();
        }
    }

    /// Draws the cursor, or not.
    pub fn show_cursor(&mut self, on: bool, cx: &mut Context<Self>) {
        self.with_cursor = on;
        cx.notify();
    }

    /// Moves the cursor by `rows` and `cells`, staying inside. (Of a grid without sections.)
    pub fn step_cursor(&mut self, rows: isize, cells: isize, cx: &mut Context<Self>) {
        let by = rows * self.cols as isize + cells;
        let to = self.cursor.saturating_add_signed(by);
        if rows != 0 && (to >= self.count || self.cursor as isize + by < 0) {
            return; // no such row
        }
        self.set_cursor(to.min(self.count.saturating_sub(1)), cx);
    }

    /// Whether cell `i` is chosen.
    pub fn is_selected(&self, i: usize) -> bool {
        self.selected.contains(&i)
    }

    /// Looks again for the thumbnails not found (they may have been made since).
    pub fn retry_missing(&mut self, cx: &mut Context<Self>) {
        self.missing.clear();
        cx.notify();
    }

    /// Whether `1`…`5` choose the cell size (off where the screen uses them).
    pub fn set_number_keys(&mut self, on: bool) {
        self.number_keys = on;
    }

    /// The ids shown, in order.
    pub fn items(&self) -> Vec<u32> {
        match &self.items {
            Some(items) => items.as_ref().clone(),
            None => (0..self.count as u32).collect(),
        }
    }

    fn render_rows(
        &mut self,
        range: Range<usize>,
        cx: &mut Context<Self>,
    ) -> Vec<gpui::AnyElement> {
        let cell = LEVELS[self.level] as f32;
        let px_key = LEVELS[self.level];
        let frame = self.frame_no;
        self.visible_rows = range.clone();
        let screen = range.len().max(1);
        let items = self.items.clone();

        // Wanted: what is on screen, then two screens below and one above.
        let keys_in = |rows: Range<usize>| {
            rows.flat_map(|row| self.row_cells(row))
                .map(|i| {
                    let id = items.as_ref().map_or(i as u32, |v| v[i]);
                    (i, Key { id, px: px_key })
                })
                .collect::<Vec<(usize, Key)>>()
        };
        let below = range.end..(range.end + screen * 2).min(self.total_rows());
        let above = range.start.saturating_sub(screen)..range.start;
        let near = [keys_in(range.clone()), keys_in(below), keys_in(above)].concat();
        let drawn: Vec<(usize, Vec<(usize, Key)>)> =
            range.map(|row| (row, keys_in(row..row + 1))).collect();
        let mut wanted = Vec::new();
        let mut reclaimed = false;
        for (_, key) in near {
            if self.cache.contains(&key) || self.missing.contains(&key.id) {
                continue;
            }
            // Still waiting to be released: take it back instead of decoding it again.
            if let Some((image, bytes)) = self.release.reclaim(&key) {
                self.cache.insert(key, (image, bytes), bytes, frame);
                reclaimed = true;
                continue;
            }
            wanted.push(key);
        }
        self.loader.set_wanted(wanted);
        // one taken back can put the cache over its limit, which is looked at there too
        if reclaimed || self.loader.busy() {
            self.poll_while_loading(cx);
        }

        let (mut loaded, mut shown) = (0, 0);
        let mut rows = Vec::with_capacity(drawn.len());
        for (row, cells) in drawn {
            if let Some(n) = self.lines.get(row).and_then(|l| l.title) {
                rows.push(self.title_row(n, cx));
                continue;
            }
            let mut row_el = div()
                .flex()
                .flex_row()
                .flex_none()
                .gap(px(GAP))
                .h(px(cell + GAP));
            for (i, key) in cells {
                shown += 1;
                let mut cell_el = div()
                    .relative()
                    .size(px(cell))
                    .bg(crate::theme::line())
                    .cursor_pointer()
                    .hover(|h| h.bg(rgb(0x555555)))
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(move |g, ev: &MouseDownEvent, _, cx| {
                            g.click(i, ev.modifiers.control, cx);
                        }),
                    );
                if self.selected.contains(&i) {
                    cell_el = cell_el.border_2().border_color(crate::theme::accent());
                } else if let Some(Some(b)) = self.badges.get(i)
                    && b.framed
                {
                    cell_el = cell_el.border_2().border_color(b.color);
                }
                if let Some((image, _)) = self.cache.get(&key, frame) {
                    loaded += 1;
                    cell_el = cell_el.child(
                        img(ImageSource::Render(image.clone()))
                            .size_full()
                            // else a portrait one is laid out by its own shape, higher than the cell
                            .aspect_square()
                            .object_fit(ObjectFit::Contain),
                    );
                }
                if let Some(Some(b)) = self.badges.get(i) {
                    cell_el = cell_el.child(
                        div()
                            .absolute()
                            .left_0()
                            .bottom_0()
                            .px_1()
                            .bg(rgb(0x000000))
                            .opacity(0.8)
                            .text_xs()
                            .text_color(b.color)
                            .child(b.text.clone()),
                    );
                }
                if self.with_cursor && self.cursor == i {
                    // inside the frame of a chosen cell, so both are seen
                    cell_el = cell_el.child(
                        div()
                            .absolute()
                            .inset_0()
                            .border_2()
                            .border_color(crate::theme::text()),
                    );
                }
                row_el = row_el.child(cell_el);
            }
            rows.push(row_el.into_any_element());
        }
        self.visible_loaded = (loaded, shown);
        rows
    }

    fn title_row(&self, n: usize, cx: &mut Context<Self>) -> gpui::AnyElement {
        let s = &self.sections[n];
        let end = self.sections.get(n + 1).map_or(self.count, |s| s.start);
        div()
            .id(("title", n))
            .flex_none()
            .h(px(TITLE))
            .flex()
            .flex_row()
            .items_center()
            .gap_2()
            .text_sm()
            .when_some(s.mark, |d, mark| {
                d.px_1()
                    .cursor_pointer()
                    .map(|d| {
                        if mark.current {
                            d.bg(crate::theme::selected())
                        } else {
                            d.hover(|h| h.bg(crate::theme::line()))
                        }
                    })
                    .on_click(cx.listener(move |_, _, _, cx| cx.emit(GridEvent::TitleClicked(n))))
                    .child(crate::theme::check_mark(mark.on, true))
            })
            .child(div().min_w_0().truncate().child(s.title.clone()))
            .child(
                div()
                    .flex_none()
                    .text_xs()
                    .text_color(crate::theme::dim())
                    .child(format!("{} 件", end - s.start)),
            )
            .into_any_element()
    }

    /// The rows in view of a grid with sections, in a box as high as all of them.
    fn section_rows(&mut self, window: &Window, cx: &mut Context<Self>) -> gpui::AnyElement {
        let height = self.lines.last().map_or(0.0, Line::bottom);
        let mut view = f32::from(self.area.bounds().size.height);
        if view <= 0.0 {
            // not laid out yet
            view = f32::from(window.viewport_size().height);
        }
        let top = (-f32::from(self.area.offset().y))
            .min(height - view)
            .max(0.0);
        let first = self.lines.partition_point(|l| l.bottom() <= top);
        let end = self.lines.partition_point(|l| l.top < top + view);
        let above = self.lines.get(first).map_or(0.0, |l| l.top);
        let rows = self.render_rows(first..end.max(first), cx);
        div()
            .id("sections")
            .size_full()
            .overflow_y_scroll()
            .track_scroll(&self.area)
            .child(
                div()
                    .h(px(height))
                    .flex()
                    .flex_col()
                    .child(div().flex_none().h(px(above)))
                    .children(rows),
            )
            .into_any_element()
    }

    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        match (k.modifiers.control, k.key.as_str()) {
            (true, "=" | "+" | "up") => self.set_level(self.level + 1, cx),
            (true, "-" | "down") => self.set_level(self.level.saturating_sub(1), cx),
            (false, "1" | "2" | "3" | "4" | "5") if self.number_keys => {
                let n: usize = k.key.parse().unwrap_or(1);
                self.set_level(n - 1, cx);
            }
            (false, "home") => {
                self.scroll_to_row(0, ScrollStrategy::Top);
                cx.notify();
            }
            (false, "end") => {
                self.scroll_to_row(self.total_rows().saturating_sub(1), ScrollStrategy::Bottom);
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
        let laid_out = self
            .width
            .get()
            .unwrap_or_else(|| f32::from(window.viewport_size().width));
        let width = laid_out - PAD * 2.0 - crate::theme::SCROLLBAR;
        self.cols = ((width + GAP) / (cell + GAP)).floor().max(1.0) as usize;
        let measured = self.width.clone();
        let entity = cx.entity().downgrade();
        let measure = canvas(
            move |bounds, _, cx| {
                let w = f32::from(bounds.size.width);
                if measured.get() != Some(w) {
                    measured.set(Some(w));
                    // lay the columns out again for the real width
                    let _ = entity.update(cx, |_, cx| cx.notify());
                }
            },
            |_, _, _, _| {},
        )
        .absolute()
        .size_full();
        let laid = (self.cols, self.level);
        if !self.sections.is_empty() && self.lines_for != Some(laid) {
            self.lines = lay_out(&self.sections, self.count, self.cols, cell + GAP);
            self.lines_for = Some(laid);
        }
        if let Some(item) = self.pending_scroll_item.take() {
            self.scroll_to_row(self.row_of(item), ScrollStrategy::Top);
        }
        let rows = if self.sections.is_empty() {
            uniform_list(
                "thumbs",
                self.total_rows(),
                cx.processor(|this, range: Range<usize>, _, cx| this.render_rows(range, cx)),
            )
            .track_scroll(&self.scroll)
            .size_full()
            .into_any_element()
        } else {
            self.section_rows(window, cx)
        };
        if self.waiting_release() > 0 {
            window.request_animation_frame();
        }
        div()
            .id("thumb-grid")
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .on_scroll(cx.listener(Self::on_wheel))
            .relative()
            .size_full()
            .p(px(PAD))
            .bg(crate::theme::bg())
            .child(measure)
            .child(rows)
            .map(|d| {
                if self.sections.is_empty() {
                    d.vertical_scrollbar(&self.scroll)
                } else {
                    d.vertical_scrollbar(&self.area)
                }
            })
    }
}

#[cfg(test)]
mod tests {
    use gpui::TestApp;
    use pmm_media::thumb::Frame;

    use super::*;

    /// A grid with `n` images in its cache that say they are 256 KB each, the later ones drawn later.
    fn grid_with(app: &mut TestApp, n: u32) -> gpui::TestAppWindow<ThumbGrid> {
        app.update(crate::theme::init);
        let mut win = app.open_window(|_, cx| {
            ThumbGrid::new(0, Arc::new(|_| PathBuf::from("no-such-file.jpg")), cx)
        });
        win.update(|g, _, _| {
            for id in 0..n {
                let image = Arc::new(RenderImage::new(vec![Frame::new(image::RgbaImage::new(
                    1, 1,
                ))]));
                let bytes = 256 << 10;
                g.cache
                    .insert(Key { id, px: 256 }, (image, bytes), bytes, u64::from(id));
            }
        });
        win
    }

    #[test]
    fn a_hidden_grid_gives_its_images_back_a_share_at_a_time_and_keeps_the_last_drawn() {
        let mut app = TestApp::new();
        let mut win = grid_with(&mut app, 1000);
        win.update(|g, window, cx| g.let_go(window, cx));
        win.read(|g, _| {
            assert_eq!(g.kept_bytes(), HIDDEN_BYTES);
            assert!(g.cache.contains(&Key { id: 999, px: 256 }));
            assert!(!g.cache.contains(&Key { id: 0, px: 256 }));
        });
        let mut waiting = win.read(|g, _| g.waiting_release());
        assert!(waiting > 0);
        for _ in 0..20 {
            app.advance_clock(RELEASE_EVERY);
            app.run_until_parked();
            let now = win.read(|g, _| g.waiting_release());
            assert!(waiting - now <= RELEASE_PER_FRAME, "{waiting} -> {now}");
            waiting = now;
        }
        assert_eq!(waiting, 0);
    }
}

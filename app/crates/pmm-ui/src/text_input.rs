//! A single-line text input with IME support (M1 plan, A2), from M0's `spikes/m0-gpui/src/input.rs` (in git history),
//! which was adapted from GPUI's `examples/input.rs`.
//!
//! - The caret moves and deletes by grapheme cluster, so a letter with a combining mark or a ZWJ emoji
//!   sequence is one character.
//! - `Enter` / `Escape` emit [`InputEvent::Submit`] / [`InputEvent::Cancel`]; both are ignored while the
//!   IME is composing (marked text), since the IME uses them itself.
//! - With a validator (see [`TextInput::for_name`]), `Enter` on a refused text keeps the input open and
//!   shows why, instead of submitting.
//! - The IME candidate window fix (M0 results 7.1): every change to the text, the selection or the
//!   composing text calls `window.invalidate_character_coordinates()`, and position queries are answered
//!   from the last painted layout (clamped to it) rather than with "no position", which would leave the
//!   candidate window in a corner of the screen.

use std::ops::Range;

use gpui::{
    App, Bounds, ClipboardItem, Context, CursorStyle, ElementId, ElementInputHandler, Entity,
    EntityInputHandler, EventEmitter, FocusHandle, Focusable, GlobalElementId, KeyBinding,
    LayoutId, MouseButton, MouseDownEvent, MouseMoveEvent, MouseUpEvent, PaintQuad, Pixels, Point,
    ShapedLine, SharedString, Style, TextRun, UTF16Selection, UnderlineStyle, Window, actions, div,
    fill, point, prelude::*, px, relative, rgb, rgba, size,
};
use unicode_segmentation::UnicodeSegmentation;

use crate::theme;

actions!(
    text_input,
    [
        Backspace,
        Delete,
        Left,
        Right,
        SelectLeft,
        SelectRight,
        SelectAll,
        Home,
        End,
        Paste,
        Cut,
        Copy,
        Confirm,
        Cancel,
    ]
);

const CONTEXT: &str = "TextInput";

/// Binds the input's keys. Call once at start-up (and in each test app).
pub fn bind_keys(cx: &mut App) {
    cx.bind_keys([
        KeyBinding::new("backspace", Backspace, Some(CONTEXT)),
        KeyBinding::new("delete", Delete, Some(CONTEXT)),
        KeyBinding::new("left", Left, Some(CONTEXT)),
        KeyBinding::new("right", Right, Some(CONTEXT)),
        KeyBinding::new("shift-left", SelectLeft, Some(CONTEXT)),
        KeyBinding::new("shift-right", SelectRight, Some(CONTEXT)),
        KeyBinding::new("ctrl-a", SelectAll, Some(CONTEXT)),
        KeyBinding::new("ctrl-v", Paste, Some(CONTEXT)),
        KeyBinding::new("ctrl-c", Copy, Some(CONTEXT)),
        KeyBinding::new("ctrl-x", Cut, Some(CONTEXT)),
        KeyBinding::new("home", Home, Some(CONTEXT)),
        KeyBinding::new("end", End, Some(CONTEXT)),
        KeyBinding::new("enter", Confirm, Some(CONTEXT)),
        KeyBinding::new("escape", Cancel, Some(CONTEXT)),
    ]);
}

/// What the input tells its owner.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum InputEvent {
    /// `Enter` on an accepted text.
    Submit(String),
    /// `Escape`.
    Cancel,
}

/// Checks the text on `Enter`; `Err` holds the message shown under the input.
pub type Validator = fn(&str) -> Result<(), String>;

/// The input's state after each change, for tools that check what the IME did without looking at the
/// screen (M1 plan, A7: `t4-ime.ps1`). Offsets are in UTF-16 units, as the IME sees them.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InputTrace<'a> {
    /// `insert`, `mark`, `commit`, `unmark`, `submit`, `cancel`, `rejected`, `enter_ignored` or
    /// `escape_ignored`.
    pub event: &'static str,
    pub text: &'a str,
    /// The composing text, if any.
    pub marked: Option<&'a str>,
    pub cursor16: usize,
    pub selected16: Range<usize>,
}

type TraceFn = Box<dyn Fn(&InputTrace<'_>)>;

pub struct TextInput {
    focus_handle: FocusHandle,
    content: SharedString,
    selected_range: Range<usize>,
    selection_reversed: bool,
    marked_range: Option<Range<usize>>,
    last_layout: Option<ShapedLine>,
    last_bounds: Option<Bounds<Pixels>>,
    is_selecting: bool,
    validator: Option<Validator>,
    error: Option<SharedString>,
    trace: Option<TraceFn>,
    /// drawn with the focus frame last time
    framed: bool,
}

impl EventEmitter<InputEvent> for TextInput {}

impl TextInput {
    /// An input holding `text`, all of it selected (like Explorer's F2), so typing replaces it.
    pub fn new(text: &str, cx: &mut Context<Self>) -> Self {
        Self {
            focus_handle: cx.focus_handle(),
            content: text.to_string().into(),
            selected_range: 0..text.len(),
            selection_reversed: false,
            marked_range: None,
            last_layout: None,
            last_bounds: None,
            is_selecting: false,
            validator: None,
            error: None,
            trace: None,
            framed: false,
        }
    }

    /// Whether the last drawing showed the focus frame.
    pub fn framed(&self) -> bool {
        self.framed
    }

    /// An input for a file or folder name: `Enter` is refused for names Windows does not accept
    /// (`pmm_core::naming::check_name`).
    pub fn for_name(text: &str, cx: &mut Context<Self>) -> Self {
        Self::new(text, cx)
            .with_validator(|s| pmm_core::naming::check_name(s).map_err(|e| e.to_string()))
    }

    pub fn with_validator(mut self, validator: Validator) -> Self {
        self.validator = Some(validator);
        self
    }

    /// Calls `f` after every change (see [`InputTrace`]).
    pub fn set_trace(&mut self, f: impl Fn(&InputTrace<'_>) + 'static) {
        self.trace = Some(Box::new(f));
    }

    pub fn text(&self) -> &str {
        &self.content
    }

    /// Replaces the whole text (not while composing), with the cursor at the end.
    pub fn set_text(&mut self, text: &str, cx: &mut Context<Self>) {
        if self.is_composing() {
            return;
        }
        self.content = text.to_string().into();
        self.selected_range = text.len()..text.len();
        self.selection_reversed = false;
        self.error = None;
        cx.notify();
    }

    /// Why the last `Enter` was refused; cleared by the next edit.
    pub fn error(&self) -> Option<&str> {
        self.error.as_deref()
    }

    pub fn is_composing(&self) -> bool {
        self.marked_range.is_some()
    }

    fn emit_trace(&self, event: &'static str) {
        if let Some(trace) = &self.trace {
            trace(&InputTrace {
                event,
                text: &self.content,
                marked: self.marked_range.as_ref().map(|r| &self.content[r.clone()]),
                cursor16: offset_to_utf16(&self.content, self.cursor_offset()),
                selected16: self.range_to_utf16(&self.selected_range),
            });
        }
    }

    fn confirm(&mut self, _: &Confirm, _: &mut Window, cx: &mut Context<Self>) {
        if self.is_composing() {
            // The IME should swallow Enter while composing; ignore it if it ever reaches us.
            self.emit_trace("enter_ignored");
            return;
        }
        if let Some(Err(message)) = self.validator.map(|v| v(&self.content)) {
            self.error = Some(message.into());
            self.emit_trace("rejected");
            cx.notify();
            return;
        }
        self.emit_trace("submit");
        cx.emit(InputEvent::Submit(self.content.to_string()));
    }

    fn cancel(&mut self, _: &Cancel, _: &mut Window, cx: &mut Context<Self>) {
        if self.is_composing() {
            self.emit_trace("escape_ignored");
            return;
        }
        self.emit_trace("cancel");
        cx.emit(InputEvent::Cancel);
    }

    fn left(&mut self, _: &Left, window: &mut Window, cx: &mut Context<Self>) {
        if self.selected_range.is_empty() {
            self.move_to(
                previous_boundary(&self.content, self.cursor_offset()),
                window,
                cx,
            );
        } else {
            self.move_to(self.selected_range.start, window, cx)
        }
    }

    fn right(&mut self, _: &Right, window: &mut Window, cx: &mut Context<Self>) {
        if self.selected_range.is_empty() {
            self.move_to(
                next_boundary(&self.content, self.selected_range.end),
                window,
                cx,
            );
        } else {
            self.move_to(self.selected_range.end, window, cx)
        }
    }

    fn select_left(&mut self, _: &SelectLeft, window: &mut Window, cx: &mut Context<Self>) {
        self.select_to(
            previous_boundary(&self.content, self.cursor_offset()),
            window,
            cx,
        );
    }

    fn select_right(&mut self, _: &SelectRight, window: &mut Window, cx: &mut Context<Self>) {
        self.select_to(
            next_boundary(&self.content, self.cursor_offset()),
            window,
            cx,
        );
    }

    fn select_all(&mut self, _: &SelectAll, window: &mut Window, cx: &mut Context<Self>) {
        self.move_to(0, window, cx);
        self.select_to(self.content.len(), window, cx)
    }

    fn home(&mut self, _: &Home, window: &mut Window, cx: &mut Context<Self>) {
        self.move_to(0, window, cx);
    }

    fn end(&mut self, _: &End, window: &mut Window, cx: &mut Context<Self>) {
        self.move_to(self.content.len(), window, cx);
    }

    fn backspace(&mut self, _: &Backspace, window: &mut Window, cx: &mut Context<Self>) {
        if self.selected_range.is_empty() {
            let prev = previous_boundary(&self.content, self.cursor_offset());
            if self.cursor_offset() == prev {
                return;
            }
            self.select_to(prev, window, cx)
        }
        self.replace_text_in_range(None, "", window, cx)
    }

    fn delete(&mut self, _: &Delete, window: &mut Window, cx: &mut Context<Self>) {
        if self.selected_range.is_empty() {
            let next = next_boundary(&self.content, self.cursor_offset());
            if self.cursor_offset() == next {
                return;
            }
            self.select_to(next, window, cx)
        }
        self.replace_text_in_range(None, "", window, cx)
    }

    fn on_mouse_down(
        &mut self,
        event: &MouseDownEvent,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        self.is_selecting = true;
        if event.modifiers.shift {
            self.select_to(self.index_for_mouse_position(event.position), window, cx);
        } else {
            self.move_to(self.index_for_mouse_position(event.position), window, cx)
        }
    }

    fn on_mouse_up(&mut self, _: &MouseUpEvent, _window: &mut Window, _: &mut Context<Self>) {
        self.is_selecting = false;
    }

    fn on_mouse_move(
        &mut self,
        event: &MouseMoveEvent,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.is_selecting {
            self.select_to(self.index_for_mouse_position(event.position), window, cx);
        }
    }

    fn paste(&mut self, _: &Paste, window: &mut Window, cx: &mut Context<Self>) {
        if let Some(text) = cx.read_from_clipboard().and_then(|item| item.text()) {
            self.replace_text_in_range(None, &text.replace(['\r', '\n'], " "), window, cx);
        }
    }

    fn copy(&mut self, _: &Copy, _: &mut Window, cx: &mut Context<Self>) {
        if !self.selected_range.is_empty() {
            cx.write_to_clipboard(ClipboardItem::new_string(
                self.content[self.selected_range.clone()].to_string(),
            ));
        }
    }

    fn cut(&mut self, _: &Cut, window: &mut Window, cx: &mut Context<Self>) {
        if !self.selected_range.is_empty() {
            cx.write_to_clipboard(ClipboardItem::new_string(
                self.content[self.selected_range.clone()].to_string(),
            ));
            self.replace_text_in_range(None, "", window, cx)
        }
    }

    fn move_to(&mut self, offset: usize, window: &mut Window, cx: &mut Context<Self>) {
        self.selected_range = offset..offset;
        self.selection_reversed = false;
        self.selection_changed(window, cx);
    }

    fn select_to(&mut self, offset: usize, window: &mut Window, cx: &mut Context<Self>) {
        if self.selection_reversed {
            self.selected_range.start = offset
        } else {
            self.selected_range.end = offset
        };
        if self.selected_range.end < self.selected_range.start {
            self.selection_reversed = !self.selection_reversed;
            self.selected_range = self.selected_range.end..self.selected_range.start;
        }
        self.selection_changed(window, cx);
    }

    fn selection_changed(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        window.notify_text_selection_changed(&self.focus_handle);
        // The caret moved: let the IME ask again where to put its candidate window.
        window.invalidate_character_coordinates();
        cx.notify()
    }

    /// After any change to the text or the composing text.
    fn text_changed(&mut self, event: &'static str, window: &mut Window, cx: &mut Context<Self>) {
        self.error = None;
        self.emit_trace(event);
        window.notify_text_input_changed(&self.focus_handle);
        // Tell the IME where the caret is after the next frame, so its candidate window opens under
        // the text (not in a screen corner).
        window.invalidate_character_coordinates();
        cx.notify();
    }

    fn cursor_offset(&self) -> usize {
        if self.selection_reversed {
            self.selected_range.start
        } else {
            self.selected_range.end
        }
    }

    fn index_for_mouse_position(&self, position: Point<Pixels>) -> usize {
        if self.content.is_empty() {
            return 0;
        }
        let (Some(bounds), Some(line)) = (self.last_bounds.as_ref(), self.last_layout.as_ref())
        else {
            return 0;
        };
        if position.y < bounds.top() {
            return 0;
        }
        if position.y > bounds.bottom() {
            return self.content.len();
        }
        line.closest_index_for_x(position.x - bounds.left())
            .min(self.content.len())
    }

    fn range_to_utf16(&self, range: &Range<usize>) -> Range<usize> {
        offset_to_utf16(&self.content, range.start)..offset_to_utf16(&self.content, range.end)
    }

    fn range_from_utf16(&self, range_utf16: &Range<usize>) -> Range<usize> {
        offset_from_utf16(&self.content, range_utf16.start)
            ..offset_from_utf16(&self.content, range_utf16.end)
    }
}

/// UTF-16 offset → byte offset in `s` (past the end gives `s.len()`).
pub fn offset_from_utf16(s: &str, offset: usize) -> usize {
    let mut utf8_offset = 0;
    let mut utf16_count = 0;
    for ch in s.chars() {
        if utf16_count >= offset {
            break;
        }
        utf16_count += ch.len_utf16();
        utf8_offset += ch.len_utf8();
    }
    utf8_offset
}

/// Byte offset in `s` → UTF-16 offset.
pub fn offset_to_utf16(s: &str, offset: usize) -> usize {
    let mut utf16_offset = 0;
    let mut utf8_count = 0;
    for ch in s.chars() {
        if utf8_count >= offset {
            break;
        }
        utf8_count += ch.len_utf8();
        utf16_offset += ch.len_utf16();
    }
    utf16_offset
}

/// Start of the grapheme cluster before `offset` (so a base letter + combining mark, or a ZWJ emoji
/// sequence, moves and deletes as one character).
pub fn previous_boundary(s: &str, offset: usize) -> usize {
    s.grapheme_indices(true)
        .rev()
        .find_map(|(idx, _)| (idx < offset).then_some(idx))
        .unwrap_or(0)
}

/// Start of the grapheme cluster after the one at `offset`.
pub fn next_boundary(s: &str, offset: usize) -> usize {
    s.grapheme_indices(true)
        .find_map(|(idx, _)| (idx > offset).then_some(idx))
        .unwrap_or(s.len())
}

/// The box the IME should place its candidate window against: `range` (byte offsets into the current
/// text) measured on the last painted line. The IME asks while composing, before the new text is laid
/// out, so offsets past the painted text are clamped to its end.
fn range_bounds(line: &ShapedLine, bounds: Bounds<Pixels>, range: Range<usize>) -> Bounds<Pixels> {
    let len = line.text.len();
    let x = |i: usize| bounds.left() + line.x_for_index(i.min(len));
    Bounds::from_corners(
        point(x(range.start), bounds.top()),
        point(x(range.end), bounds.bottom()),
    )
}

impl EntityInputHandler for TextInput {
    fn text_for_range(
        &mut self,
        range_utf16: Range<usize>,
        actual_range: &mut Option<Range<usize>>,
        _window: &mut Window,
        _cx: &mut Context<Self>,
    ) -> Option<String> {
        let range = self.range_from_utf16(&range_utf16);
        actual_range.replace(self.range_to_utf16(&range));
        Some(self.content[range].to_string())
    }

    fn selected_text_range(
        &mut self,
        _ignore_disabled_input: bool,
        _window: &mut Window,
        _cx: &mut Context<Self>,
    ) -> Option<UTF16Selection> {
        Some(UTF16Selection {
            range: self.range_to_utf16(&self.selected_range),
            reversed: self.selection_reversed,
        })
    }

    fn set_selected_text_range(
        &mut self,
        range_utf16: Range<usize>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        self.selected_range = self.range_from_utf16(&range_utf16);
        self.selection_reversed = false;
        self.selection_changed(window, cx);
    }

    fn text_length_utf16(
        &mut self,
        _window: &mut Window,
        _cx: &mut Context<Self>,
    ) -> Option<usize> {
        Some(self.content.encode_utf16().count())
    }

    fn marked_text_range(
        &self,
        _window: &mut Window,
        _cx: &mut Context<Self>,
    ) -> Option<Range<usize>> {
        self.marked_range
            .as_ref()
            .map(|range| self.range_to_utf16(range))
    }

    fn unmark_text(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.marked_range = None;
        self.text_changed("unmark", window, cx);
    }

    fn replace_text_in_range(
        &mut self,
        range_utf16: Option<Range<usize>>,
        new_text: &str,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let range = range_utf16
            .as_ref()
            .map(|range_utf16| self.range_from_utf16(range_utf16))
            .or(self.marked_range.clone())
            .unwrap_or(self.selected_range.clone());
        // A single line: never let a pasted or committed newline in.
        let new_text = new_text.replace(['\r', '\n'], "");
        self.content =
            (self.content[0..range.start].to_owned() + &new_text + &self.content[range.end..])
                .into();
        self.selected_range = range.start + new_text.len()..range.start + new_text.len();
        self.selection_reversed = false;
        let was_marked = self.marked_range.take().is_some();
        self.text_changed(if was_marked { "commit" } else { "insert" }, window, cx);
    }

    fn replace_and_mark_text_in_range(
        &mut self,
        range_utf16: Option<Range<usize>>,
        new_text: &str,
        new_selected_range_utf16: Option<Range<usize>>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let range = range_utf16
            .as_ref()
            .map(|range_utf16| self.range_from_utf16(range_utf16))
            .or(self.marked_range.clone())
            .unwrap_or(self.selected_range.clone());
        let new_text = new_text.replace(['\r', '\n'], "");
        self.content =
            (self.content[0..range.start].to_owned() + &new_text + &self.content[range.end..])
                .into();
        self.marked_range =
            (!new_text.is_empty()).then(|| range.start..range.start + new_text.len());
        let insertion_start_utf16 = offset_to_utf16(&self.content, range.start);
        let inserted_length_utf16 = new_text.encode_utf16().count();
        self.selected_range = new_selected_range_utf16
            .map(|selected| {
                self.range_from_utf16(
                    &(insertion_start_utf16 + selected.start.min(inserted_length_utf16)
                        ..insertion_start_utf16 + selected.end.min(inserted_length_utf16)),
                )
            })
            .unwrap_or_else(|| range.start + new_text.len()..range.start + new_text.len());
        self.selection_reversed = false;
        self.text_changed("mark", window, cx);
    }

    fn bounds_for_range(
        &mut self,
        range_utf16: Range<usize>,
        bounds: Bounds<Pixels>,
        _window: &mut Window,
        _cx: &mut Context<Self>,
    ) -> Option<Bounds<Pixels>> {
        // Answer from the previous layout even when the text has changed since: "no position" leaves
        // the candidate window in a corner of the screen (M0 results 7.1).
        let line = self.last_layout.as_ref()?;
        Some(range_bounds(
            line,
            bounds,
            self.range_from_utf16(&range_utf16),
        ))
    }

    fn character_index_for_point(
        &mut self,
        point: Point<Pixels>,
        _window: &mut Window,
        _cx: &mut Context<Self>,
    ) -> Option<usize> {
        let line_point = self.last_bounds?.localize(&point)?;
        let last_layout = self.last_layout.as_ref()?;
        if last_layout.text != self.content {
            return None;
        }
        let utf8_index = last_layout.closest_index_for_x(line_point.x);
        Some(offset_to_utf16(&self.content, utf8_index))
    }
}

struct TextElement {
    input: Entity<TextInput>,
}

struct PrepaintState {
    line: Option<ShapedLine>,
    cursor: Option<PaintQuad>,
    selection: Option<PaintQuad>,
}

impl Element for TextElement {
    type RequestLayoutState = ();
    type PrepaintState = PrepaintState;

    fn id(&self) -> Option<ElementId> {
        None
    }

    fn source_location(&self) -> Option<&'static core::panic::Location<'static>> {
        None
    }

    fn request_layout(
        &mut self,
        _id: Option<&GlobalElementId>,
        _inspector_id: Option<&gpui::InspectorElementId>,
        window: &mut Window,
        cx: &mut App,
    ) -> (LayoutId, Self::RequestLayoutState) {
        let mut style = Style::default();
        style.size.width = relative(1.).into();
        style.size.height = window.line_height().into();
        (window.request_layout(style, [], cx), ())
    }

    fn prepaint(
        &mut self,
        _id: Option<&GlobalElementId>,
        _inspector_id: Option<&gpui::InspectorElementId>,
        bounds: Bounds<Pixels>,
        _request_layout: &mut Self::RequestLayoutState,
        window: &mut Window,
        cx: &mut App,
    ) -> Self::PrepaintState {
        let input = self.input.read(cx);
        let content = input.content.clone();
        let selected_range = input.selected_range.clone();
        let cursor = input.cursor_offset();
        let style = window.text_style();

        let run = TextRun {
            len: content.len(),
            font: style.font(),
            color: style.color,
            background_color: None,
            underline: None,
            strikethrough: None,
        };
        let runs = if let Some(marked_range) = input.marked_range.as_ref() {
            vec![
                TextRun {
                    len: marked_range.start,
                    ..run.clone()
                },
                TextRun {
                    len: marked_range.end - marked_range.start,
                    underline: Some(UnderlineStyle {
                        color: Some(run.color),
                        thickness: px(1.0),
                        wavy: false,
                    }),
                    ..run.clone()
                },
                TextRun {
                    len: content.len() - marked_range.end,
                    ..run
                },
            ]
            .into_iter()
            .filter(|run| run.len > 0)
            .collect()
        } else {
            vec![run]
        };

        let font_size = style.font_size.to_pixels(window.rem_size());
        let line = window
            .text_system()
            .shape_line(content, font_size, &runs, None);

        let (selection, cursor) = if selected_range.is_empty() {
            let cursor_pos = line.x_for_index(cursor);
            (
                None,
                Some(fill(
                    Bounds::new(
                        point(bounds.left() + cursor_pos, bounds.top()),
                        size(px(2.), bounds.bottom() - bounds.top()),
                    ),
                    rgb(0x82b1ff),
                )),
            )
        } else {
            (
                Some(fill(
                    Bounds::from_corners(
                        point(
                            bounds.left() + line.x_for_index(selected_range.start),
                            bounds.top(),
                        ),
                        point(
                            bounds.left() + line.x_for_index(selected_range.end),
                            bounds.bottom(),
                        ),
                    ),
                    rgba(0x3d5afe80),
                )),
                None,
            )
        };
        PrepaintState {
            line: Some(line),
            cursor,
            selection,
        }
    }

    fn paint(
        &mut self,
        _id: Option<&GlobalElementId>,
        _inspector_id: Option<&gpui::InspectorElementId>,
        bounds: Bounds<Pixels>,
        _request_layout: &mut Self::RequestLayoutState,
        prepaint: &mut Self::PrepaintState,
        window: &mut Window,
        cx: &mut App,
    ) {
        let focus_handle = self.input.read(cx).focus_handle.clone();
        window.handle_input(
            &focus_handle,
            ElementInputHandler::new(bounds, self.input.clone()),
            cx,
        );
        if let Some(selection) = prepaint.selection.take() {
            window.paint_quad(selection)
        }
        let Some(line) = prepaint.line.take() else {
            return;
        };
        // Painting only fails when the glyph atlas cannot grow; the next frame tries again.
        line.paint(
            bounds.origin,
            window.line_height(),
            gpui::TextAlign::Left,
            None,
            window,
            cx,
        )
        .ok();
        if focus_handle.is_focused(window)
            && let Some(cursor) = prepaint.cursor.take()
        {
            window.paint_quad(cursor);
        }
        self.input.update(cx, |input, _cx| {
            input.last_layout = Some(line);
            input.last_bounds = Some(bounds);
        });
    }
}

impl Render for TextInput {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let error = self.error.clone();
        // only the input that has the focus is framed in blue, so a screen of several shows where typing goes
        let focused = self.focus_handle.is_focused(window);
        self.framed = focused;
        div()
            .flex()
            .flex_col()
            .flex_1()
            .key_context(CONTEXT)
            .track_focus(&self.focus_handle(cx))
            .on_action(cx.listener(Self::backspace))
            .on_action(cx.listener(Self::delete))
            .on_action(cx.listener(Self::left))
            .on_action(cx.listener(Self::right))
            .on_action(cx.listener(Self::select_left))
            .on_action(cx.listener(Self::select_right))
            .on_action(cx.listener(Self::select_all))
            .on_action(cx.listener(Self::home))
            .on_action(cx.listener(Self::end))
            .on_action(cx.listener(Self::paste))
            .on_action(cx.listener(Self::cut))
            .on_action(cx.listener(Self::copy))
            .on_action(cx.listener(Self::confirm))
            .on_action(cx.listener(Self::cancel))
            .child(
                div()
                    .flex()
                    .cursor(CursorStyle::IBeam)
                    .on_mouse_down(MouseButton::Left, cx.listener(Self::on_mouse_down))
                    .on_mouse_up(MouseButton::Left, cx.listener(Self::on_mouse_up))
                    .on_mouse_up_out(MouseButton::Left, cx.listener(Self::on_mouse_up))
                    .on_mouse_move(cx.listener(Self::on_mouse_move))
                    .px_1()
                    .bg(rgb(0x101010))
                    .border_1()
                    .border_color(if error.is_some() {
                        rgb(0xe57373)
                    } else if focused {
                        rgb(0x3d5afe)
                    } else {
                        theme::line()
                    })
                    .line_height(px(20.))
                    .child(TextElement { input: cx.entity() }),
            )
            .when_some(error, |d, message| {
                d.child(div().text_xs().text_color(rgb(0xef9a9a)).child(message))
            })
    }
}

impl Focusable for TextInput {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus_handle.clone()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn utf16_round_trip_with_surrogates() {
        let s = "a😀漢\u{20BB7}z"; // emoji and a supplementary-plane kanji are 2 UTF-16 units
        assert_eq!(offset_to_utf16(s, s.len()), 1 + 2 + 1 + 2 + 1);
        for (i, _) in s.char_indices() {
            assert_eq!(offset_from_utf16(s, offset_to_utf16(s, i)), i);
        }
        assert_eq!(offset_from_utf16(s, 100), s.len());
    }

    #[test]
    fn combining_dakuten_moves_as_one() {
        let s = "か\u{3099}き"; // か + combining voiced mark, then き
        let after_ga = "か\u{3099}".len();
        assert_eq!(next_boundary(s, 0), after_ga);
        assert_eq!(previous_boundary(s, after_ga), 0);
    }

    #[test]
    fn zwj_emoji_and_flags_move_as_one() {
        let family = "👨\u{200D}👩\u{200D}👧";
        let s = format!("{family}🇯🇵x");
        assert_eq!(next_boundary(&s, 0), family.len());
        assert_eq!(next_boundary(&s, family.len()), family.len() + "🇯🇵".len());
        assert_eq!(previous_boundary(&s, s.len()), s.len() - 1);
        assert_eq!(previous_boundary(&s, 0), 0);
        assert_eq!(next_boundary(&s, s.len()), s.len());
    }
}

/// Headless tests on GPUI's TestApp (fake platform, no window on screen; M1 plan, A6).
#[cfg(test)]
mod ui_tests {
    use std::cell::RefCell;
    use std::rc::Rc;

    use gpui::{
        Bounds, Context, Entity, EntityInputHandler, IntoElement, Render, Subscription, TestApp,
        TestAppWindow, Window, div, point, prelude::*, px, size,
    };

    use super::{InputEvent, TextInput, bind_keys};

    /// Holds the input like a screen would, and records what it emitted.
    struct Host {
        input: Entity<TextInput>,
        events: Vec<InputEvent>,
        _sub: Subscription,
    }

    impl Render for Host {
        fn render(&mut self, _window: &mut Window, _cx: &mut Context<Self>) -> impl IntoElement {
            div().w(px(400.)).child(self.input.clone())
        }
    }

    fn open(text: &str) -> (TestApp, TestAppWindow<Host>) {
        let mut app = TestApp::new();
        app.update(bind_keys);
        let text = text.to_string();
        let mut win = app.open_window(move |window, cx| {
            let input = cx.new(|cx| TextInput::for_name(&text, cx));
            let sub = cx.subscribe(&input, |host: &mut Host, _, ev: &InputEvent, _| {
                host.events.push(ev.clone())
            });
            let focus = input.read(cx).focus_handle.clone();
            window.focus(&focus, cx);
            Host {
                input,
                events: Vec::new(),
                _sub: sub,
            }
        });
        win.draw();
        (app, win)
    }

    fn text(win: &TestAppWindow<Host>) -> String {
        win.read(|h, cx| h.input.read(cx).text().to_string())
    }

    fn events(win: &TestAppWindow<Host>) -> Vec<InputEvent> {
        win.read(|h, _| h.events.clone())
    }

    /// Runs `f` on the input as the platform layer would (IME calls).
    fn with_input<R>(
        win: &mut TestAppWindow<Host>,
        f: impl FnOnce(&mut TextInput, &mut Window, &mut Context<TextInput>) -> R,
    ) -> R {
        win.update(|h, window, cx| {
            let input = h.input.clone();
            input.update(cx, |i, cx| f(i, window, cx))
        })
    }

    #[test]
    fn typing_replaces_the_selection_and_backspace_removes_a_grapheme() {
        let (_app, mut win) = open("元の名前");
        win.simulate_input("日本😀か\u{3099}");
        assert_eq!(text(&win), "日本😀か\u{3099}");
        win.simulate_keystrokes("backspace");
        assert_eq!(text(&win), "日本😀");
        win.simulate_keystrokes("left delete");
        assert_eq!(text(&win), "日本");
        win.simulate_keystrokes("home delete end");
        win.simulate_input("x");
        assert_eq!(text(&win), "本x");
        win.simulate_keystrokes("enter");
        assert_eq!(events(&win), [InputEvent::Submit("本x".into())]);
    }

    #[test]
    fn escape_cancels() {
        let (_app, mut win) = open("元の名前");
        win.simulate_input("取り消す名前");
        win.simulate_keystrokes("escape");
        assert_eq!(events(&win), [InputEvent::Cancel]);
    }

    #[test]
    fn refused_name_is_not_submitted_and_says_why() {
        let (_app, mut win) = open("元の名前");
        win.simulate_input("a:b");
        win.simulate_keystrokes("enter");
        assert!(events(&win).is_empty());
        let error = win.read(|h, cx| h.input.read(cx).error().map(str::to_string));
        assert!(error.unwrap().contains("使えません"));
        // The next edit clears the message, and a good name goes through.
        win.simulate_keystrokes("left backspace");
        assert!(win.read(|h, cx| h.input.read(cx).error().is_none()));
        win.simulate_keystrokes("enter");
        assert_eq!(events(&win), [InputEvent::Submit("ab".into())]);
    }

    #[test]
    fn composing_text_is_underlined_and_enter_escape_are_left_to_the_ime() {
        let (_app, mut win) = open("");
        let underlines = |win: &mut TestAppWindow<Host>| {
            win.update(|_, window, _| window.painted_underlines().len())
        };
        assert_eq!(underlines(&mut win), 0);

        with_input(&mut win, |i, window, cx| {
            i.replace_and_mark_text_in_range(None, "にほん", None, window, cx)
        });
        win.draw();
        assert_eq!(underlines(&mut win), 1);
        assert!(win.read(|h, cx| h.input.read(cx).is_composing()));

        // While composing, Enter and Escape belong to the IME.
        win.simulate_keystrokes("enter escape");
        assert!(events(&win).is_empty());

        with_input(&mut win, |i, window, cx| {
            i.replace_text_in_range(None, "日本", window, cx)
        });
        win.draw();
        assert_eq!(underlines(&mut win), 0);
        win.simulate_keystrokes("enter");
        assert_eq!(events(&win), [InputEvent::Submit("日本".into())]);
    }

    /// The IME asks where the composing text is before it has been painted; the answer comes from the
    /// last painted line, clamped to it, never "no position" (M0 results 7.1).
    #[test]
    fn position_queries_are_answered_from_the_last_layout() {
        let (_app, mut win) = open("ab");
        let field = Bounds::new(point(px(10.), px(20.)), size(px(300.), px(20.)));
        let painted_end = with_input(&mut win, |i, window, cx| {
            i.bounds_for_range(0..2, field, window, cx).unwrap().right()
        });
        assert!(painted_end > field.left());

        // Asked in the same update as the change (the test app draws after each update), so the text
        // is longer than the painted line.
        let b = with_input(&mut win, |i, window, cx| {
            i.replace_and_mark_text_in_range(None, "あいうえお", None, window, cx);
            i.bounds_for_range(0..5, field, window, cx)
        });
        let b = b.expect("must answer from the previous layout");
        assert_eq!(b.left(), field.left());
        assert!(b.right() <= painted_end);
        assert_eq!((b.top(), b.bottom()), (field.top(), field.bottom()));

        win.draw();
        let drawn = with_input(&mut win, |i, window, cx| {
            i.bounds_for_range(0..5, field, window, cx)
        });
        assert!(drawn.unwrap().right() > painted_end);
    }

    #[test]
    fn trace_reports_each_change_in_utf16_units() {
        let (_app, mut win) = open("");
        let log = Rc::new(RefCell::new(Vec::new()));
        let sink = log.clone();
        with_input(&mut win, move |i, _, _| {
            i.set_trace(move |t| {
                sink.borrow_mut().push((
                    t.event,
                    t.text.to_string(),
                    t.marked.map(str::to_string),
                    t.cursor16,
                ))
            })
        });
        with_input(&mut win, |i, window, cx| {
            i.replace_and_mark_text_in_range(None, "えも", None, window, cx)
        });
        with_input(&mut win, |i, window, cx| {
            i.replace_text_in_range(None, "😀", window, cx)
        });
        win.simulate_keystrokes("enter");
        assert_eq!(
            *log.borrow(),
            [
                ("mark", "えも".to_string(), Some("えも".to_string()), 2),
                ("commit", "😀".to_string(), None, 2),
                ("submit", "😀".to_string(), None, 2),
            ]
        );
    }
}

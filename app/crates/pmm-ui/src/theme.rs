//! The look the screens share (design doc 6.3): a dark, colourless background so photos stand out, small text,
//! and the keys of each screen always shown at the bottom (there only, not on the buttons too).
//!
//! What is as it should be has no colour and no word of its own: `warn` and `bad` are for what the owner has to look
//! at. Every choice that is on or off is a [`checkbox`], and every sign an [`Icon`].

use gpui::{
    AnyElement, App, ClickEvent, Div, ElementId, FontWeight, IntoElement, Rgba, SharedString,
    Stateful, Svg, Window, div, prelude::*, px, rgb, svg,
};

pub fn bg() -> Rgba {
    rgb(0x1e1e1e)
}
pub fn panel() -> Rgba {
    rgb(0x262626)
}
pub fn line() -> Rgba {
    rgb(0x3a3a3a)
}
pub fn text() -> Rgba {
    rgb(0xe0e0e0)
}
pub fn dim() -> Rgba {
    rgb(0x9e9e9e)
}
pub fn selected() -> Rgba {
    rgb(0x264f78)
}
pub fn accent() -> Rgba {
    rgb(0x4fc3f7)
}
pub fn warn() -> Rgba {
    rgb(0xffb74d)
}
pub fn bad() -> Rgba {
    rgb(0xef5350)
}
pub fn good() -> Rgba {
    rgb(0x81c784)
}
/// The text of what cannot be used now.
fn off() -> Rgba {
    rgb(0x666666)
}

/// The signs of the screens: Lucide's (icons/, with its licence).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Icon {
    Check,
    ChevronDown,
    ChevronLeft,
    ChevronRight,
}

pub fn icon(which: Icon, size: f32, color: Rgba) -> Svg {
    let data: &[u8] = match which {
        Icon::Check => include_bytes!("../icons/check.svg"),
        Icon::ChevronDown => include_bytes!("../icons/chevron-down.svg"),
        Icon::ChevronLeft => include_bytes!("../icons/chevron-left.svg"),
        Icon::ChevronRight => include_bytes!("../icons/chevron-right.svg"),
    };
    svg()
        .data(data)
        .size(px(size))
        .flex_none()
        .text_color(color)
}

/// The frame, colours and click of a button, without what is on it.
fn button_box(
    id: impl Into<ElementId>,
    enabled: bool,
    on_click: impl Fn(&ClickEvent, &mut Window, &mut App) + 'static,
) -> Stateful<Div> {
    let b = div()
        .id(id.into())
        .px_2()
        .py(px(3.))
        .rounded_sm()
        .border_1()
        .border_color(line())
        .text_sm();
    if enabled {
        b.bg(panel())
            .text_color(text())
            .cursor_pointer()
            .hover(|s| s.bg(selected()))
            .on_click(on_click)
    } else {
        b.text_color(off())
    }
}

/// A button. The key that does the same is in the line of keys ([`key_hints`]).
pub fn button(
    id: impl Into<ElementId>,
    label: impl Into<SharedString>,
    enabled: bool,
    on_click: impl Fn(&ClickEvent, &mut Window, &mut App) + 'static,
) -> AnyElement {
    button_box(id, enabled, on_click)
        .child(label.into())
        .into_any_element()
}

/// A button with a sign on it, as high as the others.
pub fn icon_button(
    id: impl Into<ElementId>,
    which: Icon,
    enabled: bool,
    on_click: impl Fn(&ClickEvent, &mut Window, &mut App) + 'static,
) -> AnyElement {
    let color = if enabled { text() } else { off() };
    button_box(id, enabled, on_click)
        .py(px(5.))
        .child(icon(which, 16., color))
        .into_any_element()
}

/// The square of a choice that is on or off.
pub fn check_mark(on: bool, enabled: bool) -> Div {
    let color = if enabled { text() } else { off() };
    div()
        .flex_none()
        .size(px(14.))
        .flex()
        .items_center()
        .justify_center()
        .rounded_sm()
        .border_1()
        .border_color(if enabled { dim() } else { off() })
        .when(on, |d| {
            d.when(enabled, |d| d.bg(selected()))
                .child(icon(Icon::Check, 12., color))
        })
}

/// A choice that is on or off. Its words stay the same, so nothing beside it moves.
pub fn checkbox(
    id: impl Into<ElementId>,
    label: impl Into<SharedString>,
    on: bool,
    enabled: bool,
    on_click: impl Fn(&ClickEvent, &mut Window, &mut App) + 'static,
) -> AnyElement {
    let c = div()
        .id(id.into())
        .px_1()
        .py(px(4.))
        .flex()
        .flex_row()
        .items_center()
        .gap_2()
        .rounded_sm()
        .text_sm()
        .child(check_mark(on, enabled))
        .child(label.into());
    if enabled {
        c.text_color(text())
            .cursor_pointer()
            .hover(|s| s.bg(line()))
            .on_click(on_click)
            .into_any_element()
    } else {
        c.text_color(off()).into_any_element()
    }
}

/// The heading of a part of a screen.
pub fn heading(title: &'static str) -> Div {
    div()
        .pt_3()
        .text_sm()
        .font_weight(FontWeight::SEMIBOLD)
        .child(title)
}

/// The line of keys at the bottom of a screen.
pub fn key_hints(hints: &[(&str, &str)]) -> impl IntoElement {
    div()
        .flex()
        .flex_row()
        .flex_wrap()
        .gap_3()
        .px_2()
        .py_1()
        .border_t_1()
        .border_color(line())
        .text_xs()
        .text_color(dim())
        .children(hints.iter().map(|(k, what)| {
            div()
                .flex()
                .flex_row()
                .gap_1()
                .child(div().text_color(text()).child(k.to_string()))
                .child(what.to_string())
        }))
}

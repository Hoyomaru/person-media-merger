//! The look the screens share (design doc 6.3): a dark, colourless background so photos stand out, small text,
//! and the keys of each screen always shown at the bottom.

use gpui::{
    AnyElement, App, ClickEvent, ElementId, IntoElement, Rgba, SharedString, Window, div,
    prelude::*, px, rgb,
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

/// A button: `label`, and the key that does the same in brackets when there is one.
pub fn button(
    id: impl Into<ElementId>,
    label: impl Into<SharedString>,
    enabled: bool,
    on_click: impl Fn(&ClickEvent, &mut Window, &mut App) + 'static,
) -> AnyElement {
    let b = div()
        .id(id.into())
        .px_2()
        .py(px(3.))
        .rounded_sm()
        .border_1()
        .border_color(line())
        .text_sm()
        .child(label.into());
    if enabled {
        b.bg(panel())
            .text_color(text())
            .cursor_pointer()
            .hover(|s| s.bg(selected()))
            .on_click(on_click)
            .into_any_element()
    } else {
        b.text_color(rgb(0x666666)).into_any_element()
    }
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

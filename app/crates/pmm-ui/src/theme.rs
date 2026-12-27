//! The look the screens share (design doc 6.3): a dark, colourless background so photos stand out, small text,
//! and the keys of each screen always shown at the bottom (there only, not on the buttons too).
//!
//! What is as it should be has no colour and no word of its own: `warn` and `bad` are for what the owner has to look
//! at. Every choice that is on or off is a [`checkbox`], and every sign an [`Icon`].

use std::borrow::Cow;

use gpui::{
    AnyElement, App, AssetSource, ClickEvent, Div, ElementId, FontWeight, IntoElement, Rgba,
    SharedString, Svg, Window, div, prelude::*, px, rgb, rgba, svg,
};
use gpui_kit::component::button::Button;
use gpui_kit::component::checkbox::Checkbox;
use gpui_kit::component::scroll::ScrollbarMode;
use gpui_kit::component::{Disableable, Sizable, Theme, ThemeMode};

use crate::text_input;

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
/// The room a list leaves on its right, so that the scrollbar drawn over it covers nothing.
pub const SCROLLBAR: f32 = 14.0;
/// The text of what cannot be used now.
fn off() -> Rgba {
    rgb(0x666666)
}

const CHECK: &[u8] = include_bytes!("../icons/check.svg");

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
        Icon::Check => CHECK,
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

/// Starts gpui-kit in this look. Call once at start-up, before the first window (and in each test app).
pub fn init(cx: &mut App) {
    gpui_kit::init(cx);
    // the words of the input's right-click menu
    gpui_kit::component::set_locale("ja");
    Theme::change(ThemeMode::Dark, None, cx);
    Theme::update(cx, |t| {
        t.radius = px(4.);
        // shown only while scrolling, it would not say how long a list is
        t.scrollbar_mode = ScrollbarMode::Always;
        let c = &mut t.colors;
        c.background = bg().into();
        c.foreground = text().into();
        c.border = line().into();
        c.muted_foreground = dim().into();
        c.button = panel().into();
        c.button_hover = selected().into();
        c.button_active = selected().into();
        c.button_foreground = text().into();
        // a check box that is on
        c.primary = selected().into();
        c.primary_foreground = text().into();
        c.input = line().into();
        c.ring = rgb(0x3d5afe).into();
        c.caret = rgb(0x82b1ff).into();
        c.selection = rgba(0x3d5afe80).into();
        c.scrollbar = gpui::transparent_black();
        c.scrollbar_thumb = off().into();
        c.scrollbar_thumb_hover = dim().into();
    });
    text_input::bind_keys(cx);
}

/// The icon gpui-kit draws in its check box, by the path it asks for. Give it to the application (`with_assets`).
pub struct Assets;

impl AssetSource for Assets {
    fn load(&self, path: &str) -> gpui::Result<Option<Cow<'static, [u8]>>> {
        Ok((path == "icons/check.svg").then_some(Cow::Borrowed(CHECK)))
    }

    fn list(&self, _: &str) -> gpui::Result<Vec<SharedString>> {
        Ok(Vec::new())
    }
}

/// What the buttons share. A click leaves the focus, and so the keys, with the screen; Tab does not stop at them.
fn button_box(
    id: impl Into<ElementId>,
    enabled: bool,
    on_click: impl Fn(&ClickEvent, &mut Window, &mut App) + 'static,
) -> Button {
    Button::new(id)
        .small()
        .h(px(28.))
        .tab_stop(false)
        .disabled(!enabled)
        .on_click(on_click)
}

/// A button. The key that does the same is in the line of keys ([`key_hints`]).
pub fn button(
    id: impl Into<ElementId>,
    label: impl Into<SharedString>,
    enabled: bool,
    on_click: impl Fn(&ClickEvent, &mut Window, &mut App) + 'static,
) -> AnyElement {
    button_box(id, enabled, on_click)
        .label(label)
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
    on_click: impl Fn(&bool, &mut Window, &mut App) + 'static,
) -> AnyElement {
    let label = label.into();
    // the words as a child, not its label: that is in a colour of its own when it cannot be used
    Checkbox::new(id)
        .accessibility_label(label.clone())
        .child(label)
        .checked(on)
        .disabled(!enabled)
        .tab_stop(false)
        .px_1()
        .py(px(4.))
        .when(!enabled, |c| c.text_color(off()))
        .on_click(on_click)
        .into_any_element()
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

#[cfg(test)]
mod tests {
    use gpui::{
        Context, FocusHandle, IntoElement, MouseButton, Render, TestApp, TestAppWindow, Window,
        div, point, prelude::*, px,
    };

    /// A screen with a button and two check boxes, one under the other, and the keys that reach it.
    struct Host {
        focus: FocusHandle,
        said: Vec<String>,
    }

    impl Render for Host {
        fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
            let row = |e| div().h(px(40.)).flex().child(e);
            div()
                .track_focus(&self.focus)
                .on_key_down(cx.listener(|h, ev: &gpui::KeyDownEvent, _, _| {
                    h.said.push(ev.keystroke.key.clone())
                }))
                .size_full()
                .child(row(super::button(
                    "button",
                    "押す",
                    true,
                    cx.listener(|h, _, _, _| h.said.push("button".into())),
                )))
                .child(row(super::checkbox(
                    "check",
                    "選ぶ",
                    false,
                    true,
                    cx.listener(|h, on: &bool, _, _| h.said.push(format!("check {on}"))),
                )))
                .child(row(super::checkbox(
                    "off",
                    "選べない",
                    false,
                    false,
                    cx.listener(|h, _, _, _| h.said.push("off".into())),
                )))
        }
    }

    /// The keys are the screen's: a click does what it says and leaves the focus where it was.
    #[test]
    fn a_click_leaves_the_keys_with_the_screen() {
        let mut app = TestApp::new();
        app.update(super::init);
        let mut win: TestAppWindow<Host> = app.open_window(|window, cx| {
            let focus = cx.focus_handle();
            window.focus(&focus, cx);
            Host {
                focus,
                said: Vec::new(),
            }
        });
        win.draw();
        for y in [14., 54., 94.] {
            win.simulate_click(point(px(12.), px(y)), MouseButton::Left);
            win.simulate_keystrokes("k space tab");
        }
        assert_eq!(
            win.read(|h, _| h.said.clone()),
            [
                "button",
                "k",
                "space",
                "tab",
                "check true",
                "k",
                "space",
                "tab",
                "k",
                "space",
                "tab"
            ]
        );
    }
}

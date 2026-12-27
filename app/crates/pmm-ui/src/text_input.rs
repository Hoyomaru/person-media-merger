//! A single-line text input: gpui-kit's (design doc 6.1), with what the screens need on top of it.
//!
//! - `Enter` / `Escape` emit [`InputEvent::Submit`] / [`InputEvent::Cancel`]. They are taken before gpui-kit sees
//!   them: it lets them through to the screen under the input, also while the IME is composing (marked text), when
//!   they belong to the IME.
//! - With a validator (see [`TextInput::for_name`]), `Enter` on a refused text keeps the input open and
//!   shows why, instead of submitting.
//! - `↑` `↓` `PageUp` `PageDown` go to the screen, which moves in the list the input narrows.

use gpui::{
    App, Context, Entity, EventEmitter, FocusHandle, Focusable, KeyBinding, NoAction, SharedString,
    Subscription, Window, div, prelude::*,
};
use gpui_kit::component::Sizable;
use gpui_kit::component::input::{Enter, Escape, Input, InputState};

use crate::theme;

/// The key context of gpui-kit's input.
const CONTEXT: &str = "Input";

/// Takes back the keys gpui-kit's input would swallow though they do nothing in a single line, and Tab, which would
/// take the focus away. After `gpui_kit::init`.
pub(crate) fn bind_keys(cx: &mut App) {
    cx.bind_keys(
        ["up", "down", "pageup", "pagedown", "tab", "shift-tab"]
            .map(|key| KeyBinding::new(key, NoAction {}, Some(CONTEXT))),
    );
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

pub struct TextInput {
    pub(crate) state: Entity<InputState>,
    /// the text of `state`, also what is being composed
    text: SharedString,
    validator: Option<Validator>,
    error: Option<SharedString>,
    /// drawn with the focus frame last time
    framed: bool,
    _sub: Subscription,
}

impl EventEmitter<InputEvent> for TextInput {}

impl TextInput {
    /// An input holding `text`, all of it selected (like Explorer's F2), so typing replaces it.
    pub fn new(text: &str, window: &mut Window, cx: &mut Context<Self>) -> Self {
        let text: SharedString = text.to_owned().into();
        let state = cx.new(|cx| {
            let mut s = InputState::new(window, cx).default_value(text.clone());
            s.select_all(window, cx);
            s
        });
        // not its Change event: that does not come while composing, and the lists are narrowed by that text too
        let sub = cx.observe(&state, |this: &mut Self, state, cx| {
            let now = state.read(cx).value();
            if now != this.text {
                this.text = now;
                this.error = None;
                cx.notify();
            }
        });
        Self {
            state,
            text,
            validator: None,
            error: None,
            framed: false,
            _sub: sub,
        }
    }

    /// Whether the last drawing showed the focus frame.
    pub fn framed(&self) -> bool {
        self.framed
    }

    /// An input for a file or folder name: `Enter` is refused for names Windows does not accept
    /// (`pmm_core::naming::check_name`).
    pub fn for_name(text: &str, window: &mut Window, cx: &mut Context<Self>) -> Self {
        Self::new(text, window, cx)
            .with_validator(|s| pmm_core::naming::check_name(s).map_err(|e| e.to_string()))
    }

    pub fn with_validator(mut self, validator: Validator) -> Self {
        self.validator = Some(validator);
        self
    }

    pub fn text(&self) -> &str {
        &self.text
    }

    /// Replaces the whole text (not while composing), with the cursor at the end.
    pub fn set_text(&mut self, text: &str, window: &mut Window, cx: &mut Context<Self>) {
        if self.is_composing(cx) {
            return;
        }
        self.text = text.to_owned().into();
        self.state.update(cx, |s, cx| {
            s.set_value(self.text.clone(), window, cx);
            s.set_selected_range(text.len()..text.len(), cx);
        });
        self.error = None;
        cx.notify();
    }

    /// Why the last `Enter` was refused; cleared by the next edit.
    pub fn error(&self) -> Option<&str> {
        self.error.as_deref()
    }

    pub fn is_composing(&self, cx: &App) -> bool {
        self.state.read(cx).is_composing()
    }

    fn confirm(&mut self, _: &Enter, _: &mut Window, cx: &mut Context<Self>) {
        cx.stop_propagation();
        if self.is_composing(cx) {
            // The IME should swallow Enter while composing; ignore it if it ever reaches us.
            return;
        }
        let text = self.state.read(cx).value();
        if let Some(Err(message)) = self.validator.map(|v| v(&text)) {
            self.error = Some(message.into());
            cx.notify();
            return;
        }
        cx.emit(InputEvent::Submit(text.to_string()));
    }

    fn cancel(&mut self, _: &Escape, _: &mut Window, cx: &mut Context<Self>) {
        cx.stop_propagation();
        if !self.is_composing(cx) {
            cx.emit(InputEvent::Cancel);
        }
    }
}

impl Render for TextInput {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        // only the input that has the focus is framed in blue, so a screen of several shows where typing goes
        self.framed = self.focus_handle(cx).is_focused(window);
        div()
            .flex()
            .flex_col()
            .flex_1()
            .capture_action(cx.listener(Self::confirm))
            .capture_action(cx.listener(Self::cancel))
            .child(
                Input::new(&self.state)
                    .small()
                    .when(self.error.is_some(), |i| i.border_color(theme::bad())),
            )
            .when_some(self.error.clone(), |d, message| {
                d.child(div().text_xs().text_color(theme::bad()).child(message))
            })
    }
}

impl Focusable for TextInput {
    fn focus_handle(&self, cx: &App) -> FocusHandle {
        self.state.focus_handle(cx)
    }
}

/// Headless tests on GPUI's TestApp (fake platform, no window on screen; M1 plan, A6).
#[cfg(test)]
mod ui_tests {

    use gpui::{
        Bounds, Context, Entity, EntityInputHandler, Focusable, IntoElement, KeyDownEvent, Render,
        Subscription, TestApp, TestAppWindow, Window, div, point, prelude::*, px, size,
    };

    use super::{InputEvent, InputState, TextInput};
    use crate::theme;

    /// Holds the input like a screen would, and records what it emitted.
    struct Host {
        input: Entity<TextInput>,
        events: Vec<InputEvent>,
        /// the keys that came through the input
        keys: Vec<String>,
        _sub: Subscription,
    }

    impl Render for Host {
        fn render(&mut self, _window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
            div()
                .w(px(400.))
                .on_key_down(cx.listener(|h, ev: &KeyDownEvent, _, _| {
                    h.keys.push(ev.keystroke.key.clone());
                }))
                .child(self.input.clone())
        }
    }

    fn open(text: &str) -> (TestApp, TestAppWindow<Host>) {
        let mut app = TestApp::new();
        app.update(theme::init);
        let text = text.to_string();
        let mut win = app.open_window(move |window, cx| {
            let input = cx.new(|cx| TextInput::for_name(&text, window, cx));
            let sub = cx.subscribe(&input, |host: &mut Host, _, ev: &InputEvent, _| {
                host.events.push(ev.clone())
            });
            let focus = input.focus_handle(cx);
            window.focus(&focus, cx);
            Host {
                input,
                events: Vec::new(),
                keys: Vec::new(),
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
        f: impl FnOnce(&mut InputState, &mut Window, &mut Context<InputState>) -> R,
    ) -> R {
        win.update(|h, window, cx| {
            let input = h.input.read(cx).state.clone();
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
    fn joined_emoji_and_flags_move_as_one() {
        let (_app, mut win) = open("");
        let family = "👨\u{200D}👩\u{200D}👧";
        win.simulate_input(&format!("{family}🇯🇵x"));
        win.simulate_keystrokes("left backspace");
        assert_eq!(text(&win), format!("{family}x"));
        win.simulate_keystrokes("left delete");
        assert_eq!(text(&win), "x");
    }

    #[test]
    fn a_text_put_in_is_typed_on_at_its_end() {
        let (_app, mut win) = open("元の名前");
        win.update(|h, window, cx| {
            h.input.update(cx, |i, cx| i.set_text("新人", window, cx));
        });
        win.simulate_input("A");
        assert_eq!(text(&win), "新人A");
    }

    /// The list the input narrows is moved in with these, by the screen; and the focus stays.
    #[test]
    fn keys_of_the_screen_get_past_the_input() {
        let (_app, mut win) = open("ab");
        win.simulate_keystrokes("up down pageup pagedown tab shift-tab");
        assert_eq!(
            win.read(|h, _| h.keys.clone()),
            ["up", "down", "pageup", "pagedown", "tab", "tab"]
        );
        // these two are the input's own
        win.simulate_keystrokes("enter escape");
        assert_eq!(win.read(|h, _| h.keys.len()), 6);
        win.simulate_input("x");
        assert_eq!(text(&win), "x");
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
        assert!(win.read(|h, cx| h.input.read(cx).is_composing(cx)));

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
}

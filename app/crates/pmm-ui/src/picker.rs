//! The small box over a screen that asks for one thing (design doc 6.3): a line chosen from a list narrowed by what
//! is typed, or a name. The screen makes it, keeps what it is for, and takes its answer from [`PickerEvent`].
//!
//! Keys: `↑` `↓` choose, `Enter` takes the chosen line (or the name), `Esc` closes.

use gpui::{
    App, Context, Entity, EventEmitter, FocusHandle, Focusable, KeyDownEvent, SharedString,
    Subscription, Window, div, prelude::*, px,
};

use pmm_core::config::RootKind;
use pmm_core::naming::name_key;
use pmm_domain::persons::person_name;

use crate::session::Session;
use crate::text_input::{InputEvent, TextInput};
use crate::theme;

/// How many of the choices are listed at once.
const ROWS: usize = 12;

/// Said when [`places`] finds none.
pub const NO_PLACES: &str = "分類フォルダがありません。「フォルダの役割」画面で C で決めてください";

/// What a line chooses.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Choice {
    Person(i64),
    /// a category folder (root, rel_dir)
    Place(String, String),
    /// a group's folder (root, rel_dir)
    Group(String, String),
    /// a person there is no folder for yet
    NewPerson,
    /// the folder for files whose person is not known
    Unsorted,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PickerEvent {
    Chose(Choice),
    /// the name, accepted by [`TextInput::for_name`]
    Named(String),
    Cancel,
}

pub struct Picker {
    title: SharedString,
    pub input: Entity<TextInput>,
    /// the choices; `None` when a name is asked for
    all: Option<Vec<(String, Choice)>>,
    /// indexes into `all` of the choices listed
    shown: Vec<usize>,
    selected: usize,
    /// a line under a name's input
    below: SharedString,
    _subs: Vec<Subscription>,
}

impl EventEmitter<PickerEvent> for Picker {}

impl Picker {
    /// Asks for one of `all`; the input narrows them to those whose label holds its text.
    pub fn list(
        title: impl Into<SharedString>,
        all: Vec<(String, Choice)>,
        cx: &mut Context<Self>,
    ) -> Self {
        let input = cx.new(|cx| TextInput::new("", cx));
        let shown = (0..all.len()).collect();
        Self::with(title.into(), input, Some(all), shown, "".into(), cx)
    }

    /// Asks for a name of a folder, starting from `text` (all of it selected).
    pub fn name(
        title: impl Into<SharedString>,
        text: &str,
        below: impl Into<SharedString>,
        cx: &mut Context<Self>,
    ) -> Self {
        let input = cx.new(|cx| TextInput::for_name(text, cx));
        Self::with(title.into(), input, None, Vec::new(), below.into(), cx)
    }

    fn with(
        title: SharedString,
        input: Entity<TextInput>,
        all: Option<Vec<(String, Choice)>>,
        shown: Vec<usize>,
        below: SharedString,
        cx: &mut Context<Self>,
    ) -> Self {
        let subs = vec![
            cx.subscribe(&input, |this: &mut Self, _, ev: &InputEvent, cx| match ev {
                InputEvent::Submit(_) if this.all.is_some() => this.choose(this.selected, cx),
                InputEvent::Submit(text) => cx.emit(PickerEvent::Named(text.clone())),
                InputEvent::Cancel => cx.emit(PickerEvent::Cancel),
            }),
            cx.observe(&input, |this: &mut Self, _, cx| this.narrow(cx)),
        ];
        Picker {
            title,
            input,
            all,
            shown,
            selected: 0,
            below,
            _subs: subs,
        }
    }

    pub fn title(&self) -> &str {
        &self.title
    }

    fn label(&self, i: usize) -> &str {
        self.all.as_ref().map_or("", |a| a[i].0.as_str())
    }

    /// The labels listed, in order.
    pub fn labels(&self) -> Vec<&str> {
        self.shown.iter().map(|i| self.label(*i)).collect()
    }

    /// Lists the choices whose label holds the input's text.
    fn narrow(&mut self, cx: &mut Context<Self>) {
        let q = name_key(self.input.read(cx).text().trim());
        let shown: Vec<usize> = self
            .all
            .iter()
            .flatten()
            .enumerate()
            .filter(|(_, (label, _))| name_key(label).contains(&q))
            .map(|(i, _)| i)
            .collect();
        if shown != self.shown {
            self.shown = shown;
            self.selected = 0;
        }
        cx.notify();
    }

    /// Takes the `at`th choice listed.
    pub fn choose(&mut self, at: usize, cx: &mut Context<Self>) {
        if let (Some(all), Some(&i)) = (&self.all, self.shown.get(at)) {
            cx.emit(PickerEvent::Chose(all[i].1.clone()));
        }
    }

    /// `↑` `↓`, before the input sees them.
    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if k.modifiers.control || k.modifiers.alt || self.input.read(cx).is_composing() {
            return;
        }
        let by = match k.key.as_str() {
            "up" => -1,
            "down" => 1,
            _ => return,
        };
        let last = self.shown.len().saturating_sub(1);
        self.selected = self.selected.saturating_add_signed(by).min(last);
        cx.notify();
        cx.stop_propagation();
    }
}

impl Focusable for Picker {
    fn focus_handle(&self, cx: &App) -> FocusHandle {
        self.input.focus_handle(cx)
    }
}

impl Render for Picker {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let error = self.input.read(cx).error().map(str::to_owned);
        let first = self.selected.saturating_sub(ROWS - 1);
        let rows: Vec<gpui::AnyElement> = self
            .shown
            .iter()
            .enumerate()
            .skip(first)
            .take(ROWS)
            .map(|(at, i)| {
                div()
                    .id(("pick", at))
                    .px_1()
                    .text_sm()
                    .truncate()
                    .cursor_pointer()
                    .when(at == self.selected, |d| d.bg(theme::selected()))
                    .hover(|h| h.bg(theme::selected()))
                    .on_click(cx.listener(move |p, _, _, cx| p.choose(at, cx)))
                    .child(self.label(*i).to_owned())
                    .into_any_element()
            })
            .collect();
        let (below, hint): (SharedString, _) = match &self.all {
            None => (self.below.clone(), "Enter 決める · Esc やめる"),
            Some(_) if self.shown.is_empty() => (
                "当てはまるものがありません".into(),
                "↑↓ 選ぶ · Enter 決める · Esc やめる",
            ),
            Some(_) => ("".into(), "↑↓ 選ぶ · Enter 決める · Esc やめる"),
        };
        div()
            .absolute()
            .top(px(48.))
            .left_0()
            .right_0()
            .flex()
            .justify_center()
            .child(
                div()
                    .id("picker")
                    .capture_key_down(cx.listener(Self::on_key))
                    // the screen under it is not clicked through the box
                    .occlude()
                    .w(px(440.))
                    .flex()
                    .flex_col()
                    .gap_1()
                    .p_2()
                    .bg(theme::panel())
                    .border_1()
                    .border_color(theme::line())
                    .rounded_md()
                    .child(div().text_sm().child(self.title.clone()))
                    .child(
                        div()
                            .px_1()
                            .border_1()
                            .border_color(theme::line())
                            .child(self.input.clone()),
                    )
                    .when_some(error, |d, e| {
                        d.child(div().text_xs().text_color(theme::warn()).child(e))
                    })
                    .children(rows)
                    .when(!below.is_empty(), |d| {
                        d.child(div().text_xs().text_color(theme::dim()).child(below))
                    })
                    .child(div().text_xs().text_color(theme::dim()).child(hint)),
            )
    }
}

/// The group folders of the settings' roots, by name, labelled so that they are not taken for a person.
pub fn groups(s: &Session) -> Vec<(String, Choice)> {
    let got = pmm_db::folders::groups(&s.ro().lock().unwrap()).unwrap_or_default();
    got.into_iter()
        .filter(|(root, _)| s.settings.root(root).is_some())
        .map(|(root, rel)| {
            let name = person_name(&root, &rel);
            let above = match rel.rfind('\\') {
                Some(i) => format!("{root}\\{}", &rel[..i]),
                None => root.clone(),
            };
            (
                format!("{name}（グループ　{above}）"),
                Choice::Group(root, rel),
            )
        })
        .collect()
}

/// The category folders of the person roots, labelled with their root.
pub fn places(s: &Session) -> Vec<(String, Choice)> {
    let got = pmm_db::folders::categories(&s.ro().lock().unwrap()).unwrap_or_default();
    got.into_iter()
        .filter(|(root, _)| {
            s.settings
                .root(root)
                .is_some_and(|r| r.kind == RootKind::Person)
        })
        .map(|(root, rel)| {
            let label = if rel.is_empty() {
                root.clone()
            } else {
                format!("{root}\\{rel}")
            };
            (label, Choice::Place(root, rel))
        })
        .collect()
}

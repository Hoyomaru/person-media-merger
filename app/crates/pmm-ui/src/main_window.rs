//! The main window's frame (design doc 6.3, M1 plan 1.16): the screens on a narrow strip at the left, the
//! chosen screen on the right, and a thin band at the bottom with the worker's progress and the last move.
//! 「検索」 comes later and is shown dimmed.
//!
//! Keys: `Ctrl+1` … `Ctrl+9` choose a screen (in the strip's order).

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, Window, div, prelude::*, px,
};

use crate::everyone::Everyone;
use crate::grabs::GrabsScreen;
use crate::outliers::OutliersScreen;
use crate::pairs::PairsScreen;
use crate::people::PeopleScreen;
use crate::process::{ProcessScreen, job_lines};
use crate::record::RecordScreen;
use crate::roles::RolesScreen;
use crate::session::{Session, SessionEvent};
use crate::sort::SortScreen;
use crate::theme;

/// The window's title (the tools find it by it).
pub const TITLE: &str = "pmm";
/// Its entry in the window store.
pub const STORE_NAME: &str = "main";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Screen {
    Sort,
    People,
    Roles,
    Pairs,
    Outliers,
    Grabs,
    Record,
    Process,
}

/// The strip: every screen of design doc 6.3, with the milestone the ones not made yet come with.
const STRIP: [(&str, Result<Screen, &str>); 9] = [
    ("振り分け", Ok(Screen::Sort)),
    ("人物", Ok(Screen::People)),
    ("フォルダの役割", Ok(Screen::Roles)),
    ("統合候補", Ok(Screen::Pairs)),
    ("混入候補", Ok(Screen::Outliers)),
    ("切り抜き", Ok(Screen::Grabs)),
    ("検索", Err("M4")),
    ("記録", Ok(Screen::Record)),
    ("処理", Ok(Screen::Process)),
];

pub struct MainWindow {
    session: Entity<Session>,
    pub screen: Screen,
    pub sort: Entity<SortScreen>,
    everyone: Entity<Everyone>,
    pub people: Entity<PeopleScreen>,
    pub roles: Entity<RolesScreen>,
    pub pairs: Entity<PairsScreen>,
    pub outliers: Entity<OutliersScreen>,
    pub grabs: Entity<GrabsScreen>,
    pub record: Entity<RecordScreen>,
    pub process: Entity<ProcessScreen>,
    focus: FocusHandle,
    _subs: Vec<gpui::Subscription>,
}

impl MainWindow {
    pub fn new(session: Entity<Session>, window: &mut Window, cx: &mut Context<Self>) -> Self {
        let sort = cx.new(|cx| SortScreen::new(session.clone(), cx));
        let everyone = cx.new(|cx| Everyone::new(session.clone(), cx));
        let people = cx.new(|cx| PeopleScreen::new(session.clone(), everyone.clone(), window, cx));
        let pairs = cx.new(|cx| PairsScreen::new(session.clone(), everyone.clone(), cx));
        let outliers = cx.new(|cx| OutliersScreen::new(session.clone(), everyone.clone(), cx));
        let grabs = cx.new(|cx| GrabsScreen::new(session.clone(), cx));
        let roles = cx.new(|cx| RolesScreen::new(session.clone(), cx));
        let record = cx.new(|cx| RecordScreen::new(session.clone(), cx));
        let process = cx.new(|cx| ProcessScreen::new(session.clone(), cx));
        let sub = cx.observe(&session, |_, _, cx| cx.notify());
        let open = cx.subscribe_in(
            &session,
            window,
            |this, _, ev: &SessionEvent, window, cx| match ev {
                SessionEvent::OpenInMain(key) => {
                    this.show(Screen::Sort, window, cx);
                    this.sort.update(cx, |s, cx| s.open_folder(key, cx));
                    window.activate_window();
                }
            },
        );
        let mut m = MainWindow {
            session,
            screen: Screen::Process,
            sort,
            everyone,
            people,
            roles,
            pairs,
            outliers,
            grabs,
            record,
            process,
            focus: cx.focus_handle(),
            _subs: vec![sub, open],
        };
        m.show(Screen::Process, window, cx);
        m
    }

    /// Keeps a subscription as long as the window (e.g. the one that remembers its position).
    pub fn keep(&mut self, sub: Option<gpui::Subscription>) {
        self._subs.extend(sub);
    }

    pub fn show(&mut self, screen: Screen, window: &mut Window, cx: &mut Context<Self>) {
        self.screen = screen;
        let needed = matches!(screen, Screen::People | Screen::Pairs | Screen::Outliers);
        self.everyone.update(cx, |e, cx| e.set_shown(needed, cx));
        let focus = match screen {
            Screen::Sort => self.sort.focus_handle(cx),
            Screen::People => self.people.focus_handle(cx),
            Screen::Roles => self.roles.focus_handle(cx),
            Screen::Pairs => {
                self.pairs.update(cx, |p, cx| p.opened(cx));
                self.pairs.focus_handle(cx)
            }
            Screen::Outliers => {
                self.outliers.update(cx, |o, cx| o.opened(cx));
                self.outliers.focus_handle(cx)
            }
            Screen::Grabs => {
                self.grabs.update(cx, |g, cx| g.opened(cx));
                self.grabs.focus_handle(cx)
            }
            Screen::Record => {
                self.record.update(cx, |r, cx| r.opened(cx));
                self.record.focus_handle(cx)
            }
            Screen::Process => self.process.focus_handle(cx),
        };
        window.focus(&focus, cx);
        cx.notify();
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if !k.modifiers.control {
            return;
        }
        let Ok(n) = k.key.parse::<usize>() else {
            return;
        };
        if let Some((_, Ok(screen))) = n.checked_sub(1).and_then(|i| STRIP.get(i)) {
            self.show(*screen, window, cx);
            cx.stop_propagation();
        }
    }
}

impl Focusable for MainWindow {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for MainWindow {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let s = self.session.read(cx);
        let ask_real = s.migrated && !s.dry_moves && !s.moves_confirmed;
        let dry = s.dry_moves;
        let mut band: Vec<String> = s.running_jobs().map(|j| job_lines(j).join("　")).collect();
        if let Some(c) = s.chain.as_ref().filter(|c| c.running()) {
            band.insert(0, format!("{} {}/{}", c.title, c.at + 1, c.steps.len()));
        }
        let n_waiting = s.jobs.iter().filter(|j| j.waiting()).count();
        if n_waiting > 0 {
            band.push(format!("順番待ち {n_waiting} 件"));
        }
        let band = (!band.is_empty()).then(|| band.join(" ／ "));
        let note = s.note.clone();
        let n_files = s.index.len();
        let strip = STRIP.iter().enumerate().map(|(i, (name, what))| {
            let current = *what == Ok(self.screen);
            let item = div()
                .id(("screen", i))
                .px_2()
                .py_1()
                .text_sm()
                .when(current, |d| d.bg(theme::selected()));
            match what {
                Ok(screen) => {
                    let screen = *screen;
                    item.cursor_pointer()
                        .when(!current, |d| d.hover(|h| h.bg(theme::line())))
                        .on_click(
                            cx.listener(move |this, _, window, cx| this.show(screen, window, cx)),
                        )
                        .child(name.to_string())
                        .into_any_element()
                }
                Err(when) => item
                    .text_color(gpui::rgb(0x666666))
                    .child(format!("{name}（{when}）"))
                    .into_any_element(),
            }
        });
        div()
            .id("main")
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .size_full()
            .flex()
            .flex_col()
            .bg(theme::bg())
            .text_color(theme::text())
            .when(dry, |d| {
                d.child(div().px_2().py_1().text_sm().bg(gpui::rgb(0x3e2f10)).text_color(theme::warn()).child(
                    "--dry-moves: ファイルは動かしません。移動は計画を出すだけで、記録にも書きません",
                ))
            })
            .when(ask_real, |d| {
                d.child(
                    div()
                        .px_2()
                        .py_1()
                        .flex()
                        .flex_row()
                        .items_center()
                        .gap_2()
                        .bg(gpui::rgb(0x3e2f10))
                        .text_sm()
                        .text_color(theme::warn())
                        .child("この DB は移行のリハーサルで作ったものです。いまはファイルを動かしません（計画だけ）")
                        .child(theme::button(
                            "confirm-real",
                            "実際に動かす",
                            true,
                            cx.listener(|this, _, _, cx| {
                                this.session.update(cx, |s, cx| s.confirm_real_moves(cx))
                            }),
                        )),
                )
            })
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .flex()
                    .flex_row()
                    .child(
                        div()
                            .w(px(150.))
                            .h_full()
                            .flex()
                            .flex_col()
                            .bg(theme::panel())
                            .border_r_1()
                            .border_color(theme::line())
                            .children(strip)
                            .child(div().flex_1())
                            .child(
                                div()
                                    .p_2()
                                    .text_xs()
                                    .text_color(theme::dim())
                                    .child(format!("振り分けるファイル {n_files} 件")),
                            ),
                    )
                    .child(div().flex_1().min_w_0().h_full().map(|d| match self.screen {
                        Screen::Sort => d.child(self.sort.clone()),
                        Screen::People => d.child(self.people.clone()),
                        Screen::Roles => d.child(self.roles.clone()),
                        Screen::Pairs => d.child(self.pairs.clone()),
                        Screen::Outliers => d.child(self.outliers.clone()),
                        Screen::Grabs => d.child(self.grabs.clone()),
                        Screen::Record => d.child(self.record.clone()),
                        Screen::Process => d.child(self.process.clone()),
                    })),
            )
            .child(
                div()
                    .h(px(22.))
                    .px_2()
                    .flex()
                    .flex_row()
                    .items_center()
                    .gap_3()
                    .border_t_1()
                    .border_color(theme::line())
                    .text_xs()
                    .text_color(theme::dim())
                    .child("Ctrl+1〜9 画面")
                    .when_some(band, |d, b| d.child(div().text_color(theme::accent()).child(b)))
                    .when_some(note, |d, n| {
                        d.child(
                            div()
                                .text_color(if n.error { theme::bad() } else { theme::good() })
                                .child(n.text),
                        )
                    }),
            )
    }
}

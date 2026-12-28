//! The main window's frame (design doc 6.3, M1 plan 1.16): the screens on a narrow strip at the left, the
//! chosen screen on the right, and a thin band at the bottom with the worker's progress and the last move.
//!
//! Keys: `Ctrl+1` … `Ctrl+9` choose a screen (in the strip's order), `Ctrl+0` opens and closes the watch window.

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, Window, div, prelude::*, px,
};

use crate::everyone::Everyone;
use crate::grabs::GrabsScreen;
use crate::keys::repeats;
use crate::outliers::OutliersScreen;
use crate::pairs::PairsScreen;
use crate::people::PeopleScreen;
use crate::process::{ProcessScreen, job_lines};
use crate::record::RecordScreen;
use crate::roles::RolesScreen;
use crate::search::SearchScreen;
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
    Search,
    Record,
    Process,
}

/// The strip: every screen of design doc 6.3.
const STRIP: [(&str, Screen); 9] = [
    ("振り分け", Screen::Sort),
    ("人物", Screen::People),
    ("フォルダの役割", Screen::Roles),
    ("統合候補", Screen::Pairs),
    ("混入候補", Screen::Outliers),
    ("切り抜き", Screen::Grabs),
    ("検索", Screen::Search),
    ("記録", Screen::Record),
    ("処理", Screen::Process),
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
    pub search: Entity<SearchScreen>,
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
        let search = cx.new(|cx| SearchScreen::new(session.clone(), everyone.clone(), cx));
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
                SessionEvent::OpenPerson(id) => {
                    this.show(Screen::People, window, cx);
                    this.people
                        .update(cx, |p, cx| p.show_person(*id, window, cx));
                }
                SessionEvent::ToggleWatch => {}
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
            search,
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
        let needed = matches!(
            screen,
            Screen::People | Screen::Pairs | Screen::Outliers | Screen::Search
        );
        self.everyone.update(cx, |e, cx| e.set_shown(needed, cx));
        if screen != Screen::Grabs {
            self.grabs.update(cx, |g, _| g.hide());
        }
        if screen != Screen::Roles {
            self.roles.update(cx, |r, _| r.hide());
        }
        if screen != Screen::Record {
            self.record.update(cx, |r, _| r.hide());
        }
        let grids = [
            (Screen::Sort, self.sort.read(cx).grid.clone()),
            (Screen::People, self.people.read(cx).grid.clone()),
            (Screen::Outliers, self.outliers.read(cx).grid.clone()),
            (Screen::Grabs, self.grabs.read(cx).grid.clone()),
            (Screen::Search, self.search.read(cx).grid.clone()),
        ];
        for (of, grid) in grids {
            if of != screen {
                grid.update(cx, |g, cx| g.let_go(window, cx));
            }
        }
        let focus = match screen {
            Screen::Sort => self.sort.focus_handle(cx),
            Screen::People => self.people.focus_handle(cx),
            Screen::Roles => {
                self.roles.update(cx, |r, cx| r.opened(cx));
                self.roles.focus_handle(cx)
            }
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
            Screen::Search => self.search.focus_handle(cx),
            Screen::Record => {
                self.record.update(cx, |r, cx| r.opened(cx));
                self.record.focus_handle(cx)
            }
            Screen::Process => self.process.focus_handle(cx),
        };
        window.focus(&focus, cx);
        cx.notify();
    }

    /// What is left to decide about on `screen`, beside its name.
    pub fn left(&self, screen: Screen, cx: &App) -> Option<String> {
        let s = self.session.read(cx);
        let (n, unit) = match screen {
            Screen::Sort => (s.index.n_candidate_folders(), "か所"),
            Screen::Roles => (s.left.roles, "か所"),
            Screen::Pairs => (s.pairs_left(), "組"),
            Screen::Outliers => (s.outliers_left(), "件"),
            Screen::Grabs => (s.left.grabs, "組"),
            _ => return None,
        };
        (n > 0).then(|| format!("{n} {unit}"))
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if !k.modifiers.control {
            return;
        }
        let Ok(n) = k.key.parse::<usize>() else {
            return;
        };
        if n == 0 {
            // held down, it would open and close the window again and again
            if !repeats(ev) {
                self.session.update(cx, |s, cx| s.toggle_watch(cx));
            }
            cx.stop_propagation();
        } else if let Some((_, screen)) = n.checked_sub(1).and_then(|i| STRIP.get(i)) {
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
        let dry = s.dry_moves;
        let notice = s.notice();
        let can_run = s.worker.is_some();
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
        let strip = STRIP.iter().enumerate().map(|(i, (name, screen))| {
            let screen = *screen;
            let left = self.left(screen, cx);
            let current = screen == self.screen;
            div()
                .id(("screen", i))
                .px_2()
                .py_1()
                .flex()
                .flex_row()
                .items_center()
                .justify_between()
                .text_sm()
                .cursor_pointer()
                .map(|d| {
                    if current {
                        d.bg(theme::selected())
                    } else {
                        d.hover(|h| h.bg(theme::line()))
                    }
                })
                .on_click(cx.listener(move |this, _, window, cx| this.show(screen, window, cx)))
                .child(name.to_string())
                .when_some(left, |d, t| {
                    d.child(div().text_xs().text_color(theme::dim()).child(t))
                })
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
            .when_some(notice, |d, line| {
                d.child(
                    div()
                        .px_2()
                        .py_1()
                        .flex()
                        .flex_row()
                        .items_center()
                        .gap_2()
                        .bg(theme::panel())
                        .text_sm()
                        .text_color(theme::warn())
                        .child(line)
                        .child(theme::button(
                            "nightly-run",
                            "いま全部まとめて流す",
                            can_run,
                            cx.listener(|this, _, _, cx| {
                                this.session.update(cx, |s, cx| s.start_all(cx))
                            }),
                        ))
                        .child(theme::button(
                            "nightly-close",
                            "閉じる",
                            true,
                            cx.listener(|this, _, _, cx| {
                                this.session.update(cx, |s, cx| s.close_notice(cx))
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
                            .child(div().p_2().child(theme::button(
                                "watch",
                                "小窓",
                                true,
                                cx.listener(|this, _, _, cx| {
                                    this.session.update(cx, |s, cx| s.toggle_watch(cx))
                                }),
                            ))),
                    )
                    .child(div().flex_1().min_w_0().h_full().map(|d| match self.screen {
                        Screen::Sort => d.child(self.sort.clone()),
                        Screen::People => d.child(self.people.clone()),
                        Screen::Roles => d.child(self.roles.clone()),
                        Screen::Pairs => d.child(self.pairs.clone()),
                        Screen::Outliers => d.child(self.outliers.clone()),
                        Screen::Grabs => d.child(self.grabs.clone()),
                        Screen::Search => d.child(self.search.clone()),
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
                    .child("Ctrl+1〜9 画面　Ctrl+0 小窓")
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

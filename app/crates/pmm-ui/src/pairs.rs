//! The 統合候補 screen (design doc 6.3; M3 plan 3.10): two persons who may be the same one, a pair at a time, with the
//! faces that stand for each one above the other's. Pairs merged already whose files still wait to be moved come
//! first, then the most alike.
//!
//! The order is made when the screen is opened and kept while it is shown. A pair decided about leaves, and the next
//! one takes its place; taken back, it is where it was.
//!
//! Keys: `←` `→` `Home` `End` go from pair to pair. `Y` they are the same person (asks which one stays, then merges;
//! of a pair that waits, moves what is left), `N` they are different people (never a pair again; of a pair that waits,
//! takes the merge back), `S` passes the pair over until the app is closed, `V` shows those passed over too (`S` takes
//! that back there), `Enter` opens the folders of both, `Ctrl+Z` takes the last of `Y` `N` `S` back.

use std::collections::HashSet;
use std::path::PathBuf;
use std::sync::Arc;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, Subscription, Window, div,
    prelude::*,
};

use pmm_domain::roster::{Pair, Roster, Side};

use crate::everyone::{Everyone, FACES_KEPT, open_in_explorer};
use crate::faces::{FaceCache, face_box};
use crate::keys::repeats;
use crate::merge_box::{MergeBox, MergeEvent, folder};
use crate::session::{Named, PersonOp, Session, Written};
use crate::theme;

/// eight in a row fit the window as it first opens
const FACE_SHOWN: f32 = 108.;
/// Faces shown of each person.
const FACES: usize = 8;

pub struct PairsScreen {
    session: Entity<Session>,
    everyone: Entity<Everyone>,
    roster: Arc<Roster>,
    /// [`Everyone::version`] of `roster`
    version: u64,
    /// [`Session::passed_pairs`] as last taken in
    passed: Arc<HashSet<(i64, i64)>>,
    /// every pair seen since the order was made ([`Pair::key`]), in that order
    order: Vec<(i64, i64)>,
    /// the pairs to go through
    listed: Vec<(i64, i64)>,
    /// put them in order again with the next reading
    reorder: bool,
    selected: Option<(i64, i64)>,
    /// `V`: those passed over are shown too
    with_passed: bool,
    faces: Entity<FaceCache>,
    focus: FocusHandle,
    asking: Option<(Entity<MergeBox>, Subscription)>,
    /// what `Enter` asked Explorer to show last
    pub opened: Vec<PathBuf>,
    _subs: Vec<Subscription>,
}

impl PairsScreen {
    pub fn new(
        session: Entity<Session>,
        everyone: Entity<Everyone>,
        cx: &mut Context<Self>,
    ) -> Self {
        let faces = everyone.read(cx).faces.clone();
        let subs = vec![
            cx.observe(&session, |this: &mut Self, s, cx| {
                let passed = s.read(cx).passed_pairs.clone();
                if passed != this.passed {
                    this.passed = passed;
                    this.apply();
                }
                cx.notify();
            }),
            cx.observe(&everyone, |this: &mut Self, e, cx| {
                let (version, roster) = (e.read(cx).version, e.read(cx).roster.clone());
                if version != this.version {
                    this.version = version;
                    this.roster = roster;
                    this.apply();
                }
                cx.notify();
            }),
            cx.observe(&faces, |_, _, cx| cx.notify()),
        ];
        PairsScreen {
            session,
            everyone,
            roster: Arc::default(),
            version: 0,
            passed: Arc::default(),
            order: Vec::new(),
            listed: Vec::new(),
            reorder: true,
            selected: None,
            with_passed: false,
            faces,
            focus: cx.focus_handle(),
            asking: None,
            opened: Vec::new(),
            _subs: subs,
        }
    }

    /// The main window shows the screen: the pairs are put in order again.
    pub fn opened(&mut self, cx: &mut Context<Self>) {
        self.reorder = true;
        self.apply();
        // the database may be read again now: that reading decides the order
        self.reorder = self.everyone.read(cx).loading;
    }

    /// Takes in what was read or passed over: the pair shown stays, or the one now in its place is shown.
    fn apply(&mut self) {
        let at = self.at().unwrap_or(0);
        let now: HashSet<(i64, i64)> = self.roster.pairs.iter().map(Pair::key).collect();
        if self.reorder {
            self.order.clear();
        }
        self.reorder = false;
        let known: HashSet<(i64, i64)> = self.order.iter().copied().collect();
        let new = self.roster.pairs.iter().map(Pair::key);
        self.order.extend(new.filter(|k| !known.contains(k)));
        self.listed = self
            .order
            .iter()
            .filter(|k| now.contains(k) && (self.with_passed || !self.passed.contains(k)))
            .copied()
            .collect();
        if self.at().is_none() {
            let last = self.listed.len().saturating_sub(1);
            self.selected = self.listed.get(at.min(last)).copied();
        }
    }

    /// The shown pair's place in the list.
    pub fn at(&self) -> Option<usize> {
        let key = self.selected?;
        self.listed.iter().position(|k| *k == key)
    }

    /// The pairs to go through, as names.
    pub fn listed(&self) -> Vec<(String, String)> {
        let pairs = self.listed.iter().filter_map(|k| self.find(*k));
        pairs
            .map(|p| (p.a.name.clone(), p.b.name.clone()))
            .collect()
    }

    fn find(&self, key: (i64, i64)) -> Option<&Pair> {
        self.roster.pairs.iter().find(|p| p.key() == key)
    }

    /// The pair shown.
    pub fn pair(&self) -> Option<&Pair> {
        self.find(self.selected?)
    }

    /// The box that asks before merging.
    pub fn asking(&self) -> Option<&Entity<MergeBox>> {
        self.asking.as_ref().map(|(b, _)| b)
    }

    fn step(&mut self, by: isize, cx: &mut Context<Self>) {
        if let Some(last) = self.listed.len().checked_sub(1) {
            let at = self.at().unwrap_or(0).saturating_add_signed(by).min(last);
            self.selected = Some(self.listed[at]);
            cx.notify();
        }
    }

    pub fn toggle_passed(&mut self, cx: &mut Context<Self>) {
        self.with_passed = !self.with_passed;
        self.apply();
        cx.notify();
    }

    /// `Y`: asks which of the two stays; when they are merged already, moves what is left.
    pub fn same(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(p) = self.pair().cloned() else {
            return;
        };
        if let Some(why) = self.session.read(cx).moves_blocked() {
            self.session.update(cx, |s, cx| s.say(why, true, cx));
            return;
        }
        if p.likeness.is_none() {
            self.merge((&p.a).into(), (&p.b).into(), true, cx);
            return;
        }
        let ask = cx.new(|cx| MergeBox::new(p.a, p.b, self.faces.clone(), cx));
        window.focus(&ask.focus_handle(cx), cx);
        let sub = cx.subscribe_in(&ask, window, |this, _, ev: &MergeEvent, window, cx| {
            this.asking = None;
            window.focus(&this.focus, cx);
            if let MergeEvent::Merge { keep, away } = ev {
                this.merge(keep.clone(), away.clone(), false, cx);
            }
            cx.notify();
        });
        self.asking = Some((ask, sub));
        cx.notify();
    }

    fn merge(&self, keep: Named, away: Named, decided: bool, cx: &mut Context<Self>) {
        let who = keep.name.clone();
        let op = PersonOp::Merge {
            keep,
            away,
            decided,
        };
        self.session.update(cx, |s, cx| s.person_op(op, who, cx));
    }

    /// `N`: they are different people; when they are merged already, that is taken back.
    pub fn different(&mut self, cx: &mut Context<Self>) {
        let Some(p) = self.pair() else {
            return;
        };
        let (a, b): (Named, Named) = ((&p.a).into(), (&p.b).into());
        let d = if p.likeness.is_some() {
            Written::Different { a, b }
        } else {
            Written::Merged {
                away: b,
                into: a,
                on: false,
            }
        };
        self.session.update(cx, |s, cx| s.decide(d, cx));
    }

    /// `S`: passes the pair over, or takes that back.
    pub fn pass(&mut self, cx: &mut Context<Self>) {
        if let Some(key) = self.selected {
            let on = !self.passed.contains(&key);
            self.session
                .update(cx, |s, cx| s.set_passed_pair(key, on, cx));
        }
    }

    pub fn undo_last(&mut self, cx: &mut Context<Self>) {
        self.session.update(cx, |s, cx| s.undo_last(cx));
    }

    /// `Enter`: the folders of both, in Explorer.
    pub fn open(&mut self, cx: &mut Context<Self>) {
        let homes: Vec<(String, String)> = self
            .pair()
            .into_iter()
            .flat_map(|p| [p.a.home.clone(), p.b.home.clone()])
            .flatten()
            .collect();
        self.opened = homes
            .iter()
            .filter_map(|(root, rel)| open_in_explorer(&self.session, root, rel, false, cx))
            .collect();
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if k.modifiers.alt || self.asking.is_some() {
            return;
        }
        if repeats(ev) {
            cx.stop_propagation();
            return;
        }
        match (k.modifiers.control, k.key.as_str()) {
            (true, "z") => self.undo_last(cx),
            (true, _) => return,
            (_, "left") => self.step(-1, cx),
            (_, "right") => self.step(1, cx),
            (_, "home") => self.step(isize::MIN, cx),
            (_, "end") => self.step(isize::MAX, cx),
            (_, "y") => self.same(window, cx),
            (_, "n") => self.different(cx),
            (_, "s") => self.pass(cx),
            (_, "v") => self.toggle_passed(cx),
            (_, "enter") => self.open(cx),
            _ => return,
        }
        cx.stop_propagation();
    }

    /// The faces shown of the pair at `at`.
    fn faces_at(&self, at: usize) -> Vec<i64> {
        let p = self.listed.get(at).and_then(|k| self.find(*k));
        p.into_iter()
            .flat_map(|p| [&p.a, &p.b])
            .flat_map(|s| s.faces.iter().take(FACES).copied())
            .collect()
    }

    /// One person: who they are, and their faces in a row (`framed`: the first is the one most like the other's).
    fn side(&self, p: &Side, label: &str, framed: bool, cx: &App) -> gpui::Div {
        let faces = self.faces.read(cx);
        let strip = p.faces.iter().take(FACES).enumerate().map(|(i, id)| {
            div()
                .border_2()
                .border_color(if framed && i == 0 {
                    theme::accent()
                } else {
                    theme::bg()
                })
                .child(face_box(faces.get(*id), FACE_SHOWN))
        });
        div()
            .p_2()
            .flex()
            .flex_col()
            .gap_1()
            .child(
                div()
                    .flex()
                    .flex_row()
                    .items_center()
                    .gap_2()
                    .child(div().flex_none().child(p.name.clone()))
                    .child(
                        div()
                            .flex_none()
                            .text_sm()
                            .child(format!("{} 件", p.n_files)),
                    )
                    .when(!label.is_empty(), |d| {
                        d.child(
                            div()
                                .flex_none()
                                .text_xs()
                                .text_color(theme::warn())
                                .child(label.to_owned()),
                        )
                    })
                    .child(
                        div()
                            .min_w_0()
                            .truncate()
                            .text_xs()
                            .text_color(theme::dim())
                            .child(folder(&p.home)),
                    ),
            )
            .child(
                div()
                    .flex()
                    .flex_row()
                    .flex_wrap()
                    .gap_1()
                    .children(strip)
                    .when(p.faces.is_empty(), |d| {
                        d.text_sm()
                            .text_color(theme::dim())
                            .child("この人の顔はありません（「候補作り」で選びます）")
                    }),
            )
    }
}

impl Focusable for PairsScreen {
    fn focus_handle(&self, cx: &App) -> FocusHandle {
        match &self.asking {
            Some((b, _)) => b.focus_handle(cx),
            None => self.focus.clone(),
        }
    }
}

impl Render for PairsScreen {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        // the next pair's too, so → shows them at once
        let shown: Vec<i64> = self
            .at()
            .into_iter()
            .flat_map(|at| [self.faces_at(at), self.faces_at(at + 1)].concat())
            .collect();
        self.faces.update(cx, |f, cx| {
            f.want(shown.iter().copied(), cx);
            f.trim(&shown, FACES_KEPT, window);
        });
        let (loading, error) = {
            let e = self.everyone.read(cx);
            (e.loading, e.error.clone())
        };
        let pairs = &self.roster.pairs;
        let n_passed = pairs
            .iter()
            .filter(|p| self.passed.contains(&p.key()))
            .count();
        let nobody = if !self.listed.is_empty() || error.is_some() {
            None
        } else if loading && self.roster.people.is_empty() {
            Some("読んでいます…")
        } else if n_passed > 0 {
            Some("残りはありません。見送ったものは V で出せます")
        } else {
            Some("統合候補はありません。候補は「処理」の「候補作り」で探します")
        };
        let s = self.session.read(cx);
        let stale = s.stale_candidates();
        let free = s.moves_blocked().is_none();
        let sure = s.settings.people.propose_threshold;
        let pair = self.pair();
        let waits = pair.is_some_and(|p| p.likeness.is_none());
        let passed = self.selected.is_some_and(|k| self.passed.contains(&k));
        let on = pair.is_some();
        let place = self.at().map_or("0 組".to_owned(), |at| {
            format!("{} / {} 組", at + 1, self.listed.len())
        });
        let line = pair.map(|p| match p.likeness {
            None => (
                "統合済み・移動待ち。下の人の中身の一部か全部を、まだ移せていません".to_owned(),
                theme::warn(),
            ),
            Some(l) => {
                let (word, color) = if l.score >= sure {
                    ("", theme::text())
                } else {
                    ("　要注意（あまり似ていません）", theme::warn())
                };
                let t = format!(
                    "似ている度合い {:.2}　代表の顔 {} 枚のうち {} 枚が似ている（枠は一番似た 2 枚）{word}",
                    l.score, l.n_reps, l.n_matched
                );
                (t, color)
            }
        });
        let buttons = div()
            .flex()
            .flex_row()
            .flex_wrap()
            .gap_2()
            .px_2()
            .child(theme::button(
                "pair-same",
                if waits {
                    "残りを移す (Y)"
                } else {
                    "同じ人 (Y)"
                },
                free && on,
                cx.listener(|p, _, window, cx| p.same(window, cx)),
            ))
            .child(theme::button(
                "pair-different",
                if waits {
                    "統合をやめる (N)"
                } else {
                    "別人 (N)"
                },
                free && on,
                cx.listener(|p, _, _, cx| p.different(cx)),
            ))
            .child(theme::button(
                "pair-pass",
                if passed {
                    "見送りを戻す (S)"
                } else {
                    "見送り (S)"
                },
                on,
                cx.listener(|p, _, _, cx| p.pass(cx)),
            ))
            .child(theme::button(
                "pair-undo",
                "元に戻す (Ctrl+Z)",
                free,
                cx.listener(|p, _, _, cx| p.undo_last(cx)),
            ));
        let (a, b) = if waits {
            ("残した人", "まとめた人")
        } else {
            ("", "")
        };
        let body = pair.map(|p| {
            div()
                .id("pair")
                .flex_1()
                .min_h_0()
                .overflow_y_scroll()
                .child(self.side(&p.a, a, !waits, cx))
                .child(
                    self.side(&p.b, b, !waits, cx)
                        .border_t_1()
                        .border_color(theme::line()),
                )
        });
        div()
            .id("pairs")
            .relative()
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .size_full()
            .flex()
            .flex_col()
            .child(
                div()
                    .flex()
                    .flex_row()
                    .items_center()
                    .gap_2()
                    .p_2()
                    .text_sm()
                    .child(theme::button(
                        "pair-before",
                        "←",
                        self.at().is_some_and(|at| at > 0),
                        cx.listener(|p, _, _, cx| p.step(-1, cx)),
                    ))
                    .child(place)
                    .child(theme::button(
                        "pair-after",
                        "→",
                        self.at().is_some_and(|at| at + 1 < self.listed.len()),
                        cx.listener(|p, _, _, cx| p.step(1, cx)),
                    ))
                    .when(passed, |d| {
                        d.child(div().text_color(theme::dim()).child("見送り"))
                    })
                    .when(n_passed > 0, |d| {
                        d.child(theme::button(
                            "pair-passed",
                            if self.with_passed {
                                format!("見送った {n_passed} 組を隠す (V)")
                            } else {
                                format!("見送った {n_passed} 組も出す (V)")
                            },
                            true,
                            cx.listener(|p, _, _, cx| p.toggle_passed(cx)),
                        ))
                    })
                    .when_some(stale, |d, t| {
                        d.child(div().text_xs().text_color(theme::warn()).child(t))
                    }),
            )
            .when_some(error, |d, e| {
                d.child(div().p_2().text_sm().text_color(theme::bad()).child(e))
            })
            .when_some(line, |d, (t, color)| {
                d.child(div().px_2().pb_1().text_sm().text_color(color).child(t))
            })
            .when(on, |d| d.child(buttons))
            .when_some(nobody, |d, t| {
                d.child(div().p_2().text_sm().text_color(theme::dim()).child(t))
            })
            .map(|d| match body {
                Some(b) => d.child(b),
                None => d.child(div().flex_1()),
            })
            .child(theme::key_hints(&[
                ("←→", "前後の組"),
                ("Y", "同じ人（統合）"),
                ("N", "別人"),
                ("S", "見送り"),
                ("V", "見送ったものも出す"),
                ("Enter", "2 人のフォルダを開く"),
                ("Ctrl+Z", "元に戻す"),
            ]))
            .children(self.asking().cloned())
    }
}

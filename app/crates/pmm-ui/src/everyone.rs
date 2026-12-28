//! Everyone with a folder, as the 人物, 統合候補 and 混入候補 screens share them: read at once, on the background
//! executor, and only while one of those screens is shown. Also what both draw and say about a person.

use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use gpui::{App, Context, Div, Entity, RenderImage, Stateful, Subscription, div, prelude::*, px};

use pmm_core::paths::join;
use pmm_db::people::Outlier;
use pmm_domain::roster::{Entry, Roster};

use crate::faces::{FaceCache, face_box};
use crate::session::Session;
use crate::theme;

const ROW_HEIGHT: f32 = 56.;
const FACE_SHOWN: f32 = 48.;
/// The most faces kept in memory (about 100 KB each).
pub const FACES_KEPT: usize = 600;

pub struct Everyone {
    session: Entity<Session>,
    pub roster: Arc<Roster>,
    /// raised with every new `roster`
    pub version: u64,
    pub faces: Entity<FaceCache>,
    /// a screen that needs it is the one shown
    shown: bool,
    /// the session's generation the roster was asked for at (`None`: never)
    read_at: Option<u64>,
    /// raised by every read asked for: one that still waits for the connection is not made when a newer one is
    asked: Arc<AtomicU64>,
    pub loading: bool,
    pub error: Option<String>,
    _sub: Subscription,
}

impl Everyone {
    pub fn new(session: Entity<Session>, cx: &mut Context<Self>) -> Self {
        Everyone {
            roster: Arc::default(),
            version: 0,
            faces: cx.new(|cx| FaceCache::new(session.clone(), cx)),
            shown: false,
            read_at: None,
            asked: Arc::default(),
            loading: false,
            error: None,
            _sub: cx.observe(&session, |this: &mut Self, _, cx| this.read_if_behind(cx)),
            session,
        }
    }

    pub fn set_shown(&mut self, shown: bool, cx: &mut Context<Self>) {
        self.shown = shown;
        self.read_if_behind(cx);
    }

    /// Reads everyone again if the database may have changed since.
    fn read_if_behind(&mut self, cx: &mut Context<Self>) {
        let s = self.session.read(cx);
        let now = s.generation;
        if !self.shown || self.read_at == Some(now) {
            return;
        }
        self.read_at = Some(now);
        self.loading = true;
        let (ro, settings) = (s.ro_long(), s.settings.clone());
        let asked = self.asked.clone();
        let nth = asked.fetch_add(1, Ordering::Relaxed) + 1;
        let work = cx.background_executor().spawn(async move {
            let conn = ro.lock().unwrap();
            if asked.load(Ordering::Relaxed) != nth {
                return None;
            }
            let rows = pmm_domain::roster::read(&conn, &settings);
            // the connection is free again: the rest needs no database
            drop(conn);
            Some(rows.map(Roster::new))
        });
        cx.spawn(async move |this, cx| {
            let Some(got) = work.await else {
                return; // a later reading is on its way
            };
            let _ = this.update(cx, |e, cx| {
                if e.read_at != Some(now) {
                    return; // a later reading is on its way
                }
                e.loading = false;
                match got {
                    Ok(r) => {
                        e.error = None;
                        e.roster = Arc::new(r);
                        e.version += 1;
                    }
                    Err(err) => e.error = Some(format!("人物を読めません: {err}")),
                }
                cx.notify();
            });
        })
        .detach();
        cx.notify();
    }
}

pub fn find(roster: &Roster, person: i64) -> Option<&Entry> {
    roster.people.iter().find(|p| p.id == person)
}

/// What the notes call a person.
pub fn called(roster: &Roster, person: i64) -> String {
    find(roster, person).map_or_else(|| format!("人物 {person}"), |p| p.name.clone())
}

/// Why a file may be someone else's.
pub fn why(roster: &Roster, o: &Outlier) -> String {
    let own = o
        .own_score
        .map_or("この人とは比べられません".to_owned(), |s| {
            format!("この人とは {s:.2}")
        });
    match o.other {
        Some((id, score)) => {
            let name = find(roster, id).map_or("別の人物", |p| p.name.as_str());
            format!("混入候補: {name} のほうが似ています（{score:.2}・{own}）")
        }
        None => format!("混入候補: この人らしくありません（{own}）"),
    }
}

/// A person's row in a list: their face, name and category, with `right` at the end. The screen adds the click.
pub fn person_row(
    row: usize,
    p: &Entry,
    face: Option<Arc<RenderImage>>,
    selected: bool,
    right: Div,
) -> Stateful<Div> {
    div()
        .id(("person", row))
        .w_full()
        .h(px(ROW_HEIGHT))
        .pl_2()
        .pr(px(theme::SCROLLBAR))
        .flex()
        .flex_row()
        .items_center()
        .gap_2()
        .cursor_pointer()
        .map(|d| {
            if selected {
                d.bg(theme::selected())
            } else {
                d.hover(|h| h.bg(theme::line()))
            }
        })
        .child(face_box(face, FACE_SHOWN))
        .child(
            div()
                .flex_1()
                .min_w_0()
                .child(div().text_sm().truncate().child(p.name.clone()))
                .child(
                    div()
                        .text_xs()
                        .truncate()
                        .text_color(theme::dim())
                        .child(p.category.clone()),
                ),
        )
        .child(right.flex_none().flex().flex_col().items_end().text_xs())
}

/// Shows a file in its folder (`file`), or a folder, in Explorer. `None`: its root is not in the settings.
pub fn open_in_explorer(
    session: &Entity<Session>,
    root: &str,
    rel: &str,
    file: bool,
    cx: &mut App,
) -> Option<PathBuf> {
    let base = session.read(cx).settings.root(root)?.path.clone();
    let path = PathBuf::from(join(&base, rel));
    if !file {
        cx.open_with_system(&path);
    } else if !cfg!(test) {
        // (GPUI's test platform has no reveal_path)
        cx.reveal_path(&path);
    }
    Some(path)
}

//! `X` on the 人物 and 混入候補 screens: the questions about where files taken out of a person's folder go (design doc
//! 2.4): the folder for files whose person is not known, a new person (their name, then the category folder), or
//! another person. The screen keeps the picker open and the files; this makes the pickers and reads the answers.

use gpui::{App, Entity, Window, prelude::*};

use pmm_core::config::{RootKind, Settings};
use pmm_core::paths::join;
use pmm_domain::people::TakeOut;
use pmm_domain::roster::{Entry, Roster};

use crate::everyone::{called, find};
use crate::picker::{Choice, NO_PLACES, Picker, PickerEvent, places};
use crate::session::Session;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum OutStep {
    /// where the files go
    To,
    /// to a new person: their name
    Name,
    /// and the category folder theirs is made in
    Place { name: String },
}

/// What an answer leads to.
pub enum Next {
    Ask(OutStep, Entity<Picker>),
    /// take them out; the name is what the note calls the place
    Run(TakeOut, String),
    Say(&'static str),
    Nothing,
}

/// The folder for files whose person is not known, as the owner sees it.
fn unsorted_label(settings: &Settings) -> Option<String> {
    let root = settings
        .roots
        .iter()
        .find(|r| r.kind == RootKind::Unsorted)?;
    Some(join(&root.name, &settings.move_.takeout_dir))
}

/// Asks where `n` files of `person` go. `likely` are the persons they look more like: they come first.
pub fn first(
    n: usize,
    person: i64,
    likely: &[i64],
    roster: &Roster,
    settings: &Settings,
    window: &mut Window,
    cx: &mut App,
) -> Entity<Picker> {
    // two may have the same name, so the category is shown too
    let line = |p: &Entry| format!("{}　（{}）", p.name, p.category);
    let can = |p: &&Entry| p.id != person && p.primary.is_some();
    let mut all: Vec<(String, Choice)> = likely
        .iter()
        .filter_map(|&id| find(roster, id).filter(can))
        .map(|p| {
            let label = format!("{}　もっと似ている人物", line(p));
            (label, Choice::Person(p.id))
        })
        .collect();
    if let Some(to) = unsorted_label(settings) {
        all.push((format!("{to}（誰か分からない）"), Choice::Unsorted));
    }
    all.push(("新しい人物…".to_owned(), Choice::NewPerson));
    let others = roster.people.iter().filter(can);
    all.extend(
        others
            .filter(|p| !likely.contains(&p.id))
            .map(|p| (line(p), Choice::Person(p.id))),
    );
    let title = format!("選んだ {n} 件を外へ出す先");
    cx.new(|cx| Picker::list(title, all, window, cx))
}

/// What the answer `ev` to `step` about `n` files leads to.
pub fn next(
    step: OutStep,
    ev: PickerEvent,
    n: usize,
    roster: &Roster,
    session: &Entity<Session>,
    window: &mut Window,
    cx: &mut App,
) -> Next {
    match (step, ev) {
        (OutStep::To, PickerEvent::Chose(Choice::Person(person))) => {
            Next::Run(TakeOut::Person(person), called(roster, person))
        }
        (OutStep::To, PickerEvent::Chose(Choice::Unsorted)) => {
            let to = unsorted_label(&session.read(cx).settings).unwrap_or_default();
            Next::Run(TakeOut::Unsorted, to)
        }
        (OutStep::To, PickerEvent::Chose(Choice::NewPerson)) => {
            let title = format!("{n} 件を移す新しい人物の名前");
            let below = "このあと、フォルダを作る分類フォルダを選びます";
            Next::Ask(
                OutStep::Name,
                cx.new(|cx| Picker::name(title, "", below, window, cx)),
            )
        }
        (OutStep::Name, PickerEvent::Named(name)) => {
            let places = places(session.read(cx));
            if places.is_empty() {
                return Next::Say(NO_PLACES);
            }
            let title = format!("「{name}」のフォルダを作る分類フォルダ");
            let picker = cx.new(|cx| Picker::list(title, places, window, cx));
            Next::Ask(OutStep::Place { name }, picker)
        }
        (OutStep::Place { name }, PickerEvent::Chose(Choice::Place(root, parent))) => {
            let who = format!("新しい人物「{name}」");
            Next::Run(TakeOut::New { root, parent, name }, who)
        }
        _ => Next::Nothing,
    }
}

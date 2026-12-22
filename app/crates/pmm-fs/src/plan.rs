//! Step 1 of design doc 6.5: the plan of a move, made before anything moves. It only reads the disk (the names
//! in each destination folder) and never writes the database, so `--dry-moves` shows a plan made here and
//! stops: nothing in `move_log` (it would mix with the start-up cleanup of `planned` rows).

use std::collections::{HashMap, HashSet};
use std::io;
use std::path::Path;

use pmm_core::config::Settings;
use pmm_core::naming::{MAX_NAME_BYTES, NUMBERING_LIMIT, name_key, numbered};
use pmm_core::paths::{normpath, path_key};

use crate::win::{MoveError, exists, io_message, not_there};
use crate::{Action, folder};

/// One file to move (or retreat) into a folder, with the sidecars that go with it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Item {
    /// [`Action::Move`] or [`Action::Retreat`]
    pub action: Action,
    pub file_id: Option<i64>,
    /// the file's absolute path
    pub src: String,
    /// the folder it goes into (made when missing)
    pub dst_dir: String,
    pub sidecars: Vec<Sidecar>,
}

/// A file named after its media file ("x.jpg.xmp", "x.srt"): it goes with it and takes the same numbering.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Sidecar {
    pub file_id: Option<i64>,
    pub src: String,
}

/// One step of a plan: one `move_log` row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Step {
    pub action: Action,
    pub file_id: Option<i64>,
    /// absolute path (the folder for `mkdir`)
    pub src: String,
    /// absolute path, after numbering (empty for `rmdir`)
    pub dst: String,
    /// a sidecar: the index of its media file's step, which must succeed first
    pub parent: Option<usize>,
}

/// An item the plan could not place; nothing of it moves.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Refused {
    pub src: String,
    pub why: String,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Plan {
    /// in order: each folder's `mkdir` comes before the moves into it, a sidecar right after its media file
    pub steps: Vec<Step>,
    pub refused: Vec<Refused>,
    /// folders to clean up afterwards when nothing but junk is left in them, besides those the steps take
    /// something out of (a merged folder that was empty from the start)
    pub clean: Vec<String>,
}

/// A name in a destination folder.
struct Entry {
    /// as the disk spells it
    name: String,
    is_dir: bool,
}

/// The names in the destination folders, by `name_key`: read from the disk once per folder, plus the names this
/// plan has handed out.
#[derive(Default)]
struct Names {
    taken: HashMap<String, HashMap<String, Entry>>,
    /// the folders this plan moves as a whole, as (`path_key` of where each goes, where it still is)
    moving: Vec<(String, String)>,
}

impl Names {
    /// Where `dir` is on the disk now: a folder the plan moves is still at its old place.
    fn now(&self, dir: &str) -> String {
        let key = path_key(dir);
        match self.moving.iter().find(|(to, _)| key.starts_with(to)) {
            // a key is as many characters as its path, and its closing separator
            Some((to, from)) => {
                let rest: String = dir.chars().skip(to.chars().count() - 1).collect();
                format!("{from}{rest}")
            }
            None => dir.to_owned(),
        }
    }

    /// A folder that is not there yet has no names.
    fn of(&mut self, dir: &str) -> io::Result<&mut HashMap<String, Entry>> {
        let key = path_key(dir);
        if !self.taken.contains_key(&key) {
            let now = self.now(dir);
            let names = match std::fs::read_dir(&now) {
                Ok(entries) => entries
                    .map(|e| {
                        let e = e?;
                        let name = e.file_name().to_string_lossy().into_owned();
                        let is_dir = e.file_type()?.is_dir();
                        Ok((name_key(&name), Entry { name, is_dir }))
                    })
                    .collect::<io::Result<HashMap<String, Entry>>>()?,
                Err(e) if not_there(&now, &e) => HashMap::new(),
                Err(e) => return Err(e),
            };
            self.taken.insert(key.clone(), names);
        }
        Ok(self.taken.get_mut(&key).expect("just inserted"))
    }
}

/// `x.jpg.xmp` beside `x.jpg` that became `x (2).jpg`: the media file's final stem and whatever followed its
/// original stem (usually the extension). The stems are compared without case, as Windows names are. The old
/// pmm's `verify.sidecar_name`.
pub fn sidecar_name(sidecar: &str, media: &str, media_final: &str) -> String {
    let stem = |n: &str| -> String {
        match n.rfind('.') {
            Some(i) if i > 0 => n[..i].to_owned(),
            _ => n.to_owned(),
        }
    };
    let ext = |n: &str| -> String {
        match n.rfind('.') {
            Some(i) if i > 0 => n[i..].to_owned(),
            _ => String::new(),
        }
    };
    let pstem = stem(media);
    let n = pstem.chars().count();
    let head: String = sidecar.chars().take(n).collect();
    let mut suffix = if head.to_lowercase() == pstem.to_lowercase() {
        sidecar.chars().skip(n).collect()
    } else {
        String::new()
    };
    if !suffix.starts_with('.') || suffix.chars().count() < 2 {
        suffix = ext(sidecar);
    }
    stem(media_final) + &suffix
}

fn file_name(path: &str) -> &str {
    path.rsplit('\\').next().unwrap_or(path)
}

/// Plan moving `items`. Each destination folder's names are read and compared by `name_key`; a taken name is
/// numbered (`x (2).jpg`), and a media file and its sidecars take the first number free for all of them.
/// Missing folders get `mkdir` steps, from the top down.
pub fn plan_moves(items: &[Item]) -> Plan {
    let mut planner = Planner::default();
    for item in items {
        planner.item(item);
    }
    planner.plan
}

/// Plan moving or renaming (`action`) the whole folder `src` to `dst`. Refused when [`crate::run`] would refuse
/// it: something of that name is there (a folder is never numbered: it is a person's name), or the database
/// rows could not follow.
pub fn plan_dir(settings: &Settings, action: Action, src: &str, dst: &str) -> Plan {
    let (src, dst) = (normpath(src), normpath(dst));
    let refused = folder::check(settings, &src, &dst).and_then(|()| {
        if folder::name_taken(&src, &dst).map_err(|e| io_message(&e))? {
            return Err(MoveError::Exists.to_string());
        }
        Ok(())
    });
    let mut plan = Plan::default();
    match refused {
        Ok(()) => plan.steps.push(Step {
            action,
            file_id: None,
            src,
            dst,
            parent: None,
        }),
        Err(why) => plan.refused.push(Refused { src, why }),
    }
    plan
}

/// A file's id, and the id of the file it belongs to (a sidecar's).
pub type FileRow = (i64, Option<i64>);

/// What [`plan_contents`] has to know about the folders it empties. Paths are [`path_key`]s.
#[derive(Debug, Clone, Default)]
pub struct Contents {
    /// the files' ids, and the id of the file each sidecar belongs to
    pub files: HashMap<String, FileRow>,
    /// folders that are someone else's: never moved out of a source, never merged into at the destination
    pub held: HashSet<String>,
    /// the junk files' names, as `name_key`s: they stay, for the cleanup to retreat
    pub junk: HashSet<String>,
}

/// Plan moving everything in each of the folders `srcs` into `dst`, keeping the subfolders (design doc 2.4,
/// merging). A subfolder goes as a whole when its name is free; when a folder of that name is there, its
/// content goes into that one; files with a taken name are numbered. A source inside another one is emptied on
/// its own.
pub fn plan_contents(srcs: &[String], dst: &str, c: &Contents) -> Plan {
    let mut planner = Planner::default();
    let srcs: Vec<String> = srcs.iter().map(|s| normpath(s)).collect();
    let own: HashSet<String> = srcs.iter().map(|s| path_key(s)).collect();
    for src in &srcs {
        planner.contents(c, &own, src, &normpath(dst));
    }
    planner.plan
}

#[derive(Default)]
struct Planner {
    plan: Plan,
    names: Names,
    made: HashSet<String>,
}

impl Planner {
    fn refuse(&mut self, src: String, why: String) {
        self.plan.refused.push(Refused { src, why });
    }

    /// The `mkdir` steps `dir` needs.
    fn mkdirs(&mut self, dir: &str) {
        for dir in self.missing_dirs(dir) {
            if self.made.insert(path_key(&dir)) {
                self.plan.steps.push(Step {
                    action: Action::Mkdir,
                    file_id: None,
                    src: dir.clone(),
                    dst: dir,
                    parent: None,
                });
            }
        }
    }

    /// The levels of `dir` that are not on the disk, from the top down.
    fn missing_dirs(&self, dir: &str) -> Vec<String> {
        let mut missing = Vec::new();
        let mut p = Some(Path::new(dir));
        while let Some(d) = p {
            let path = d.to_string_lossy().into_owned();
            if exists(&self.names.now(&path)) != Some(false) {
                break;
            }
            missing.push(path);
            p = d.parent();
        }
        missing.reverse();
        missing
    }

    fn item(&mut self, item: &Item) {
        let dst_dir = normpath(&item.dst_dir);
        let src = normpath(&item.src);
        let name = file_name(&src).to_owned();
        let side: Vec<(Option<i64>, String)> = item
            .sidecars
            .iter()
            .map(|s| (s.file_id, normpath(&s.src)))
            .collect();
        let taken = match self.names.of(&dst_dir) {
            Ok(t) => t,
            Err(e) => {
                let why = format!("行き先のフォルダを読めません: {}", io_message(&e));
                return self.refuse(src, why);
            }
        };
        let pick = (1..=NUMBERING_LIMIT).find_map(|n| {
            let cand = if n == 1 {
                name.clone()
            } else {
                numbered(&name, n)
            };
            let mut all = vec![cand.clone()];
            all.extend(
                side.iter()
                    .map(|(_, s)| sidecar_name(file_name(s), &name, &cand)),
            );
            let keys: Vec<String> = all.iter().map(|n| name_key(n)).collect();
            let distinct: HashSet<&String> = keys.iter().collect();
            let free = all.iter().all(|n| n.len() <= MAX_NAME_BYTES)
                && distinct.len() == keys.len()
                && keys.iter().all(|k| !taken.contains_key(k));
            free.then_some((all, keys))
        });
        let Some((all, keys)) = pick else {
            return self.refuse(src, NO_FREE_NAME.to_owned());
        };
        taken.extend(keys.into_iter().zip(all.iter().map(|n| Entry {
            name: n.clone(),
            is_dir: false,
        })));
        self.mkdirs(&dst_dir);
        let parent = self.plan.steps.len();
        let mut all = all.into_iter();
        self.plan.steps.push(Step {
            action: item.action,
            file_id: item.file_id,
            src,
            dst: format!("{dst_dir}\\{}", all.next().expect("the media file's name")),
            parent: None,
        });
        for ((file_id, s), n) in side.into_iter().zip(all) {
            self.plan.steps.push(Step {
                action: item.action,
                file_id,
                src: s,
                dst: format!("{dst_dir}\\{n}"),
                parent: Some(parent),
            });
        }
    }

    /// Everything in `src` into `dst`. `own`: the folders being emptied, each on its own.
    fn contents(&mut self, c: &Contents, own: &HashSet<String>, src: &str, dst: &str) {
        let entries = std::fs::read_dir(src).and_then(|entries| {
            entries
                .map(|e| {
                    let e = e?;
                    let name = e.file_name().to_string_lossy().into_owned();
                    Ok((name, e.file_type()?.is_dir()))
                })
                .collect::<io::Result<Vec<(String, bool)>>>()
        });
        let mut entries = match entries {
            Ok(e) => e,
            Err(e) => {
                let why = format!("フォルダを読めません: {}", io_message(&e));
                return self.refuse(src.to_owned(), why);
            }
        };
        entries.sort();
        let (dirs, files): (Vec<_>, Vec<_>) = entries.into_iter().partition(|(_, d)| *d);

        // a sidecar goes with its file when that is here too
        let files: Vec<(String, Option<FileRow>)> = files
            .into_iter()
            .filter(|(name, _)| !c.junk.contains(&name_key(name)))
            .map(|(name, _)| {
                let path = format!("{src}\\{name}");
                let row = c.files.get(&path_key(&path)).copied();
                (path, row)
            })
            .collect();
        let here: HashSet<i64> = files
            .iter()
            .filter_map(|(_, r)| r.map(|(id, _)| id))
            .collect();
        let parent = |row: &Option<FileRow>| {
            row.and_then(|(id, p)| p.filter(|p| *p != id && here.contains(p)))
        };
        for (path, row) in files.iter().filter(|(_, r)| parent(r).is_none()) {
            let id = row.map(|(id, _)| id);
            let item = Item {
                action: Action::Move,
                file_id: id,
                src: path.clone(),
                dst_dir: dst.to_owned(),
                sidecars: files
                    .iter()
                    .filter(|(_, r)| id.is_some() && parent(r) == id)
                    .map(|(p, r)| Sidecar {
                        file_id: r.map(|(id, _)| id),
                        src: p.clone(),
                    })
                    .collect(),
            };
            self.item(&item);
        }
        for (name, _) in dirs {
            self.subfolder(c, own, &format!("{src}\\{name}"), &name, dst);
        }
        self.plan.clean.push(src.to_owned());
    }

    /// The folder `path` (called `name`) into `dst`: as a whole, or its content into the folder of that name.
    fn subfolder(
        &mut self,
        c: &Contents,
        own: &HashSet<String>,
        path: &str,
        name: &str,
        dst: &str,
    ) {
        let key = path_key(path);
        if own.contains(&key) {
            return;
        }
        if c.held.contains(&key) {
            let why = "人物・グループなど、別の役割のフォルダなので、残しました";
            return self.refuse(path.to_owned(), why.to_owned());
        }
        let taken = match self.names.of(dst) {
            Ok(t) => t,
            Err(e) => {
                let why = format!("行き先のフォルダを読めません: {}", io_message(&e));
                return self.refuse(path.to_owned(), why);
            }
        };
        // the folder of that name to merge into, unless it is someone else's
        let there = taken
            .get(&name_key(name))
            .map(|e| (e.name.clone(), e.is_dir));
        if let Some((there, true)) = &there {
            let into = format!("{dst}\\{there}");
            if !c.held.contains(&path_key(&into)) {
                return self.contents(c, own, path, &into);
            }
        }
        let free = (1..=NUMBERING_LIMIT)
            .map(|n| {
                if n == 1 {
                    name.to_owned()
                } else {
                    numbered(name, n)
                }
            })
            .find(|n| n.len() <= MAX_NAME_BYTES && !taken.contains_key(&name_key(n)));
        let Some(free) = free else {
            return self.refuse(path.to_owned(), NO_FREE_NAME.to_owned());
        };
        let entry = Entry {
            name: free.clone(),
            is_dir: true,
        };
        taken.insert(name_key(&free), entry);
        let to = format!("{dst}\\{free}");
        // a folder that stays is inside: what is around it goes one by one
        if c.held.iter().chain(own).any(|h| h.starts_with(&key)) {
            return self.contents(c, own, path, &to);
        }
        self.mkdirs(dst);
        self.names.moving.push((path_key(&to), path.to_owned()));
        self.plan.steps.push(Step {
            action: Action::MoveDir,
            file_id: None,
            src: path.to_owned(),
            dst: to,
            parent: None,
        });
    }
}

const NO_FREE_NAME: &str = "行き先で空いている名前が見つかりません";

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sidecar_names_follow_the_media_file() {
        assert_eq!(
            sidecar_name("x.jpg.xmp", "x.jpg", "x (2).jpg"),
            "x (2).jpg.xmp"
        );
        assert_eq!(sidecar_name("X.srt", "x.mp4", "x (3).mp4"), "x (3).srt");
        assert_eq!(
            sidecar_name("img_1.JPG.xmp", "IMG_1.JPG", "IMG_1 (2).JPG"),
            "IMG_1 (2).JPG.xmp"
        );
        // a name that does not start with the stem keeps its own extension
        assert_eq!(sidecar_name("other.nfo", "x.mp4", "x (2).mp4"), "x (2).nfo");
    }
}

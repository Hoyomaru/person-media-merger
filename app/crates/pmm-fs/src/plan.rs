//! Step 1 of design doc 6.5: the plan of a move, made before anything moves. It only reads the disk (the names
//! in each destination folder) and never writes the database, so `--dry-moves` shows a plan made here and
//! stops: nothing in `move_log` (it would mix with the start-up cleanup of `planned` rows).

use std::collections::{HashMap, HashSet};
use std::io;
use std::path::Path;

use pmm_core::naming::{MAX_NAME_BYTES, NUMBERING_LIMIT, name_key, numbered};
use pmm_core::paths::{normpath, path_key};

use crate::Action;
use crate::win::io_message;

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
}

/// The names in the destination folders, as `name_key`s: read from the disk once per folder, plus the names
/// this plan has handed out.
#[derive(Default)]
struct Names {
    taken: HashMap<String, HashSet<String>>,
}

impl Names {
    /// A folder that is not there yet has no names.
    fn of(&mut self, dir: &str) -> io::Result<&mut HashSet<String>> {
        let key = path_key(dir);
        if !self.taken.contains_key(&key) {
            let names = match std::fs::read_dir(dir) {
                Ok(entries) => entries
                    .map(|e| e.map(|e| name_key(&e.file_name().to_string_lossy())))
                    .collect::<io::Result<HashSet<String>>>()?,
                Err(e) if e.kind() == io::ErrorKind::NotFound => HashSet::new(),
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
    let mut plan = Plan::default();
    let mut names = Names::default();
    let mut made: HashSet<String> = HashSet::new();
    for item in items {
        let dst_dir = normpath(&item.dst_dir);
        let src = normpath(&item.src);
        let name = file_name(&src).to_owned();
        let side: Vec<(Option<i64>, String)> = item
            .sidecars
            .iter()
            .map(|s| (s.file_id, normpath(&s.src)))
            .collect();
        let taken = match names.of(&dst_dir) {
            Ok(t) => t,
            Err(e) => {
                plan.refused.push(Refused {
                    src,
                    why: format!("行き先のフォルダを読めません: {}", io_message(&e)),
                });
                continue;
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
                && keys.iter().all(|k| !taken.contains(k));
            free.then_some((all, keys))
        });
        let Some((all, keys)) = pick else {
            plan.refused.push(Refused {
                src,
                why: "行き先で空いている名前が見つかりません".to_owned(),
            });
            continue;
        };
        taken.extend(keys);
        for dir in missing_dirs(&dst_dir) {
            if made.insert(path_key(&dir)) {
                plan.steps.push(Step {
                    action: Action::Mkdir,
                    file_id: None,
                    src: dir.clone(),
                    dst: dir,
                    parent: None,
                });
            }
        }
        let parent = plan.steps.len();
        let mut all = all.into_iter();
        plan.steps.push(Step {
            action: item.action,
            file_id: item.file_id,
            src,
            dst: format!("{dst_dir}\\{}", all.next().expect("the media file's name")),
            parent: None,
        });
        for ((file_id, s), n) in side.into_iter().zip(all) {
            plan.steps.push(Step {
                action: item.action,
                file_id,
                src: s,
                dst: format!("{dst_dir}\\{n}"),
                parent: Some(parent),
            });
        }
    }
    plan
}

/// The levels of `dir` that are not on the disk, from the top down.
fn missing_dirs(dir: &str) -> Vec<String> {
    let mut missing = Vec::new();
    let mut p = Some(Path::new(dir));
    while let Some(d) = p {
        if d.exists() {
            break;
        }
        missing.push(d.to_string_lossy().into_owned());
        p = d.parent();
    }
    missing.reverse();
    missing
}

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

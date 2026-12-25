//! What the owner still has to decide about on each screen (design doc 6.3), for the numbers beside the screens' names.
//! The same pairs and outliers as [`Roster`](crate::roster::Roster) shows, without reading every file for them.

use std::collections::{HashMap, HashSet};

use rusqlite::Connection;

use pmm_core::config::{RootKind, Settings};
use pmm_db::{people, verdicts};

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Left {
    /// folders whose role is not sure
    pub roles: usize,
    /// the 統合候補 pairs (the lower id first)
    pub pairs: HashSet<(i64, i64)>,
    /// the 混入候補 files
    pub outliers: HashSet<i64>,
    /// the 切り抜き matches
    pub grabs: usize,
}

impl Left {
    pub fn read(conn: &Connection, settings: &Settings) -> rusqlite::Result<Left> {
        let roots: HashSet<&str> = settings
            .roots
            .iter()
            .filter(|r| r.kind == RootKind::Person)
            .map(|r| r.name.as_str())
            .collect();
        let merged = verdicts::merged(conn)?;
        let stands = |p: i64| *merged.get(&p).unwrap_or(&p);
        let mut owners = people::owners(conn)?;
        owners.retain(|o| roots.contains(o.root.as_str()));
        let owner: HashMap<(&str, &str), Option<i64>> = owners
            .iter()
            .map(|o| ((o.root.as_str(), o.rel_dir.as_str()), o.person))
            .collect();

        let with_folder: Vec<i64> = owners.iter().filter_map(|o| o.person).collect();
        let known: HashSet<i64> = with_folder.iter().map(|&p| stands(p)).collect();
        let different = verdicts::different(conn)?;
        let key = |a: i64, b: i64| (a.min(b), a.max(b));
        // those merged whose files still wait to be moved
        let mut pairs: HashSet<(i64, i64)> = with_folder
            .iter()
            .filter(|&&p| stands(p) != p)
            .map(|&p| key(p, stands(p)))
            .collect();
        pairs.extend(people::pairs(conn)?.iter().filter_map(|p| {
            let (a, b) = key(stands(p.a), stands(p.b));
            let shown =
                a != b && !different.contains(&(a, b)) && known.contains(&a) && known.contains(&b);
            shown.then_some((a, b))
        }));

        let says = verdicts::members(conn)?;
        let mut outliers = HashSet::new();
        for o in people::outlier_places(conn)? {
            // the nearest folder above it that decides whose it is
            let mut dir = o.rel_path.as_str();
            let person = loop {
                dir = match dir.rfind('\\') {
                    Some(i) => &dir[..i],
                    None if dir.is_empty() => break None,
                    None => "",
                };
                if let Some(p) = owner.get(&(o.root.as_str(), dir)) {
                    break *p;
                }
            };
            let Some(p) = person.map(stands) else {
                continue;
            };
            let looks_like_them = o.outlier.other.is_some_and(|(q, _)| stands(q) == p);
            if stands(o.outlier.person) == p && !says.contains_key(&(o.file, p)) && !looks_like_them
            {
                outliers.insert(o.file);
            }
        }
        Ok(Left {
            roles: pmm_db::folders::count_to_check(conn)?,
            pairs,
            outliers,
            grabs: pmm_db::framegrab::count_open(conn)?,
        })
    }
}

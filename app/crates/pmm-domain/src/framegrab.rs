//! Retreating frame grabs (M4 plan 4.5, design doc 6.5): `R` on the 「切り抜き」 screen moves the image (with its
//! sidecars) into `[move] retreat_framegrab_dirname`, keeping the shape of the folders it was in. The video stays.
//! pmm-fs marks the match `retreated` in the same transaction as each move, and `open` again when the record's
//! undo brings the image back.

use std::collections::HashSet;

use rusqlite::{Connection, OptionalExtension};

use pmm_core::config::Settings;
use pmm_core::paths::join;
use pmm_fs::{Action, Item, Plan, Sidecar, plan_moves, retreat_folder};

/// `move_log.reason` of a frame grab's retreat.
pub const RETREAT: &str = "framegrab";

fn db_error(e: rusqlite::Error) -> String {
    format!("DB を読み書きできません: {e}")
}

/// The folder a relative path is in ("" at the top of its root).
fn parent(rel: &str) -> &str {
    rel.rfind('\\').map_or("", |i| &rel[..i])
}

/// Plan retreating the images of the `open` matches `matches`. A match decided meanwhile, or whose image is no
/// longer there, is left out; an image in two matches goes once.
pub fn plan_retreat(
    conn: &Connection,
    settings: &Settings,
    matches: &[i64],
) -> Result<Plan, String> {
    let mut seen = HashSet::new();
    let mut images = Vec::new();
    for &m in matches {
        let row: Option<(i64, String, String)> = conn
            .query_row(
                "SELECT f.id, f.root, f.rel_path FROM framegrab_matches m JOIN files f ON f.id = m.image_id \
                 WHERE m.id = ?1 AND m.status = 'open' AND f.present = 1",
                [m],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()
            .map_err(db_error)?;
        if let Some(r) = row.filter(|r| seen.insert(r.0)) {
            images.push(r);
        }
    }
    if images.is_empty() {
        return Err("退避する画像がありません".to_owned());
    }
    let ids: Vec<i64> = images.iter().map(|r| r.0).collect();
    let side = pmm_db::sorting::sidecars(conn, &ids).map_err(db_error)?;
    let abs = |root: &str, rel: &str| settings.root(root).map(|r| join(&r.path, rel));
    let dirname = &settings.move_.retreat_framegrab_dirname;
    let mut items = Vec::new();
    for (id, root, rel) in images {
        let (Some(src), Some(dst_dir)) = (
            abs(&root, &rel),
            retreat_folder(settings, &root, parent(&rel), dirname),
        ) else {
            return Err(format!("最上位フォルダ {root:?} が設定にありません"));
        };
        items.push(Item {
            action: Action::Retreat,
            file_id: Some(id),
            src,
            dst_dir,
            sidecars: side
                .iter()
                .filter(|(p, ..)| *p == id)
                .filter_map(|(_, sid, root, rel)| {
                    Some(Sidecar {
                        file_id: Some(*sid),
                        src: abs(root, rel)?,
                    })
                })
                .collect(),
        });
    }
    Ok(plan_moves(&items))
}

//! The frame grabs found (`framegrab_matches`, M4 plan 4.4): an image that is only a frame cut out of a video. The
//! 「切り抜き」 screen goes through the `open` ones; `R` retreats the image (pmm-fs marks the row `retreated` in the
//! same transaction as the move, and back to `open` on undo), `D` says it is not one (`dismissed`, taken back with
//! `Ctrl+Z`). The rows the owner decided about are never deleted; the worker replaces an `open` one when its image was
//! overwritten with another picture.

use rusqlite::{Connection, Row, TransactionBehavior};

/// The local time as the rest of the database writes it.
const NOW: &str = "strftime('%Y-%m-%dT%H:%M:%f', 'now', 'localtime')";

/// One file of a match, where it is now.
#[derive(Debug, Clone, PartialEq)]
pub struct Side {
    pub id: i64,
    pub root: String,
    pub rel_path: String,
    pub width: Option<i64>,
    pub height: Option<i64>,
    pub size: Option<i64>,
}

/// An image and the video it was cut out of.
#[derive(Debug, Clone, PartialEq)]
pub struct Match {
    pub id: i64,
    pub image: Side,
    pub video: Side,
    /// the video's length in seconds
    pub duration: Option<f64>,
    /// where in the video, in seconds
    pub pts: Option<f64>,
    pub coarse_sim: Option<f64>,
    pub ncc: Option<f64>,
    pub inliers: Option<i64>,
    /// how much larger the image is than its part of the frame
    pub scale: Option<f64>,
    /// the image is larger than the frame: probably not a frame grab
    pub not_grab: bool,
    /// the matched frame, relative to data_dir ("thumbs/framegrab/<id>.jpg")
    pub frame_thumb: Option<String>,
}

const COLUMNS: &str = "m.id, \
    i.id, i.root, i.rel_path, i.width, i.height, i.size, \
    v.id, v.root, v.rel_path, v.width, v.height, v.size, v.duration, \
    m.pts, m.coarse_sim, m.ncc, m.inliers, m.scale, m.not_grab, m.frame_thumb";

fn side(r: &Row<'_>, at: usize) -> rusqlite::Result<Side> {
    Ok(Side {
        id: r.get(at)?,
        root: r.get(at + 1)?,
        rel_path: r.get(at + 2)?,
        width: r.get(at + 3)?,
        height: r.get(at + 4)?,
        size: r.get(at + 5)?,
    })
}

fn one(r: &Row<'_>) -> rusqlite::Result<Match> {
    Ok(Match {
        id: r.get(0)?,
        image: side(r, 1)?,
        video: side(r, 7)?,
        duration: r.get(13)?,
        pts: r.get(14)?,
        coarse_sim: r.get(15)?,
        ncc: r.get(16)?,
        inliers: r.get(17)?,
        scale: r.get(18)?,
        not_grab: r.get::<_, Option<i64>>(19)?.unwrap_or(0) != 0,
        frame_thumb: r.get(20)?,
    })
}

/// Which matches the owner still has to decide about: see [`open`].
const TO_DECIDE: &str = "framegrab_matches m \
     JOIN files i ON i.id = m.image_id JOIN files v ON v.id = m.video_id \
     WHERE m.status = 'open' AND i.present = 1 AND v.present = 1 \
     AND NOT EXISTS (SELECT 1 FROM framegrab_checked c \
      WHERE c.image_id = i.id AND c.fp IS NOT NULL AND c.fp IS NOT i.fp)";

/// How many [`open`] gives.
pub fn count_open(conn: &Connection) -> rusqlite::Result<usize> {
    conn.prepare_cached(&format!("SELECT COUNT(*) FROM {TO_DECIDE}"))?
        .query_row([], |r| r.get::<_, i64>(0))
        .map(|n| n.unsigned_abs() as usize)
}

/// The `open` matches whose image and video are both still there (a match whose video is gone is not shown: the
/// image may be all that is left of it; nor one whose image was overwritten since it was checked), grouped by video
/// and in the video's order.
pub fn open(conn: &Connection) -> rusqlite::Result<Vec<Match>> {
    let mut stmt = conn.prepare_cached(&format!(
        "SELECT {COLUMNS} FROM {TO_DECIDE} \
         ORDER BY v.root, v.rel_path, m.pts, i.root, i.rel_path, m.id"
    ))?;
    stmt.query_map([], one)?.collect()
}

/// `D`: the match is not a frame grab (`on`), or `Ctrl+Z` takes that back. Only an `open` row is dismissed and
/// only a `dismissed` one reopened. Returns whether the row changed.
pub fn set_dismissed(conn: &mut Connection, id: i64, on: bool) -> rusqlite::Result<bool> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let n = if on {
        tx.execute(
            &format!(
                "UPDATE framegrab_matches SET status = 'dismissed', decided_at = {NOW} \
                 WHERE id = ?1 AND status = 'open'"
            ),
            [id],
        )?
    } else {
        tx.execute(
            "UPDATE framegrab_matches SET status = 'open', decided_at = NULL \
             WHERE id = ?1 AND status = 'dismissed'",
            [id],
        )?
    };
    tx.commit()?;
    Ok(n > 0)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn db() -> Connection {
        let mut c = Connection::open_in_memory().unwrap();
        crate::create_schema(&mut c).unwrap();
        c.execute_batch(
            "INSERT INTO files (id, root, rel_path, kind, width, height, size, duration, present) VALUES
                 (1, 'R', 'a\\x.jpg', 'image', 320, 180, 1000, NULL, 1),
                 (2, 'R', 'a\\y.jpg', 'image', 1280, 720, 2000, NULL, 1),
                 (3, 'R', 'gone.jpg', 'image', 10, 10, 10, NULL, 0),
                 (4, 'R', 'z\\v.mp4', 'video', 640, 360, 99999, 20.0, 1),
                 (5, 'R', 'b\\w.mp4', 'video', 640, 360, 88888, 10.0, 1),
                 (6, 'R', 'old.mp4', 'video', 640, 360, 1, 1.0, 0);
             INSERT INTO framegrab_matches
                 (id, image_id, video_id, pts, coarse_sim, ncc, inliers, scale, not_grab, frame_thumb, status) VALUES
                 (10, 1, 4, 7.5, 0.9, 0.95, 120, 0.6, 0, 'thumbs/framegrab/10.jpg', 'open'),
                 (11, 2, 4, 2.5, 0.8, 0.93, 80, 2.0, 1, NULL, 'open'),
                 (12, 1, 5, 1.0, NULL, 0.91, 40, 1.0, NULL, NULL, 'open'),
                 (13, 3, 4, 1.0, 0.7, 0.92, 50, 1.0, 0, NULL, 'open'),
                 (14, 1, 6, 1.0, 0.7, 0.92, 50, 1.0, 0, NULL, 'open'),
                 (15, 2, 5, 3.0, 0.7, 0.92, 50, 1.0, 0, NULL, 'retreated');",
        )
        .unwrap();
        c
    }

    #[test]
    fn the_open_matches_of_files_still_there_by_video_and_time() {
        let c = db();
        let got = open(&c).unwrap();
        let ids: Vec<i64> = got.iter().map(|m| m.id).collect();
        // b\w.mp4 before z\v.mp4, then by the time in the video; gone files and other states left out
        assert_eq!(ids, [12, 11, 10]);
        let m = &got[2];
        assert_eq!(
            m.image,
            Side {
                id: 1,
                root: "R".into(),
                rel_path: "a\\x.jpg".into(),
                width: Some(320),
                height: Some(180),
                size: Some(1000),
            }
        );
        assert_eq!((m.video.id, m.duration, m.pts), (4, Some(20.0), Some(7.5)));
        assert_eq!(
            (m.ncc, m.inliers, m.scale),
            (Some(0.95), Some(120), Some(0.6))
        );
        assert_eq!(m.frame_thumb.as_deref(), Some("thumbs/framegrab/10.jpg"));
        assert!(!m.not_grab);
        assert!(got[1].not_grab);
        assert!(!got[0].not_grab, "NULL is not marked");
        assert_eq!(got[0].coarse_sim, None, "the old pmm's rows have none");
    }

    #[test]
    fn a_match_of_a_picture_overwritten_since_is_not_shown() {
        let c = db();
        c.execute_batch(
            "UPDATE files SET fp = 'now' WHERE id IN (1, 2);
             INSERT INTO framegrab_checked (image_id, fp, matched, kind) VALUES
                 (1, 'before', 1, 'dinov3'), (2, 'now', 1, 'dinov3');",
        )
        .unwrap();
        let ids: Vec<i64> = open(&c).unwrap().iter().map(|m| m.id).collect();
        assert_eq!(
            (ids.as_slice(), count_open(&c).unwrap()),
            ([11].as_slice(), 1)
        );
        c.execute_batch("UPDATE files SET fp = NULL WHERE id = 2")
            .unwrap();
        assert!(open(&c).unwrap().is_empty(), "not analysed again yet");
    }

    #[test]
    fn a_dismissal_is_written_and_taken_back() {
        let mut c = db();
        let state = |c: &Connection, id: i64| -> (String, Option<String>) {
            c.query_row(
                "SELECT status, decided_at FROM framegrab_matches WHERE id = ?1",
                [id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap()
        };
        assert!(set_dismissed(&mut c, 10, true).unwrap());
        let (s, at) = state(&c, 10);
        assert_eq!(s, "dismissed");
        assert!(at.is_some());
        assert!(!open(&c).unwrap().iter().any(|m| m.id == 10));
        // twice: nothing more
        assert!(!set_dismissed(&mut c, 10, true).unwrap());
        assert!(set_dismissed(&mut c, 10, false).unwrap());
        assert_eq!(state(&c, 10), ("open".to_owned(), None));
        // a retreated row is the record's to take back, not this
        assert!(!set_dismissed(&mut c, 15, false).unwrap());
        assert!(!set_dismissed(&mut c, 15, true).unwrap());
        assert_eq!(state(&c, 15).0, "retreated");
    }
}

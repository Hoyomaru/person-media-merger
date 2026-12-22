//! Settings types, roots and paths, `name_key`, numbered names, naming rules and error types (design doc 6.1).
//!
//! The bottom of the workspace: knows neither the UI nor the database.

pub mod config;
pub mod naming;
pub mod paths;

/// `move_log.error` of the one step an undo is taking back right now, written (with `undo_failed`) before its file
/// moves. Still there afterwards: the undo stopped in the middle of that step (pmm-fs settles it).
pub const UNDOING: &str = "戻している途中です";

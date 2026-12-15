//! Moving files (`MoveFileExW(flags=0)` only), cleaning up emptied folders, undo, and the start-up cleanup
//! of interrupted operations, each recorded in `move_log` (design doc 6.1, 6.5).
//!
//! Never deletes or overwrites photos or videos.

//! The foreground Explorer window's folder and selection, opening folders in Explorer, and turning
//! short (8.3) paths into long ones (design doc 6.1, M1 plan A4 and 1.12).

pub mod explorer;
pub mod long_path;

pub use explorer::{MAX_SELECTED, Reading, ShellExplorer, Unsure};
pub use long_path::long_path;

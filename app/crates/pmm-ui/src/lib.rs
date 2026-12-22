//! The GPUI screens and widgets (design doc 6.1). Only this crate and pmm-app depend on GPUI.

pub mod compared;
pub mod everyone;
pub mod explorer_feed;
pub mod faces;
pub mod grabs;
pub mod headless;
pub mod large;
pub mod main_window;
pub mod measured;
pub mod merge_box;
pub mod outliers;
pub mod pairs;
pub mod people;
pub mod picker;
pub mod process;
pub mod record;
pub mod roles;
pub mod search;
pub mod session;
pub mod sort;
pub mod take_out;
pub mod text_input;
pub mod theme;
pub mod thumb_grid;
pub mod tree;
pub mod watch;
pub mod window;

#[cfg(test)]
mod demo_tests;
#[cfg(test)]
mod screen_tests;
#[cfg(test)]
mod test_support;

//! Loading thumbnails and face crops, the LRU, and the queue of images to release from the GPU
//! (design doc 6.1, M1 plan A3). Knows nothing about GPUI.

pub mod cache;
pub mod loader;
pub mod release;
pub mod thumb;

//! Loading thumbnails and face crops, the LRU, the queue of images to release from the GPU, and faces
//! cut from thumbnails at once (design doc 6.1, M1 plan A3 and 1.14). Knows nothing about GPUI.

pub mod cache;
pub mod face;
pub mod loader;
pub mod picture;
pub mod release;
pub mod thumb;

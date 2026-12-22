//! Decoding a thumbnail file into pixels ready for the GPU (M1 plan A3).

use std::path::Path;

pub use image::Frame;

/// Reads the JPEG at `path` and shrinks it to fit in `max_px` x `max_px`, keeping its proportions.
/// Returns the frame (BGRA, as GPUI wants it) and its size in bytes, or `None` if the file is missing
/// or not a JPEG. Only reads; the file is never changed.
pub fn decode_thumb(path: &Path, max_px: u32) -> Option<(Frame, usize)> {
    decode_jpeg(&std::fs::read(path).ok()?, max_px)
}

/// [`decode_thumb`] for a JPEG in memory.
pub fn decode_jpeg(bytes: &[u8], max_px: u32) -> Option<(Frame, usize)> {
    let decoded = image::load_from_memory_with_format(bytes, image::ImageFormat::Jpeg).ok()?;
    let mut pixels = if decoded.width().max(decoded.height()) > max_px {
        decoded.thumbnail(max_px, max_px).to_rgba8()
    } else {
        decoded.to_rgba8()
    };
    for p in pixels.pixels_mut() {
        p.0.swap(0, 2);
    }
    let size = pixels.as_raw().len();
    Some((Frame::new(pixels), size))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shrinks_and_turns_into_bgra() {
        let dir = std::env::temp_dir().join(format!("pmm-thumb-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("赤.jpg");
        let red = image::RgbImage::from_pixel(200, 100, image::Rgb([230, 20, 20]));
        red.save_with_format(&path, image::ImageFormat::Jpeg)
            .unwrap();

        let (frame, bytes) = decode_thumb(&path, 64).unwrap();
        let buf = frame.buffer();
        assert_eq!((buf.width(), buf.height()), (64, 32));
        assert_eq!(bytes, 64 * 32 * 4);
        // A red picture: in BGRA the red byte comes third.
        let [b, _, r, a] = buf.get_pixel(10, 10).0;
        assert!(
            r > 180 && b < 60 && a == 255,
            "BGRA expected, got {:?}",
            buf.get_pixel(10, 10).0
        );

        // Small enough already: kept as it is.
        let (frame, _) = decode_thumb(&path, 256).unwrap();
        assert_eq!(frame.buffer().width(), 200);

        assert!(decode_thumb(&dir.join("無い.jpg"), 64).is_none());
        std::fs::write(dir.join("壊れた.jpg"), b"not a jpeg").unwrap();
        assert!(decode_thumb(&dir.join("壊れた.jpg"), 64).is_none());
        std::fs::remove_dir_all(&dir).unwrap();
    }
}

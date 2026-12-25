//! Reading a picture file to show it large: turned upright, and no bigger than it can be seen.

use std::io::Cursor;
use std::path::Path;

use image::codecs::gif::GifDecoder;
use image::codecs::webp::WebPDecoder;
use image::imageops::FilterType;
use image::{
    AnimationDecoder, DynamicImage, Frame, Frames, ImageDecoder, ImageFormat, ImageReader,
};

/// An animation is cut off after this many bytes of decoded frames.
const ANIMATION_LIMIT: usize = 128 << 20;

/// Reads the picture at `path` and shrinks it to fit in `max_px` x `max_px`, keeping its proportions; the frames of
/// an animation, or one. Returns them (BGRA, as GPUI wants them) and their size in bytes, or `None` if the file is
/// missing or cannot be read as a picture. Only reads; the file is never changed.
pub fn decode_picture(path: &Path, max_px: u32) -> Option<(Vec<Frame>, usize)> {
    let bytes = std::fs::read(path).ok()?;
    let frames = match image::guess_format(&bytes).ok()? {
        ImageFormat::Gif => animation(
            GifDecoder::new(Cursor::new(&bytes)).ok()?.into_frames(),
            max_px,
        ),
        ImageFormat::WebP => {
            let webp = WebPDecoder::new(Cursor::new(&bytes)).ok()?;
            if webp.has_animation() {
                animation(webp.into_frames(), max_px)
            } else {
                vec![still(&bytes, max_px)?]
            }
        }
        _ => vec![still(&bytes, max_px)?],
    };
    let size = frames.iter().map(|f| f.buffer().as_raw().len()).sum();
    (!frames.is_empty()).then_some((frames, size))
}

fn still(bytes: &[u8], max_px: u32) -> Option<Frame> {
    let reader = ImageReader::new(Cursor::new(bytes));
    let mut decoder = reader.with_guessed_format().ok()?.into_decoder().ok()?;
    // how the camera was held (EXIF)
    let turned = decoder.orientation().ok();
    let mut picture = DynamicImage::from_decoder(decoder).ok()?;
    if let Some(turned) = turned {
        picture.apply_orientation(turned);
    }
    Some(Frame::new(ready(picture, max_px)))
}

fn animation(frames: Frames<'_>, max_px: u32) -> Vec<Frame> {
    let mut size = 0;
    let mut out = Vec::new();
    for frame in frames.map_while(Result::ok) {
        let delay = frame.delay();
        let pixels = ready(DynamicImage::ImageRgba8(frame.into_buffer()), max_px);
        size += pixels.as_raw().len();
        if !out.is_empty() && size > ANIMATION_LIMIT {
            break;
        }
        out.push(Frame::from_parts(pixels, 0, 0, delay));
    }
    out
}

fn ready(picture: DynamicImage, max_px: u32) -> image::RgbaImage {
    let mut pixels = if picture.width().max(picture.height()) > max_px {
        picture.resize(max_px, max_px, FilterType::Triangle)
    } else {
        picture
    }
    .into_rgba8();
    for p in pixels.pixels_mut() {
        p.0.swap(0, 2);
    }
    pixels
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::{Rgb, RgbImage, Rgba, RgbaImage};

    /// A JPEG 200 x 100, red at the left and grey at the right, with the EXIF orientation `turned`.
    fn jpeg(turned: u8) -> Vec<u8> {
        let mut img = RgbImage::from_pixel(200, 100, Rgb([70, 70, 70]));
        for (x, _, p) in img.enumerate_pixels_mut() {
            if x < 100 {
                *p = Rgb([230, 20, 20]);
            }
        }
        let mut out = Vec::new();
        img.write_to(&mut Cursor::new(&mut out), ImageFormat::Jpeg)
            .unwrap();
        // the smallest EXIF there is: one entry, the orientation
        let tiff = [
            b"MM\0*\0\0\0\x08\0\x01\x01\x12\0\x03\0\0\0\x01\0".as_slice(),
            &[turned, 0, 0, 0, 0, 0, 0],
        ]
        .concat();
        let len = (2 + 6 + tiff.len()) as u16;
        let exif = [&[0xff, 0xe1], &len.to_be_bytes()[..], b"Exif\0\0", &tiff].concat();
        out.splice(2..2, exif);
        out
    }

    #[test]
    fn a_picture_is_shrunk_and_turned_upright() {
        let dir = std::env::temp_dir().join(format!("pmm-picture-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let read = |name: &str, bytes: &[u8], max: u32| {
            let path = dir.join(name);
            std::fs::write(&path, bytes).unwrap();
            decode_picture(&path, max)
        };
        let red = |f: &Frame, x: u32, y: u32| {
            let [b, _, r, _] = f.buffer().get_pixel(x, y).0;
            r > 180 && b < 60
        };
        let (frames, size) = read("横.jpg", &jpeg(1), 100).unwrap();
        assert_eq!(frames[0].buffer().dimensions(), (100, 50));
        assert_eq!((frames.len(), size), (1, 100 * 50 * 4));
        assert!(red(&frames[0], 10, 25) && !red(&frames[0], 90, 25));
        // held upright (6: turn it clockwise): what was at the left is on top
        let (frames, _) = read("縦.jpg", &jpeg(6), 1000).unwrap();
        assert_eq!(frames[0].buffer().dimensions(), (100, 200), "not enlarged");
        assert!(red(&frames[0], 50, 10) && !red(&frames[0], 50, 190));

        // an animation keeps its frames; the name says nothing
        let mut gif = Vec::new();
        let frame = |c| Frame::new(RgbaImage::from_pixel(40, 20, Rgba([c, 0, 0, 255])));
        image::codecs::gif::GifEncoder::new(&mut gif)
            .encode_frames([frame(200), frame(0)])
            .unwrap();
        let (frames, size) = read("動く.jpg", &gif, 20).unwrap();
        assert_eq!((frames.len(), size), (2, 2 * 20 * 10 * 4));

        assert!(read("壊れた.png", b"not a picture", 100).is_none());
        assert!(decode_picture(&dir.join("無い.jpg"), 100).is_none());
        std::fs::remove_dir_all(&dir).unwrap();
    }
}

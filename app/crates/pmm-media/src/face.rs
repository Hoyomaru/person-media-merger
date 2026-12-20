//! A face cut from its file's thumbnail at once, shown until `crops/` has a sharp one (design doc 6.4,
//! M1 plan 1.14). A port of the old pmm's `people/face_crop.face_jpeg`: the same box, the same margin, and
//! for a video the same cell of the 3 x 3 contact sheet (`analysis/thumbs.py`). Reads only the thumbnail;
//! never the media, never writes.

use std::path::{Path, PathBuf};

use image::imageops::FilterType;
use image::{Frame, RgbImage, RgbaImage};

/// Contact sheets (`analysis/thumbs.py`): 9 frames in 3 columns, each cell 160 px wide.
pub const CELL_WIDTH: u32 = 160;
pub const GRID_COLS: u32 = 3;
pub const GRID_CELLS: u32 = 9;
/// The size the old pmm showed faces at.
pub const FACE_PX: u32 = 112;
/// The size the screens ask `pmm-worker crops` for (its default).
pub const CROP_PX: u32 = 160;
/// The margin round the box, as a share of its longer side from the middle (`_cut`).
const MARGIN: f64 = 0.65;

/// `data_dir/thumbs/<id // 1000>/<id>.jpg`.
pub fn thumb_path(data_dir: &Path, file_id: i64) -> PathBuf {
    data_dir
        .join("thumbs")
        .join((file_id / 1000).to_string())
        .join(format!("{file_id}.jpg"))
}

/// `data_dir/crops/<id // 1000>/<id>_<size>.jpg`, what `pmm-worker crops` makes (design doc 4.3).
pub fn crop_path(data_dir: &Path, face_id: i64, size: u32) -> PathBuf {
    data_dir
        .join("crops")
        .join((face_id / 1000).to_string())
        .join(format!("{face_id}_{size}.jpg"))
}

/// Where the face's frame is.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Source {
    Image,
    /// `frames.idx` of the face's frame, and how many frames the file has.
    Video {
        idx: i64,
        frames: i64,
    },
}

/// A `faces` row with its file's size, as the database has them.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Face {
    pub source: Source,
    /// `files.width`, `files.height`: the picture as the analysis saw it.
    pub width: u32,
    pub height: u32,
    /// `faces.x1, y1, x2, y2` in that picture.
    pub bbox: [f64; 4],
}

/// The (column, row) of frame `idx` on the contact sheet of a video with `frames` frames, if it is
/// there: the sheet takes 9 frames evenly (`numpy.linspace`, then `round`, which rounds halves to even).
pub fn sheet_cell(idx: i64, frames: i64) -> Option<(u32, u32)> {
    let last = (frames - 1).max(0) as f64;
    let step = last / f64::from(GRID_CELLS - 1);
    let i = (0..GRID_CELLS).find(|&i| (f64::from(i) * step).round_ties_even() as i64 == idx)?;
    Some((i % GRID_COLS, i / GRID_COLS))
}

/// The face's box in thumbnail pixels, for a thumbnail `thumb_width` wide; `None` when the file's size
/// is not known or a video's frame is not on its sheet.
pub fn box_on_thumb(face: &Face, thumb_width: u32) -> Option<[f64; 4]> {
    if face.width == 0 {
        return None;
    }
    let (scale, ox, oy) = match face.source {
        Source::Image => (f64::from(thumb_width) / f64::from(face.width), 0.0, 0.0),
        Source::Video { idx, frames } => {
            let (col, row) = sheet_cell(idx, frames)?;
            let cell_w = f64::from(CELL_WIDTH);
            let cell_h =
                (cell_w * f64::from(face.height) / f64::from(face.width)).round_ties_even();
            (
                cell_w / f64::from(face.width),
                f64::from(col) * cell_w,
                f64::from(row) * cell_h,
            )
        }
    };
    let [x1, y1, x2, y2] = face.bbox.map(|v| v * scale);
    Some([ox + x1, oy + y1, ox + x2, oy + y2])
}

/// The box with the margin round it, as a `size` x `size` picture; `None` when it falls outside.
pub fn cut(img: &RgbImage, bbox: [f64; 4], size: u32) -> Option<RgbImage> {
    let [x1, y1, x2, y2] = bbox;
    let (cx, cy) = ((x1 + x2) / 2.0, (y1 + y2) / 2.0);
    let half = (x2 - x1).max(y2 - y1) * MARGIN;
    // As Python's int(): towards zero.
    let l = (cx - half).max(0.0) as i64;
    let t = (cy - half).max(0.0) as i64;
    let r = (cx + half).min(f64::from(img.width())) as i64;
    let b = (cy + half).min(f64::from(img.height())) as i64;
    if r - l < 2 || b - t < 2 {
        return None;
    }
    let (w, h) = ((r - l) as u32, (b - t) as u32);
    let crop = image::imageops::crop_imm(img, l as u32, t as u32, w, h).to_image();
    // Shrinking averages (cv2's INTER_AREA); enlarging is cubic, as in the old pmm.
    let filter = if w > size || h > size {
        FilterType::Triangle
    } else {
        FilterType::CatmullRom
    };
    Some(image::imageops::resize(&crop, size, size, filter))
}

/// The face cut from the thumbnail at `thumb`, `size` x `size`, as a frame ready for the GPU (BGRA) and
/// its size in bytes. `None` when the thumbnail is missing or unreadable, or the face is not on it; the
/// screen then shows a grey square.
pub fn face_from_thumb(thumb: &Path, face: &Face, size: u32) -> Option<(Frame, usize)> {
    let bytes = std::fs::read(thumb).ok()?;
    let img = image::load_from_memory_with_format(&bytes, image::ImageFormat::Jpeg)
        .ok()?
        .to_rgb8();
    let bbox = box_on_thumb(face, img.width())?;
    let cut = cut(&img, bbox, size)?;
    let mut pixels: RgbaImage = image::DynamicImage::ImageRgb8(cut).to_rgba8();
    for p in pixels.pixels_mut() {
        p.0.swap(0, 2);
    }
    let len = pixels.as_raw().len();
    Some((Frame::new(pixels), len))
}

/// Frame `idx` of a video with `frames` frames from its contact sheet at `thumb`, as a frame ready for the GPU
/// (BGRA) and its size in bytes; one that is not on the sheet gives the nearest that is. `None` when the sheet is
/// missing or unreadable.
pub fn frame_from_sheet(thumb: &Path, idx: i64, frames: i64) -> Option<(Frame, usize)> {
    let bytes = std::fs::read(thumb).ok()?;
    let img = image::load_from_memory_with_format(&bytes, image::ImageFormat::Jpeg)
        .ok()?
        .to_rgb8();
    let (w, h) = (img.width() / GRID_COLS, img.height() / GRID_COLS);
    if w == 0 || h == 0 {
        return None;
    }
    // the cells hold the first and the last frame, so one is found within the video's length
    let (col, row) = (0..=frames.max(1))
        .find_map(|d| sheet_cell(idx - d, frames).or(sheet_cell(idx + d, frames)))?;
    let cell = image::imageops::crop_imm(&img, col * w, row * h, w, h).to_image();
    let mut pixels: RgbaImage = image::DynamicImage::ImageRgb8(cell).to_rgba8();
    for p in pixels.pixels_mut() {
        p.0.swap(0, 2);
    }
    let len = pixels.as_raw().len();
    Some((Frame::new(pixels), len))
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::Rgb;

    const GREY: Rgb<u8> = Rgb([70, 70, 70]);

    struct TempDir(PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let dir = std::env::temp_dir().join(format!("pmm-face-{tag}-{}", std::process::id()));
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn paint(img: &mut RgbImage, (l, t, r, b): (u32, u32, u32, u32), c: Rgb<u8>) {
        for y in t..b {
            for x in l..r {
                img.put_pixel(x, y, c);
            }
        }
    }

    /// The colour at (x, y) of a BGRA frame, back in RGB.
    fn rgb_at(frame: &Frame, x: u32, y: u32) -> [u8; 3] {
        let [b, g, r, _] = frame.buffer().get_pixel(x, y).0;
        [r, g, b]
    }

    fn near(c: [u8; 3], want: [u8; 3]) -> bool {
        c.iter().zip(want).all(|(a, b)| a.abs_diff(b) < 40)
    }

    #[test]
    fn the_sheet_takes_frames_as_numpy_does() {
        // linspace(0, 4, 9) = 0, .5, 1, 1.5, 2, 2.5, 3, 3.5, 4; halves go to even: 0 0 1 2 2 2 3 4 4
        let cells: Vec<_> = (0..5).map(|i| sheet_cell(i, 5)).collect();
        assert_eq!(
            cells,
            [
                Some((0, 0)),
                Some((2, 0)),
                Some((0, 1)),
                Some((0, 2)),
                Some((1, 2))
            ]
        );
        // 20 frames: 0 2 5 7 10 12 14 17 19 (9.5 -> 10)
        assert_eq!(sheet_cell(10, 20), Some((1, 1)));
        assert_eq!(sheet_cell(1, 20), None);
        assert_eq!(sheet_cell(9, 20), None);
        // A single frame fills every cell; the first is taken.
        assert_eq!(sheet_cell(0, 1), Some((0, 0)));
        assert_eq!(sheet_cell(0, 0), Some((0, 0)));
    }

    #[test]
    fn a_face_from_an_image_thumbnail() {
        let tmp = TempDir::new("image");
        // A 1024 x 768 picture, its thumbnail 256 x 192 (a quarter); a red face at 100..140 x 60..100.
        let mut thumb = RgbImage::from_pixel(256, 192, GREY);
        paint(&mut thumb, (100, 60, 140, 100), Rgb([220, 30, 30]));
        let path = tmp.0.join("1.jpg");
        thumb
            .save_with_format(&path, image::ImageFormat::Jpeg)
            .unwrap();
        let face = Face {
            source: Source::Image,
            width: 1024,
            height: 768,
            bbox: [400.0, 240.0, 560.0, 400.0],
        };
        assert_eq!(box_on_thumb(&face, 256), Some([100.0, 60.0, 140.0, 100.0]));

        let (frame, bytes) = face_from_thumb(&path, &face, FACE_PX).unwrap();
        assert_eq!(
            (frame.buffer().width(), frame.buffer().height()),
            (112, 112)
        );
        assert_eq!(bytes, 112 * 112 * 4);
        // The face in the middle, the margin round it grey: 40 px + 2 x 6 px of margin each side.
        assert!(near(rgb_at(&frame, 56, 56), [220, 30, 30]));
        assert!(near(rgb_at(&frame, 3, 3), [70, 70, 70]));
    }

    #[test]
    fn a_face_from_a_video_contact_sheet() {
        let tmp = TempDir::new("video");
        // 1920 x 1080 frames: cells 160 x 90, the sheet 480 x 270.
        let mut sheet = RgbImage::from_pixel(480, 270, GREY);
        // Frame 3 of 5 is the 7th cell: column 0, row 2. A green face at 60..100 x 25..65 in it.
        paint(
            &mut sheet,
            (60, 180 + 25, 100, 180 + 65),
            Rgb([30, 200, 40]),
        );
        let path = tmp.0.join("2.jpg");
        sheet
            .save_with_format(&path, image::ImageFormat::Jpeg)
            .unwrap();
        let face = Face {
            source: Source::Video { idx: 3, frames: 5 },
            width: 1920,
            height: 1080,
            bbox: [720.0, 300.0, 1200.0, 780.0],
        };
        assert_eq!(box_on_thumb(&face, 480), Some([60.0, 205.0, 100.0, 245.0]));
        let (frame, _) = face_from_thumb(&path, &face, 64).unwrap();
        assert!(near(rgb_at(&frame, 32, 32), [30, 200, 40]));

        // A frame that is not on the sheet, or no size known: nothing.
        let off = Face {
            source: Source::Video { idx: 1, frames: 20 },
            ..face
        };
        assert!(face_from_thumb(&path, &off, 64).is_none());
        let unknown = Face { width: 0, ..face };
        assert!(face_from_thumb(&path, &unknown, 64).is_none());
    }

    #[test]
    fn a_frame_from_a_video_contact_sheet() {
        let tmp = TempDir::new("sheet");
        let mut sheet = RgbImage::from_pixel(480, 270, GREY);
        // 20 frames: frame 10 is the cell in the middle, 12 the one right of it
        paint(&mut sheet, (160, 90, 320, 180), Rgb([30, 200, 40]));
        let path = tmp.0.join("3.jpg");
        sheet
            .save_with_format(&path, image::ImageFormat::Jpeg)
            .unwrap();
        let mid = |idx: i64, frames: i64| {
            let (f, bytes) = frame_from_sheet(&path, idx, frames).unwrap();
            assert_eq!((f.buffer().width(), f.buffer().height()), (160, 90));
            assert_eq!(bytes, 160 * 90 * 4);
            rgb_at(&f, 80, 45)
        };
        assert!(near(mid(10, 20), [30, 200, 40]));
        assert!(near(mid(9, 20), [30, 200, 40]), "not on the sheet: 10");
        assert!(near(mid(12, 20), [70, 70, 70]));
        assert!(near(mid(0, 1), [70, 70, 70]));
        assert!(frame_from_sheet(&tmp.0.join("無い.jpg"), 0, 1).is_none());
    }

    #[test]
    fn a_box_at_the_edge_is_cut_short_and_one_outside_is_nothing() {
        let img = RgbImage::from_pixel(100, 100, GREY);
        // At the corner: the margin is cut off by the picture, the rest is stretched to the size.
        let c = cut(&img, [0.0, 0.0, 20.0, 20.0], 50).unwrap();
        assert_eq!((c.width(), c.height()), (50, 50));
        // Wholly outside.
        assert!(cut(&img, [300.0, 300.0, 320.0, 320.0], 50).is_none());
    }

    #[test]
    fn missing_or_broken_thumbnails_give_nothing() {
        let tmp = TempDir::new("missing");
        let face = Face {
            source: Source::Image,
            width: 100,
            height: 100,
            bbox: [10.0, 10.0, 50.0, 50.0],
        };
        assert!(face_from_thumb(&tmp.0.join("無い.jpg"), &face, 64).is_none());
        std::fs::write(tmp.0.join("壊れた.jpg"), b"not a jpeg").unwrap();
        assert!(face_from_thumb(&tmp.0.join("壊れた.jpg"), &face, 64).is_none());
    }

    #[test]
    fn paths_as_the_worker_writes_them() {
        let d = Path::new(r"D:\pmm");
        assert_eq!(
            thumb_path(d, 12345),
            Path::new(r"D:\pmm\thumbs\12\12345.jpg")
        );
        assert_eq!(thumb_path(d, 7), Path::new(r"D:\pmm\thumbs\0\7.jpg"));
        assert_eq!(
            crop_path(d, 4321, 160),
            Path::new(r"D:\pmm\crops\4\4321_160.jpg")
        );
    }
}

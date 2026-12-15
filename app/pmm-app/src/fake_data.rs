//! Made-up data for the hidden check and bench modes (M1 plan A3 and A7). Everything lives under
//! %TEMP%\pmm-m1 and is made by this program: no real photos, settings or databases are read, and
//! nothing that already exists is overwritten.

use std::fs;
use std::io;
use std::os::windows::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::Instant;

use image::{ImageBuffer, Rgb, RgbImage};

/// How many fake thumbnails the grid shows (as many as M0 measured with).
pub const THUMB_COUNT: u32 = 100_000;
const THUMB_LONG_SIDE: u32 = 256;

pub fn root_dir() -> PathBuf {
    std::env::temp_dir().join("pmm-m1")
}

/// Where the tools read the results by default (`--results` changes it).
pub fn default_results_dir() -> PathBuf {
    root_dir().join("results")
}

fn thumbs_dir() -> PathBuf {
    root_dir().join("thumbs")
}

/// The same layout as the current tool's: thumbs/<id / 1000>/<id>.jpg
pub fn thumb_path(id: u32) -> PathBuf {
    thumbs_dir()
        .join((id / 1000).to_string())
        .join(format!("{id}.jpg"))
}

/// The folders for the drop check (`t5-drop.ps1`).
pub fn explorer_dir() -> PathBuf {
    root_dir().join("explorer")
}

pub fn manifest_path() -> PathBuf {
    explorer_dir().join("manifest.txt")
}

/// Writes `bytes` to `path` only if nothing is there yet.
fn create_new(path: &Path, bytes: &[u8]) -> io::Result<()> {
    match fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(path)
    {
        Ok(mut f) => io::Write::write_all(&mut f, bytes),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Ok(()),
        Err(e) => Err(e),
    }
}

/// Landscape, portrait or square, by id.
fn thumb_size(id: u32) -> (u32, u32) {
    match id % 3 {
        0 => (THUMB_LONG_SIDE, THUMB_LONG_SIDE * 3 / 4),
        1 => (THUMB_LONG_SIDE * 3 / 4, THUMB_LONG_SIDE),
        _ => (THUMB_LONG_SIDE, THUMB_LONG_SIDE),
    }
}

/// A background colour from the id, so mix-ups show.
fn thumb_color(id: u32) -> [u8; 3] {
    let mut x = (u64::from(id) + 1).wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1;
    let mut next = || {
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        64 + (x % 160) as u8
    };
    [next(), next(), next()]
}

// 5x7 digits, one row per byte (low 5 bits).
const DIGITS: [[u8; 7]; 10] = [
    [0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E],
    [0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E],
    [0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F],
    [0x1F, 0x02, 0x04, 0x02, 0x01, 0x11, 0x0E],
    [0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02],
    [0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E],
    [0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E],
    [0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08],
    [0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E],
    [0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C],
];

/// A coloured picture with the id written on it in white.
fn render_thumb(id: u32) -> RgbImage {
    let (w, h) = thumb_size(id);
    let mut img: RgbImage = ImageBuffer::from_pixel(w, h, Rgb(thumb_color(id)));
    let text = id.to_string();
    let scale = 6u32;
    let advance = 6 * scale;
    let text_w = advance * text.len() as u32 - scale;
    let x0 = w.saturating_sub(text_w) / 2;
    let y0 = h.saturating_sub(7 * scale) / 2;
    for (i, ch) in text.bytes().enumerate() {
        for (row, bits) in DIGITS[usize::from(ch - b'0')].iter().enumerate() {
            for col in 0..5u32 {
                if bits & (0x10 >> col) == 0 {
                    continue;
                }
                for dy in 0..scale {
                    for dx in 0..scale {
                        let x = x0 + i as u32 * advance + col * scale + dx;
                        let y = y0 + row as u32 * scale + dy;
                        if x < w && y < h {
                            img.put_pixel(x, y, Rgb([255, 255, 255]));
                        }
                    }
                }
            }
        }
    }
    img
}

fn jpeg(img: &RgbImage) -> io::Result<Vec<u8>> {
    let mut buf = Vec::with_capacity(8 * 1024);
    image::codecs::jpeg::JpegEncoder::new_with_quality(&mut buf, 80)
        .encode_image(img)
        .map_err(io::Error::other)?;
    Ok(buf)
}

/// Makes the fake thumbnails once (about four minutes in a debug build; later starts skip it).
pub fn ensure_thumbs() -> io::Result<()> {
    let marker = thumbs_dir().join("complete.txt");
    if marker.exists() {
        return Ok(());
    }
    let started = Instant::now();
    eprintln!(
        "[data] making {THUMB_COUNT} fake thumbnails under {}",
        thumbs_dir().display()
    );
    for dir in 0..THUMB_COUNT.div_ceil(1000) {
        fs::create_dir_all(thumbs_dir().join(dir.to_string()))?;
    }
    let next = AtomicU32::new(0);
    let threads = std::thread::available_parallelism().map_or(4, |n| n.get());
    std::thread::scope(|s| -> io::Result<()> {
        let workers: Vec<_> = (0..threads)
            .map(|_| {
                s.spawn(|| -> io::Result<()> {
                    loop {
                        let id = next.fetch_add(1, Ordering::Relaxed);
                        if id >= THUMB_COUNT {
                            return Ok(());
                        }
                        let path = thumb_path(id);
                        if !path.exists() {
                            create_new(&path, &jpeg(&render_thumb(id))?)?;
                        }
                    }
                })
            })
            .collect();
        for w in workers {
            w.join()
                .map_err(|_| io::Error::other("a thumbnail thread panicked"))??;
        }
        Ok(())
    })?;
    create_new(&marker, format!("{THUMB_COUNT} thumbnails\n").as_bytes())?;
    eprintln!(
        "[data] thumbnails ready in {:.1}s",
        started.elapsed().as_secs_f64()
    );
    Ok(())
}

fn utf16_len(p: &Path) -> usize {
    p.as_os_str().encode_wide().count()
}

/// Folders (relative to `explorer_dir`) and their files: Japanese names, spaces, emoji, a combining
/// dakuten, a supplementary-plane kanji, a path past 260 characters and a folder of 1,000 files.
fn layout() -> Vec<(PathBuf, Vec<String>)> {
    let mut v: Vec<(PathBuf, Vec<String>)> = vec![
        (
            "日本語のフォルダ".into(),
            (1..=10).map(|i| format!("写真 {i:03}.jpg")).collect(),
        ),
        (
            "空白 入り の 名前".into(),
            vec!["動画 a b.mp4".into(), " 先頭に空白.jpg".into()],
        ),
        (
            "絵文字😀と濁点か\u{3099}".into(),
            vec!["顔 😀.jpg".into(), "家族👨\u{200D}👩\u{200D}👧.jpg".into()],
        ),
        (
            "サロゲート\u{20BB7}野家".into(),
            vec!["\u{20BB7}.jpg".into()],
        ),
        ("全角　ＡＢＣ（１）".into(), vec!["ｶﾀｶﾅ半角.jpg".into()]),
        (
            "千件".into(),
            (1..=1000).map(|i| format!("{i:04}.jpg")).collect(),
        ),
    ];
    // Nested folders until the files inside pass 260 characters.
    let mut long = PathBuf::from("長いパス");
    let segment = "とても長いフォルダの名前を何度も重ねて二百六十文字を超えるようにする";
    let base = utf16_len(&explorer_dir());
    let mut i = 0;
    while base + utf16_len(&long) < 300 {
        i += 1;
        long = long.join(format!("{i}_{segment}"));
    }
    v.push((
        long,
        vec!["奥の写真 01.jpg".into(), "奥の写真 02.jpg".into()],
    ));
    v
}

/// Makes the folders for the drop check once, with manifest.txt listing every path made (UTF-8, one
/// per line) so a drop can be checked character by character.
pub fn ensure_explorer_folders() -> io::Result<()> {
    let root = explorer_dir();
    if manifest_path().exists() {
        return Ok(());
    }
    fs::create_dir_all(&root)?;
    let jpg = jpeg(&render_thumb(1))?;
    let mut manifest = Vec::new();
    for (dir, files) in layout() {
        fs::create_dir_all(root.join(&dir))?;
        // Every folder on the way can be dropped too.
        let mut p = root.clone();
        for c in dir.components() {
            p.push(c);
            manifest.push(p.clone());
        }
        for f in files {
            let path = root.join(&dir).join(&f);
            create_new(&path, &jpg)?;
            manifest.push(path);
        }
    }
    manifest.sort();
    manifest.dedup();
    let text: String = manifest
        .iter()
        .map(|p| format!("{}\n", p.display()))
        .collect();
    create_new(&manifest_path(), text.as_bytes())?;
    eprintln!("[data] {} paths under {}", manifest.len(), root.display());
    Ok(())
}

/// Appends `line` to `dir/name` (a JSON Lines file the tools read) and prints it.
pub fn write_result(dir: &Path, name: &str, line: &str) {
    let _ = fs::create_dir_all(dir);
    if let Ok(mut f) = fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(dir.join(name))
    {
        let _ = io::Write::write_all(&mut f, format!("{line}\n").as_bytes());
    }
    println!("{line}");
}

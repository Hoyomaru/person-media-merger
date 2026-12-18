//! A file shown large over a screen's grid: an image from the file itself, others (videos among them) from their
//! thumbnail.

use std::path::PathBuf;

use gpui::{AnyElement, ObjectFit, StyledImage, div, img, prelude::*};

use crate::theme;

/// Files shown from the file itself.
const IMAGE_EXTS: [&str; 6] = ["jpg", "jpeg", "png", "gif", "webp", "bmp"];

pub fn large_box(path: Option<String>, thumb: Option<PathBuf>, caption: String) -> AnyElement {
    let is_image = path.as_deref().is_some_and(|p| {
        let ext = p.rsplit('.').next().unwrap_or("").to_lowercase();
        IMAGE_EXTS.contains(&ext.as_str())
    });
    let source: Option<PathBuf> = if is_image {
        path.map(PathBuf::from)
    } else {
        thumb.clone()
    };
    div()
        .id("large")
        .absolute()
        .inset_0()
        .flex()
        .flex_col()
        .bg(theme::bg())
        .child(
            div()
                .flex_1()
                .min_h_0()
                .overflow_hidden()
                .p_2()
                .flex()
                .justify_center()
                .when_some(source, |d, src| {
                    d.child(
                        img(src)
                            .size_full()
                            // else a portrait one is laid out by its own shape, higher than the box
                            .max_h_full()
                            .object_fit(ObjectFit::Contain)
                            .with_fallback(move || match &thumb {
                                Some(t) => img(t.clone())
                                    .size_full()
                                    .max_h_full()
                                    .object_fit(ObjectFit::Contain)
                                    .into_any_element(),
                                None => div().into_any_element(),
                            }),
                    )
                }),
        )
        .child(
            div()
                .flex()
                .flex_row()
                .gap_2()
                .p_1()
                .text_sm()
                .child(div().min_w_0().truncate().child(caption))
                .child(
                    div()
                        .flex_none()
                        .text_xs()
                        .text_color(theme::dim())
                        .child("← → 前・次 · Space / Esc 戻る"),
                ),
        )
        .into_any_element()
}

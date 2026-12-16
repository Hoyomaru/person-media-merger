//! The 「処理」 screen (design doc 6.3, M1 plan 1.16): runs pmm-worker, shows how far it got and can stop it,
//! and lists the past runs. In M1 it runs the scan, and the migration rehearsal (design doc 2.6): first a
//! pmm.toml drafted from the old config.toml (`config::draft_from_old`), for the owner to check, then
//! `migrate --dry-run` (checks and counts only), then `migrate`. The old pmm's files are only read.

use std::ffi::OsString;
use std::path::PathBuf;

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, SharedString, Subscription, Window,
    div, prelude::*, px,
};

use pmm_core::config::draft_from_old;
use pmm_db::reads::Run;
use pmm_worker_client::{State, Status};

use crate::session::{Job, JobKind, Session};
use crate::text_input::TextInput;
use crate::theme;

/// How many past runs are listed.
pub const RUNS: usize = 30;

/// The rehearsal's four places.
pub struct MigrateInputs {
    pub old_config: Entity<TextInput>,
    pub old_db: Entity<TextInput>,
    pub old_data: Entity<TextInput>,
    pub new_data: Entity<TextInput>,
}

pub struct ProcessScreen {
    session: Entity<Session>,
    runs: Vec<Run>,
    pub inputs: MigrateInputs,
    /// the draft (or the pmm.toml already there), and what happened to it
    pub draft: Option<(String, String)>,
    pub draft_error: Option<String>,
    generation: u64,
    focus: FocusHandle,
    _sub: Subscription,
}

impl ProcessScreen {
    pub fn new(session: Entity<Session>, cx: &mut Context<Self>) -> Self {
        let sub = cx.observe(&session, |this: &mut Self, s, cx| {
            let g = s.read(cx).generation;
            if g != this.generation {
                this.generation = g;
                this.reload(cx);
            }
            cx.notify();
        });
        let input = |cx: &mut Context<Self>| cx.new(|cx| TextInput::new("", cx));
        let inputs = MigrateInputs {
            old_config: input(cx),
            old_db: input(cx),
            old_data: input(cx),
            new_data: input(cx),
        };
        let mut p = ProcessScreen {
            generation: session.read(cx).generation,
            session,
            runs: Vec::new(),
            inputs,
            draft: None,
            draft_error: None,
            focus: cx.focus_handle(),
            _sub: sub,
        };
        p.reload(cx);
        p
    }

    pub fn runs(&self) -> &[Run] {
        &self.runs
    }

    pub fn reload(&mut self, cx: &mut Context<Self>) {
        let ro = self.session.read(cx).ro();
        if let Ok(r) = pmm_db::reads::runs(&ro.lock().unwrap(), RUNS) {
            self.runs = r;
        }
    }

    fn text(e: &Entity<TextInput>, cx: &App) -> String {
        e.read(cx).text().trim().trim_matches('"').to_owned()
    }

    /// The four places as typed (quotes from 「パスのコピー」 taken off).
    pub fn places(&self, cx: &App) -> [String; 4] {
        let i = &self.inputs;
        [&i.old_config, &i.old_db, &i.old_data, &i.new_data].map(|e| Self::text(e, cx))
    }

    /// Writes the draft pmm.toml into the new data_dir, unless one is already there (then shows that one).
    pub fn make_draft(&mut self, cx: &mut Context<Self>) {
        let [old_config, _, _, new_data] = self.places(cx);
        self.draft = None;
        self.draft_error = None;
        if old_config.is_empty() || new_data.is_empty() {
            self.draft_error = Some("旧 config.toml と新しい data_dir を書いてください".into());
            cx.notify();
            return;
        }
        let target = PathBuf::from(&new_data).join("pmm.toml");
        if let Ok(existing) = std::fs::read_to_string(&target) {
            self.draft = Some((
                format!(
                    "{} はもうあるので書きませんでした。今の中身:",
                    target.display()
                ),
                existing,
            ));
            cx.notify();
            return;
        }
        let made = std::fs::read_to_string(&old_config)
            .map_err(|e| format!("旧 config.toml を読めません: {e}"))
            .and_then(|old| draft_from_old(&old, &new_data).map_err(|e| e.to_string()))
            .and_then(|text| {
                std::fs::create_dir_all(&new_data)
                    .and_then(|()| std::fs::write(&target, &text))
                    .map_err(|e| format!("{} に書けません: {e}", target.display()))?;
                Ok(text)
            });
        match made {
            Ok(text) => {
                self.draft = Some((
                    format!(
                        "{} に下書きを書きました。確かめてから移行してください:",
                        target.display()
                    ),
                    text,
                ))
            }
            Err(e) => self.draft_error = Some(e),
        }
        cx.notify();
    }

    /// Whether the rehearsal can start, or what is missing.
    pub fn migrate_ready(&self, cx: &App) -> Result<(), String> {
        let [_, old_db, old_data, new_data] = self.places(cx);
        if old_db.is_empty() || old_data.is_empty() || new_data.is_empty() {
            return Err("旧 pmm.sqlite・旧 data_dir・新しい data_dir を書いてください".into());
        }
        if !PathBuf::from(&new_data).join("pmm.toml").is_file() {
            return Err("先に pmm.toml の下書きを作ってください".into());
        }
        Ok(())
    }

    pub fn start_migrate(&mut self, dry_run: bool, cx: &mut Context<Self>) {
        if self.migrate_ready(cx).is_err() {
            return;
        }
        let [_, old_db, old_data, new_data] = self.places(cx);
        let mut args: Vec<OsString> = vec![
            "migrate".into(),
            "--from".into(),
            old_db.into(),
            "--from-data".into(),
            old_data.into(),
            "--to-data".into(),
            new_data.into(),
        ];
        let kind = if dry_run {
            args.push("--dry-run".into());
            JobKind::MigrateCheck
        } else {
            JobKind::Migrate
        };
        self.session.update(cx, |s, cx| s.start_job(kind, args, cx));
    }

    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if k.modifiers.control || k.modifiers.alt {
            return;
        }
        // only when no input has the focus (typed letters reach the inputs first)
        match k.key.as_str() {
            "s" => self.session.update(cx, |s, cx| s.start_scan(cx)),
            "escape" => self.session.update(cx, |s, cx| s.cancel_job(cx)),
            _ => return,
        }
        cx.stop_propagation();
    }

    fn input_row(label: &'static str, input: &Entity<TextInput>) -> impl IntoElement {
        div()
            .flex()
            .flex_row()
            .items_center()
            .gap_2()
            .child(
                div()
                    .w(px(130.))
                    .text_xs()
                    .text_color(theme::dim())
                    .child(label),
            )
            .child(
                div()
                    .flex_1()
                    .px_1()
                    .border_1()
                    .border_color(theme::line())
                    .child(input.clone()),
            )
    }
}

/// One job's state in words: the phase, how far, and the end.
pub fn job_lines(job: &Job) -> Vec<String> {
    let s: &State = &job.state;
    let mut out = vec![job.kind.label().to_owned()];
    match &job.status {
        Status::Waiting => out.push(format!("順番待ち（{}枠）", job.kind.slot().label())),
        Status::Withdrawn => out.push("始まる前に取り消しました".to_owned()),
        Status::NotStarted(e) => out.push(format!("pmm-worker を起動できません: {e}")),
        Status::Running | Status::Ended(_) => {}
    }
    if let Some(p) = &s.phase {
        out.push(p.label.clone());
    }
    if let Some(p) = &s.progress {
        let mut t = match p.total {
            Some(total) => format!("{} / {}", p.done, total),
            None => format!("{} 件", p.done),
        };
        let mut counts: Vec<_> = p.counts.iter().filter(|(_, n)| **n > 0).collect();
        counts.sort();
        for (k, n) in counts {
            t.push_str(&format!("　{k} {n}"));
        }
        out.push(t);
    }
    if s.cancel_requested && s.exit.is_none() {
        out.push("止めています…".to_owned());
    }
    if let Some(exit) = &s.exit {
        out.push(exit.outcome.label().to_owned());
    }
    if let Some(r) = &s.result {
        let parts = result_numbers(r);
        if !parts.is_empty() {
            out.push(parts.join("・"));
        }
    }
    if let Some(e) = &s.error {
        out.push(e.message.clone());
    }
    if !s.items.is_empty() {
        out.push(format!(
            "注意 {} 件（最初: {}）",
            s.items.len(),
            s.items[0].message
        ));
    }
    out
}

/// A result's numbers, and the numbers one level down (migrate's `counts` and `thumbs`) as `outer.inner`.
fn result_numbers(r: &serde_json::Map<String, serde_json::Value>) -> Vec<String> {
    let mut parts = Vec::new();
    for (k, v) in r {
        if v.is_number() {
            parts.push(format!("{k} {v}"));
        } else if let Some(inner) = v.as_object() {
            for (ik, iv) in inner.iter().filter(|(_, iv)| iv.is_number()) {
                parts.push(format!("{k}.{ik} {iv}"));
            }
        }
    }
    parts.sort();
    parts
}

fn status_label(status: &str) -> &str {
    match status {
        "running" => "実行中",
        "done" => "終わった",
        "failed" => "失敗",
        "cancelled" => "取り消した",
        "aborted" => "止まった",
        other => other,
    }
}

impl Focusable for ProcessScreen {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for ProcessScreen {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let s = self.session.read(cx);
        // something to stop: a job running or waiting
        let running = s.jobs.iter().any(|j| !j.over());
        let scan_queued = s.queued(JobKind::Scan);
        let migrate_queued = s.queued(JobKind::Migrate) || s.queued(JobKind::MigrateCheck);
        // the running and waiting jobs, or else the last one that ended
        let mut shown: Vec<&Job> = s.jobs.iter().filter(|j| !j.over()).collect();
        if shown.is_empty() {
            shown.extend(s.shown_job());
        }
        let job: Vec<Vec<String>> = shown.into_iter().map(job_lines).collect();
        let job = (!job.is_empty()).then_some(job);
        let progress = s.running_jobs().next().and_then(|j| {
            let p = j.state.progress.as_ref()?;
            Some(p.done as f32 / p.total?.max(1) as f32)
        });
        let no_worker = s.worker.is_none();
        let error = s.error.clone();
        let ready = self.migrate_ready(cx);
        let section = |title: &'static str| {
            div()
                .pt_2()
                .text_sm()
                .text_color(theme::accent())
                .child(SharedString::from(title))
        };
        div()
            .id("process")
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .size_full()
            .flex()
            .flex_col()
            .child(
                div()
                    .id("process-body")
                    .flex_1()
                    .min_h_0()
                    .overflow_y_scroll()
                    .p_2()
                    .flex()
                    .flex_col()
                    .gap_1()
                    .when(no_worker, |d| {
                        d.child(div().text_sm().text_color(theme::bad()).child(
                            "pmm-worker が見つかりません。--worker で場所を指定して起動してください",
                        ))
                    })
                    .when_some(error, |d, e| d.child(div().text_sm().text_color(theme::bad()).child(e)))
                    .child(section("走査"))
                    .child(
                        div()
                            .text_xs()
                            .text_color(theme::dim())
                            .child("最上位フォルダを歩いて、DB をフォルダに合わせます（読むだけ）"),
                    )
                    .child(
                        div()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .child(theme::button(
                                "scan",
                                "走査する (S)",
                                !scan_queued && !no_worker,
                                cx.listener(|this, _, _, cx| {
                                    this.session.update(cx, |s, cx| s.start_scan(cx))
                                }),
                            ))
                            .child(theme::button(
                                "cancel",
                                "止める (Esc)",
                                running,
                                cx.listener(|this, _, _, cx| {
                                    this.session.update(cx, |s, cx| s.cancel_job(cx))
                                }),
                            )),
                    )
                    .when_some(job, |d, jobs| {
                        d.children(jobs.into_iter().map(|lines| {
                            div()
                                .p_1()
                                .bg(theme::panel())
                                .text_xs()
                                .flex()
                                .flex_col()
                                .children(lines.into_iter().map(|l| div().child(l)))
                        }))
                    })
                    .when_some(progress, |d, f| {
                        d.child(
                            div()
                                .h(px(4.))
                                .w_full()
                                .bg(theme::line())
                                .child(div().h_full().w(gpui::relative(f.clamp(0., 1.))).bg(theme::accent())),
                        )
                    })
                    .child(section("移行のリハーサル"))
                    .child(div().text_xs().text_color(theme::dim()).child(
                        "旧 pmm の DB と data_dir から新しい data_dir を作ります。旧には書きません。新しい data_dir は旧と同じドライブに作ってください（サムネをハードリンクで写すため）",
                    ))
                    .child(Self::input_row("旧 config.toml", &self.inputs.old_config))
                    .child(Self::input_row("旧 pmm.sqlite", &self.inputs.old_db))
                    .child(Self::input_row("旧 data_dir", &self.inputs.old_data))
                    .child(Self::input_row("新しい data_dir", &self.inputs.new_data))
                    .child(
                        div()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .child(theme::button(
                                "draft",
                                "1. pmm.toml の下書きを作る",
                                true,
                                cx.listener(|this, _, _, cx| this.make_draft(cx)),
                            ))
                            .child(theme::button(
                                "migrate-check",
                                "2. 検査だけ（--dry-run）",
                                !migrate_queued && !no_worker && ready.is_ok(),
                                cx.listener(|this, _, _, cx| this.start_migrate(true, cx)),
                            ))
                            .child(theme::button(
                                "migrate",
                                "3. 移行する",
                                !migrate_queued && !no_worker && ready.is_ok(),
                                cx.listener(|this, _, _, cx| this.start_migrate(false, cx)),
                            )),
                    )
                    .when_some(ready.err(), |d, why| {
                        d.child(div().text_xs().text_color(theme::dim()).child(why))
                    })
                    .when_some(self.draft_error.clone(), |d, e| {
                        d.child(div().text_xs().text_color(theme::bad()).child(e))
                    })
                    .when_some(self.draft.clone(), |d, (head, text)| {
                        d.child(div().text_xs().text_color(theme::good()).child(head)).child(
                            div()
                                .p_1()
                                .bg(theme::panel())
                                .text_xs()
                                .flex()
                                .flex_col()
                                .children(text.lines().take(60).map(|l| div().child(l.to_owned()))),
                        )
                    })
                    .child(section("履歴"))
                    .when(self.runs.is_empty(), |d| {
                        d.child(div().text_xs().text_color(theme::dim()).child("まだありません"))
                    })
                    .children(self.runs.iter().map(|r| {
                        div()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .text_xs()
                            .child(div().w(px(36.)).text_color(theme::dim()).child(r.id.to_string()))
                            .child(div().w(px(110.)).child(r.command.clone()))
                            .child(div().w(px(150.)).text_color(theme::dim()).child(r.started_at.clone()))
                            .child(status_label(&r.status).to_owned())
                    })),
            )
            .child(theme::key_hints(&[("S", "走査する"), ("Esc", "止める")]))
    }
}

#[cfg(test)]
mod tests {
    use super::result_numbers;

    #[test]
    fn result_numbers_take_one_level_down() {
        let r = serde_json::json!({
            "dry_run": false,
            "free_bytes": 5,
            "counts": {"files": 3, "faces": 2},
            "thumbs": {"linked": 4, "copied": 0},
            "unknown_roots": ["x"],
        });
        assert_eq!(
            result_numbers(r.as_object().unwrap()),
            [
                "counts.faces 2",
                "counts.files 3",
                "free_bytes 5",
                "thumbs.copied 0",
                "thumbs.linked 4"
            ]
        );
    }
}

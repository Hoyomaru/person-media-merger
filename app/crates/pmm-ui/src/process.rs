//! The 「処理」 screen (design doc 6.3, M1 plan 1.16, M2 plan 2.9): runs pmm-worker, shows how far it got and
//! can stop it, and lists the past runs. It queues the scan, analyze, folder-stats and match-people, and
//! 「全部まとめて」 (all of them in turn, with the person sync before match-people; a step that does not end
//! well stops the rest). The waiting jobs can be raised or taken off, and the running ones stopped, one by
//! one.

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, SharedString, Subscription, Window,
    div, prelude::*, px,
};

use pmm_db::reads::Run;
use pmm_worker_client::{State, Status};

use crate::session::{Chain, ChainState, Job, JobKind, Session};
use crate::theme;
use pmm_worker_client::JobId;

/// How many past runs are listed.
pub const RUNS: usize = 30;

pub struct ProcessScreen {
    session: Entity<Session>,
    runs: Vec<Run>,
    generation: u64,
    /// photos and videos that could not be analysed
    pub failed_files: i64,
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
        let mut p = ProcessScreen {
            generation: session.read(cx).generation,
            session,
            runs: Vec::new(),
            failed_files: 0,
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
        let conn = ro.lock().unwrap();
        if let Ok(r) = pmm_db::reads::runs(&conn, RUNS) {
            self.runs = r;
        }
        if let Ok(n) = pmm_db::reads::failed_files(&conn) {
            self.failed_files = n;
        }
    }

    fn on_key(&mut self, ev: &KeyDownEvent, _: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if k.modifiers.control || k.modifiers.alt {
            return;
        }
        match k.key.as_str() {
            "s" => self.session.update(cx, |s, cx| s.start_scan(cx)),
            "a" => self.session.update(cx, |s, cx| s.start_all(cx)),
            "escape" => self.session.update(cx, |s, cx| s.cancel_job(cx)),
            _ => return,
        }
        cx.stop_propagation();
    }
}

/// The jobs the screen runs one by one, with their buttons.
const RUNNABLE: [(JobKind, &str); 4] = [
    (JobKind::Scan, "走査する (S)"),
    (JobKind::Analyze, "解析する"),
    (JobKind::FolderStats, "推定する"),
    (JobKind::MatchPeople, "候補を作る"),
];

/// A length of time, roughly.
pub(crate) fn about(seconds: f64) -> String {
    let minutes = seconds / 60.;
    if minutes < 1. {
        "1 分以内".into()
    } else if minutes < 90. {
        format!("約 {minutes:.0} 分")
    } else {
        format!("約 {:.1} 時間", minutes / 60.)
    }
}

/// A run of several steps in one line: the steps done, running and left, and where it stopped. True: it stopped.
pub fn chain_line(c: &Chain) -> (String, bool) {
    let steps: Vec<String> = c
        .steps
        .iter()
        .enumerate()
        .map(|(i, step)| {
            let mark = if i < c.at {
                "済"
            } else if i > c.at {
                "…"
            } else {
                match c.state {
                    ChainState::Running => "実行中",
                    ChainState::Stopped(_) => "止まった",
                    ChainState::Done => "済",
                }
            };
            format!("{}（{mark}）", step.label())
        })
        .collect();
    let mut line = format!("{}: {}", c.title, steps.join(" → "));
    if let Some(n) = c.persons_made.filter(|n| *n > 0) {
        line.push_str(&format!("。人物を {n} 人作りました"));
    }
    match &c.state {
        ChainState::Running => (line, false),
        ChainState::Done => (format!("{line}。終わりました"), false),
        ChainState::Stopped(why) => (format!("{line}。{why}。後は流していません"), true),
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
        if let Some(eta) = p.eta_s.filter(|e| *e > 0. && s.exit.is_none()) {
            t.push_str(&format!("　あと {}", about(eta)));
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
        if job.kind == JobKind::Framegrab {
            let n = |k: &str| r.get(k).and_then(serde_json::Value::as_u64).unwrap_or(0);
            out.push(format!(
                "{} 枚・{} 組を精査しました（見つかった {} 枚、残り {} 枚）",
                n("processed"),
                n("processed_pairs"),
                n("matched"),
                n("left")
            ));
        } else {
            let parts = result_numbers(r);
            if !parts.is_empty() {
                out.push(parts.join("・"));
            }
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

/// A result's numbers, and the numbers one level down (`timings`) as `outer.inner`.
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
        let can_search = !s.queued(JobKind::Framegrab) && s.worker.is_some();
        // something to stop: a job running or waiting
        let running =
            s.jobs.iter().any(|j| !j.over()) || s.chain.as_ref().is_some_and(Chain::running);
        let all_running = s.chain.as_ref().is_some_and(Chain::running);
        let chain = s.chain.as_ref().map(chain_line);
        let runnable: Vec<(JobKind, bool)> =
            RUNNABLE.iter().map(|&(k, _)| (k, !s.queued(k))).collect();
        // the running and waiting jobs, or else the last one that ended
        let mut shown: Vec<&Job> = s.jobs.iter().filter(|j| !j.over()).collect();
        if shown.is_empty() {
            shown.extend(s.shown_job());
        }
        let cards: Vec<(JobId, bool, bool, Vec<String>)> = shown
            .into_iter()
            .map(|j| (j.id, j.waiting(), j.running(), job_lines(j)))
            .collect();
        let has_log = s.log_path().is_file();
        let progress = s.running_jobs().next().and_then(|j| {
            let p = j.state.progress.as_ref()?;
            Some(p.done as f32 / p.total?.max(1) as f32)
        });
        let no_worker = s.worker.is_none();
        let can_retry = !no_worker && !s.queued(JobKind::RetryErrors);
        let failed_files = self.failed_files;
        let error = s.error.clone();
        let nightly = s.nightly.as_ref().map(|n| (n.line(), n.went_well()));
        let stale = s.stale_candidates();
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
                    .child(section("走査・解析・推定・候補作り"))
                    .child(div().text_xs().text_color(theme::dim()).child(
                        "走査は最上位フォルダを歩いて DB をフォルダに合わせます（読むだけ）。解析・推定・候補作りは GPU の枠で 1 つずつ、走査はファイルの枠で、並んで動きます",
                    ))
                    .when_some(stale, |d, t| {
                        d.child(div().text_sm().text_color(theme::warn()).child(t))
                    })
                    .child(
                        div().flex().flex_row().flex_wrap().gap_2().children(
                            runnable.into_iter().zip(RUNNABLE).map(|((kind, free), (_, label))| {
                                theme::button(
                                    kind.label(),
                                    label,
                                    free && !no_worker,
                                    cx.listener(move |this, _, _, cx| {
                                        this.session.update(cx, |s, cx| s.start(kind, cx))
                                    }),
                                )
                            }),
                        ),
                    )
                    .when(failed_files > 0, |d| {
                        d.child(
                            div()
                                .flex()
                                .flex_row()
                                .items_center()
                                .gap_2()
                                .child(div().text_xs().text_color(theme::warn()).child(format!(
                                    "解析できないファイルが {failed_files} 件あります（壊れているなど。ふだんの解析では読み直しません）"
                                )))
                                .child(theme::button(
                                    "retry-errors",
                                    "もう一度解析する",
                                    can_retry,
                                    cx.listener(|this, _, _, cx| {
                                        this.session
                                            .update(cx, |s, cx| s.start(JobKind::RetryErrors, cx))
                                    }),
                                )),
                        )
                    })
                    .child(
                        div()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .child(theme::button(
                                "all",
                                "全部まとめて (A)",
                                !all_running && !no_worker,
                                cx.listener(|this, _, _, cx| {
                                    this.session.update(cx, |s, cx| s.start_all(cx))
                                }),
                            ))
                            .child(theme::button(
                                "cancel",
                                "全部止める (Esc)",
                                running,
                                cx.listener(|this, _, _, cx| {
                                    this.session.update(cx, |s, cx| s.cancel_job(cx))
                                }),
                            ))
                            .child(theme::button(
                                "log",
                                "ログを開く",
                                has_log,
                                cx.listener(|this, _, _, cx| {
                                    let path = this.session.read(cx).log_path();
                                    cx.open_with_system(&path);
                                }),
                            )),
                    )
                    .when_some(nightly, |d, (line, well)| {
                        d.child(
                            div()
                                .text_xs()
                                .text_color(if well { theme::dim() } else { theme::warn() })
                                .child(line),
                        )
                    })
                    .when_some(chain, |d, (line, bad)| {
                        d.child(
                            div()
                                .text_xs()
                                .text_color(if bad { theme::bad() } else { theme::text() })
                                .child(line),
                        )
                    })
                    .children(cards.into_iter().map(|(id, waiting, running, lines)| {
                        div()
                            .p_1()
                            .bg(theme::panel())
                            .text_xs()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .flex()
                                    .flex_col()
                                    .children(lines.into_iter().map(|l| div().child(l))),
                            )
                            .when(waiting, |d| {
                                d.child(theme::button(
                                    ("raise", id as usize),
                                    "先に",
                                    true,
                                    cx.listener(move |this, _, _, cx| {
                                        this.session.update(cx, |s, cx| s.raise(id, cx))
                                    }),
                                ))
                            })
                            .when(waiting || running, |d| {
                                d.child(theme::button(
                                    ("cancel-one", id as usize),
                                    if running { "止める" } else { "取り消す" },
                                    true,
                                    cx.listener(move |this, _, _, cx| {
                                        this.session.update(cx, |s, cx| s.cancel(id, cx))
                                    }),
                                ))
                            })
                    }))
                    .when_some(progress, |d, f| {
                        d.child(
                            div()
                                .h(px(4.))
                                .w_full()
                                .bg(theme::line())
                                .child(div().h_full().w(gpui::relative(f.clamp(0., 1.))).bg(theme::accent())),
                        )
                    })
                    .child(section("切り抜き探し"))
                    .child(div().text_xs().text_color(theme::dim()).child(
                        "まだ調べていない画像を、似ている順に全部精査します（NAS から読みます。途中で止めても、次は続きから。「全部まとめて」と毎晩の取り込みでも、候補作りのあとに流れます）",
                    ))
                    .child(
                        div().flex().flex_row().child(theme::button(
                            "framegrab",
                            "残り全部を探す",
                            can_search,
                            cx.listener(|this, _, _, cx| {
                                this.session
                                    .update(cx, |s, cx| s.start(JobKind::Framegrab, cx))
                            }),
                        )),
                    )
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
            .child(theme::key_hints(&[
                ("S", "走査する"),
                ("A", "全部まとめて"),
                ("Esc", "全部止める"),
            ]))
    }
}

#[cfg(test)]
mod tests {
    use super::{about, result_numbers};

    #[test]
    fn a_length_of_time_in_words() {
        assert_eq!(about(20.), "1 分以内");
        assert_eq!(about(600.), "約 10 分");
        assert_eq!(about(18000.), "約 5.0 時間");
    }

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

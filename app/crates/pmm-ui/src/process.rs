//! The 「処理」 screen (design doc 6.3, M1 plan 1.16, M2 plan 2.9): runs pmm-worker, shows how far it got and
//! can stop it, and lists the past runs. It queues the scan, analyze, folder-stats and match-people, and
//! 「全部まとめて」 (all of them and the frame-grab search in turn, with the person sync before match-people; a step that
//! does not end well stops the rest). The waiting jobs can be raised or taken off, and the running ones stopped, one by
//! one.

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, Rgba, Subscription, Window, div,
    prelude::*, px,
};
use gpui_kit::component::scroll::ScrollableElement;

use pmm_db::reads::Run;
use pmm_worker_client::{Outcome, Slot, State, Status};

use crate::record::short_time;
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
const RUNNABLE: [(JobKind, &str); 5] = [
    (JobKind::Scan, "走査する"),
    (JobKind::Analyze, "解析する"),
    (JobKind::FolderStats, "推定する"),
    (JobKind::MatchPeople, "候補を作る"),
    (JobKind::Framegrab, "切り抜きを探す"),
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
    // of one that ended well, what came out of it says enough
    let well = s.exit.is_some() && s.error.is_none() && s.result.is_some();
    if let Some(p) = s.phase.as_ref().filter(|_| !well) {
        out.push(p.label.clone());
    }
    if let Some(p) = s.progress.as_ref().filter(|_| !well) {
        let mut t = match p.total {
            Some(total) => format!("{} / {}", p.done, total),
            None => format!("{} 件", p.done),
        };
        let counts = COUNTS
            .iter()
            .filter_map(|(key, word)| Some((word, *p.counts.get(*key)?)));
        for (word, n) in counts.filter(|(_, n)| *n > 0) {
            t.push_str(&format!("　{word} {n}"));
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
            let line = result_line(r);
            if !line.is_empty() {
                out.push(line);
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

/// The numbers of pmm-worker worth telling the owner, in its words and theirs. The others (how many are as they were,
/// how long each part took) stay in `worker_runs`.
const COUNTS: [(&str, &str); 15] = [
    ("new", "新しい"),
    ("changed", "変わった"),
    ("moved", "移っていた"),
    ("renamed", "名前が変わった"),
    ("missing", "なくなった"),
    ("made", "作った"),
    ("match", "見つかった"),
    ("matched", "見つかった"),
    ("needs_check", "役割を確かめる"),
    ("retry", "次に持ち越し"),
    ("retried", "次に持ち越し"),
    ("error", "失敗"),
    ("errors", "失敗"),
    ("failed", "失敗"),
    ("found", "見つかった"),
];

/// What came out of a job, in words: 「新しい 12・失敗 1」.
fn result_line(r: &serde_json::Map<String, serde_json::Value>) -> String {
    let said = COUNTS.iter().filter_map(|(key, word)| {
        let n = r.get(*key)?.as_u64().filter(|n| *n > 0)?;
        Some(format!("{word} {n}"))
    });
    said.collect::<Vec<_>>().join("・")
}

/// The screens' own work (thumbnails, crops), when it ended as it should: nothing to tell of.
fn unasked(j: &Job) -> bool {
    let fine = match &j.status {
        Status::Withdrawn => true,
        Status::Ended(exit) => matches!(exit.outcome, Outcome::Done | Outcome::Cancelled),
        _ => false,
    };
    fine && j.kind.slot() == Slot::Cpu
}

/// A pmm-worker command as the screens call it.
fn command_label(command: &str) -> &str {
    let all = [
        JobKind::Scan,
        JobKind::Analyze,
        JobKind::FolderStats,
        JobKind::MatchPeople,
        JobKind::Framegrab,
        JobKind::Thumbs,
        JobKind::Crops,
    ];
    all.into_iter()
        .find(|k| k.command() == command)
        .map_or(command, |k| k.label())
}

/// How the past run at `at` ended, for what is worth a word: nothing of one that is done. `running`: the commands that
/// run now. A worker that was killed leaves its run at `running` for good, so only the newest one of a command that
/// does run is said to.
pub fn run_state(runs: &[Run], at: usize, running: &[&str]) -> Option<(String, Rgba)> {
    let r = &runs[at];
    let newest = || runs[..at].iter().all(|n| n.command != r.command);
    let (word, color) = match r.status.as_str() {
        "done" => return None,
        "running" if running.contains(&r.command.as_str()) && newest() => {
            ("実行中", theme::accent())
        }
        "running" => ("終わりの記録なし", theme::warn()),
        "failed" => ("失敗", theme::bad()),
        "cancelled" => ("取り消した", theme::dim()),
        "aborted" => ("止まった", theme::warn()),
        other => (other, theme::dim()),
    };
    Some((word.to_owned(), color))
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
        let running =
            s.jobs.iter().any(|j| !j.over()) || s.chain.as_ref().is_some_and(Chain::running);
        let all_running = s.chain.as_ref().is_some_and(Chain::running);
        let chain = s.chain.as_ref().map(chain_line);
        let runnable: Vec<(JobKind, bool)> =
            RUNNABLE.iter().map(|&(k, _)| (k, !s.queued(k))).collect();
        // the running and waiting jobs, or else the last one that ended
        let mut shown: Vec<&Job> = s.jobs.iter().filter(|j| !j.over()).collect();
        if shown.is_empty() {
            shown.extend(s.jobs.iter().find(|j| j.over() && !unasked(j)));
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
        let commands: Vec<&str> = s.running_jobs().map(|j| j.kind.command()).collect();
        let runs: Vec<_> = (0..self.runs.len())
            .map(|at| (&self.runs[at], run_state(&self.runs, at, &commands)))
            .collect();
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
                    .when_some(stale, |d, t| {
                        d.child(div().text_sm().text_color(theme::warn()).child(t))
                    })
                    .child(
                        div()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .child(theme::button(
                                "all",
                                "全部まとめて",
                                !all_running && !no_worker,
                                cx.listener(|this, _, _, cx| {
                                    this.session.update(cx, |s, cx| s.start_all(cx))
                                }),
                            ))
                            .child(theme::button(
                                "cancel",
                                "全部止める",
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
                    .child(theme::heading("1 つずつ"))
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
                                .child(div().text_sm().text_color(theme::warn()).child(format!(
                                    "解析できないファイルが {failed_files} 件あります"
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
                    .child(theme::heading("履歴"))
                    .when_some(nightly, |d, (line, well)| {
                        d.child(
                            div()
                                .text_xs()
                                .text_color(if well { theme::dim() } else { theme::warn() })
                                .child(line),
                        )
                    })
                    .when(self.runs.is_empty(), |d| {
                        d.child(div().text_xs().text_color(theme::dim()).child("まだありません"))
                    })
                    .children(runs.into_iter().map(|(r, state)| {
                        div()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .text_xs()
                            .child(
                                div()
                                    .w(px(80.))
                                    .text_color(theme::dim())
                                    .child(short_time(&r.started_at)),
                            )
                            .child(div().w(px(110.)).child(command_label(&r.command).to_owned()))
                            .when_some(state, |d, (word, color)| {
                                d.child(div().text_color(color).child(word))
                            })
                    }))
                    .overflow_y_scrollbar(),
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
    use pmm_db::reads::Run;

    use super::{about, result_line, run_state};

    #[test]
    fn a_length_of_time_in_words() {
        assert_eq!(about(20.), "1 分以内");
        assert_eq!(about(600.), "約 10 分");
        assert_eq!(about(18000.), "約 5.0 時間");
    }

    #[test]
    fn a_run_is_running_only_while_its_worker_is() {
        let run = |command: &str, status: &str| Run {
            id: 0,
            command: command.into(),
            args_json: "{}".into(),
            started_at: "2026-12-25T03:00:09.603".into(),
            finished_at: None,
            status: status.into(),
            data_version: None,
            summary_json: None,
        };
        // newest first; the older search was killed days ago
        let runs = [
            run("framegrab", "running"),
            run("scan", "done"),
            run("framegrab", "running"),
            run("analyze", "failed"),
        ];
        let words = |running: &[&str]| -> Vec<Option<String>> {
            (0..runs.len())
                .map(|at| run_state(&runs, at, running).map(|(word, _)| word))
                .collect()
        };
        let (dead, failed) = (Some("終わりの記録なし".into()), Some("失敗".into()));
        assert_eq!(
            words(&["framegrab"]),
            [Some("実行中".into()), None, dead.clone(), failed.clone()]
        );
        assert_eq!(words(&["scan"]), [dead.clone(), None, dead, failed]);
    }

    #[test]
    fn a_result_says_what_changed_and_what_failed() {
        let line = |r: serde_json::Value| result_line(r.as_object().unwrap());
        let scan = serde_json::json!({
            "new": 12, "changed": 0, "unchanged": 90_000, "errors": 1,
            "folders": {"new": 3, "gone": 0}, "unreachable": [],
        });
        assert_eq!(line(scan), "新しい 12・失敗 1");
        let crops = serde_json::json!({"made": 0, "skipped": 4, "failed": 0});
        assert_eq!(line(crops), "");
    }
}

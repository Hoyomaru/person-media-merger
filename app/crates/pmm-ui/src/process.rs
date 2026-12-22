//! The 「処理」 screen (design doc 6.3, M1 plan 1.16, M2 plan 2.9): runs pmm-worker, shows how far it got and
//! can stop it, and lists the past runs. It queues the scan, analyze, folder-stats and match-people, and
//! 「全部まとめて」 (all of them in turn, with the person sync before match-people; a step that does not end
//! well stops the rest). The waiting jobs can be raised or taken off, and the running ones stopped, one by
//! one. `reembed` (models plan 3.18) has its own buttons, with how many files are left and about how long they take:
//! it is no part of 「全部まとめて」. Nor is `compare-models` (3.20), whose last result is shown as a table
//! (`compared`); under it the owner switches to the new face model (3.22), asked once more as there is no way back.
//! `framegrab --measure` (M4 plan 4.2) is run from its own button too, its last result shown as a table (`measured`).

use gpui::{
    App, Context, Entity, FocusHandle, Focusable, KeyDownEvent, SharedString, Subscription, Task,
    Window, div, prelude::*, px,
};

use pmm_db::reads::Run;
use pmm_worker_client::{State, Status};

use crate::compared::{self, Compared};
use crate::measured::{self, Measured};
use crate::session::{Chain, ChainState, Job, JobKind, Session};
use crate::theme;
use pmm_worker_client::JobId;

/// How many past runs are listed.
pub const RUNS: usize = 30;

/// How many files the trial run of `reembed` reads.
pub const TRIAL: u32 = 500;

/// How many images 「少しだけ流して速さを測る」 checks.
pub const FRAMEGRAB_TRIAL: u32 = 200;

/// What `reembed` has left.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Left {
    pub files: i64,
    /// files per second of the last run that ended well
    pub speed: Option<f64>,
}

pub struct ProcessScreen {
    session: Entity<Session>,
    runs: Vec<Run>,
    generation: u64,
    /// `None`: not counted yet, or why it cannot be
    pub left: Option<Result<Left, String>>,
    /// the database may have changed since `left` was counted
    left_old: bool,
    counting: Option<Task<()>>,
    /// what the last `compare-models` found
    pub compared: Option<Compared>,
    /// what the last `framegrab --measure` found
    pub measured: Option<Measured>,
    /// the candidates are made from the new face model already
    pub switched: bool,
    /// 「新しいモデルに切り替える」 was pressed once: the question is on the screen
    pub asking_switch: bool,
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
            left: None,
            left_old: true,
            counting: None,
            compared: None,
            measured: None,
            switched: false,
            asking_switch: false,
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
        if let Ok(c) = compared::last(&conn) {
            self.compared = c;
        }
        if let Ok(m) = measured::last(&conn) {
            self.measured = m;
        }
        if let Ok(new) = pmm_db::sorting::new_face_model(&conn) {
            self.switched = new;
        }
        self.left_old = true;
    }

    /// 「新しいモデルに切り替える」: asks, with how many files lack the new vectors.
    pub fn ask_switch(&mut self, cx: &mut Context<Self>) {
        self.asking_switch = !self.switched;
        cx.notify();
    }

    /// The answer to it.
    pub fn answer_switch(&mut self, yes: bool, cx: &mut Context<Self>) {
        if std::mem::take(&mut self.asking_switch) && yes {
            self.session.update(cx, |s, cx| s.switch_face_model(cx));
        }
        cx.notify();
    }

    /// Counts what `reembed` has left, unless that is known or being counted. Called while the screen is drawn, so
    /// nothing is counted for a screen nobody sees; on a connection of its own, so no other read waits for it.
    fn count_left(&mut self, cx: &mut Context<Self>) {
        if !self.left_old || self.counting.is_some() {
            return;
        }
        self.left_old = false;
        let db = self.session.read(cx).data_dir.join(pmm_db::DB_NAME);
        let work = cx.background_executor().spawn(async move {
            let conn = pmm_db::open_read_only(&db).map_err(|e| e.to_string())?;
            left(&conn).map_err(|e| e.to_string())
        });
        self.counting = Some(cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |p, cx| {
                p.left = Some(got);
                p.counting = None;
                cx.notify();
            });
        }));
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

fn left(conn: &rusqlite::Connection) -> rusqlite::Result<Left> {
    let speed = pmm_db::reads::last_done_run(conn, "reembed")?
        .and_then(|r| serde_json::from_str::<serde_json::Value>(&r.summary_json?).ok())
        .and_then(|s| s["timings"]["files_per_s"].as_f64())
        .filter(|v| *v > 0.);
    Ok(Left {
        files: pmm_db::reads::lacking_new_vectors(conn)?,
        speed,
    })
}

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

/// What `reembed` has left, in one line.
pub fn left_line(left: Option<&Result<Left, String>>) -> String {
    match left {
        None => "残りの件数を数えています…".into(),
        Some(Err(e)) => format!("残りの件数を数えられません: {e}"),
        Some(Ok(Left { files: 0, .. })) => "解析済みのファイルには、全部そろっています".into(),
        Some(Ok(Left { files, speed })) => match speed {
            Some(v) => format!(
                "残り {files} 件（前に終わった回の速さで {}）",
                about(*files as f64 / v)
            ),
            None => format!("残り {files} 件（かかる時間は、一度流すとわかります）"),
        },
    }
}

/// `reembed`'s result in words: the share that did not match says whether to go on (models plan 3.19).
fn reembed_result(r: &serde_json::Map<String, serde_json::Value>) -> String {
    let n = |k: &str| r.get(k).and_then(serde_json::Value::as_u64).unwrap_or(0);
    let (done, unmatched, errors, retried) = (n("done"), n("unmatched"), n("errors"), n("retried"));
    let all = done + unmatched + errors + retried;
    if all == 0 {
        return "足すものがありませんでした".into();
    }
    let mut t = format!(
        "{done} 件に足しました。顔かコマが合わず足さなかった {unmatched} 件（{:.1}%）・エラー {errors} 件・次に回した {retried} 件",
        unmatched as f64 * 100. / all as f64
    );
    if let Some(s) = r
        .get("timings")
        .and_then(|t| t.get("total_s"))
        .and_then(serde_json::Value::as_f64)
    {
        t.push_str(&format!("。かかった時間 {}", about(s)));
    }
    t
}

/// What the owner is asked before the switch.
pub fn switch_question(left: &Left) -> String {
    let lacking = match left.files {
        0 => "新しい特徴は全部そろっています。".to_owned(),
        n => format!(
            "新しい特徴がそろっていないファイルが {n} 件あります。切り替えると、足すまでその顔は候補作りに使われず、候補が減ります。"
        ),
    };
    format!(
        "{lacking}切り替えると、すぐに推定と候補作りをやり直します。古いモデルに戻すボタンはありません。切り替えますか？"
    )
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
        if job.kind == JobKind::Reembed {
            out.push(reembed_result(r));
        } else if job.kind == JobKind::CompareModels {
            out.push("結果は下の「新旧のモデルの比較」に出しました".into());
        } else if job.kind == JobKind::MeasureFramegrab {
            out.push("結果は下の「切り抜き探しのしきい値」に出しました".into());
        } else if job.kind == JobKind::Framegrab {
            let n = |k: &str| r.get(k).and_then(serde_json::Value::as_u64).unwrap_or(0);
            out.push(format!(
                "{} 枚・{} 組を精査しました（見つかった {} 枚、残り {} 枚）。速さは下の「切り抜き探しのしきい値」に出しました",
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

/// What `compare-models` found: a table of the two face models, and the rest in lines below it.
fn compared_table(c: Compared) -> impl IntoElement {
    let line = |cells: [String; 3], head: bool| {
        let [label, old, new] = cells;
        div()
            .flex()
            .flex_row()
            .gap_2()
            .when(head, |d| d.text_color(theme::dim()))
            .child(div().w(px(330.)).child(label))
            .child(div().w(px(250.)).child(old))
            .child(div().w(px(250.)).child(new))
    };
    let head = ["", "古いモデル", "新しいモデル"].map(str::to_owned);
    div()
        .p_1()
        .bg(theme::panel())
        .text_xs()
        .flex()
        .flex_col()
        .gap_1()
        .child(
            div()
                .text_color(theme::dim())
                .child(format!("{} の結果", c.at)),
        )
        .when(!c.rows.is_empty(), |d| d.child(line(head, true)))
        .children(c.rows.into_iter().map(|r| line(r, false)))
        .children(c.notes.into_iter().map(|n| div().child(n)))
}

/// What `framegrab --measure` found: a row per threshold (the one set now marked), and the rest in lines below.
fn measured_table(m: Measured) -> impl IntoElement {
    const WIDTHS: [f32; 6] = [70., 190., 190., 130., 130., 130.];
    let line = |cells: Vec<String>, dim: bool, mark: bool| {
        div()
            .flex()
            .flex_row()
            .gap_2()
            .when(dim, |d| d.text_color(theme::dim()))
            .when(mark, |d| d.text_color(theme::accent()))
            .children(
                cells
                    .into_iter()
                    .zip(WIDTHS)
                    .map(|(c, w)| div().w(px(w)).child(c)),
            )
            .when(mark, |d| d.child("← 今の設定"))
    };
    let current = m.current;
    div()
        .p_1()
        .bg(theme::panel())
        .text_xs()
        .flex()
        .flex_col()
        .gap_1()
        .child(
            div()
                .text_color(theme::dim())
                .child(format!("{} の結果", m.at)),
        )
        .child(line(m.head, true, false))
        .children(
            m.rows
                .into_iter()
                .enumerate()
                .map(move |(i, r)| line(r, false, current == Some(i))),
        )
        .children(m.notes.into_iter().map(|n| div().child(n)))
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
        self.count_left(cx);
        let s = self.session.read(cx);
        let can_reembed = !s.queued(JobKind::Reembed)
            && s.worker.is_some()
            && !matches!(self.left, Some(Ok(Left { files: 0, .. })));
        let can_compare = !s.queued(JobKind::CompareModels) && s.worker.is_some();
        let can_measure = !s.queued(JobKind::MeasureFramegrab) && s.worker.is_some();
        // the trial and the whole search share a kind: one at a time
        let can_time = !s.queued(JobKind::Framegrab) && s.worker.is_some();
        let switched = self.switched;
        let switch_blocked = s.switch_blocked();
        // how many files it would leave out has to be known first
        let left = self.left.clone().filter(|_| self.counting.is_none());
        let can_switch = switch_blocked.is_none() && matches!(left, Some(Ok(_)));
        let asking = match &left {
            Some(Ok(l)) if self.asking_switch && !switched => Some(switch_question(l)),
            _ => None,
        };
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
        let error = s.error.clone();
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
                    .child(section("新しいモデルの特徴"))
                    .child(div().text_xs().text_color(theme::dim()).child(
                        "解析済みの写真と動画を読み直し、顔と場面の新しいモデルの特徴だけを足します（ファイルは読むだけ。今の顔・判断・候補は変わりません）。途中で止めても、次は続きから進みます",
                    ))
                    .child(div().text_sm().child(left_line(self.left.as_ref())))
                    .child(
                        div()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .child(theme::button(
                                "reembed-trial",
                                format!("{TRIAL} 件だけ試す"),
                                can_reembed,
                                cx.listener(|this, _, _, cx| {
                                    this.session
                                        .update(cx, |s, cx| s.start_reembed(Some(TRIAL), cx))
                                }),
                            ))
                            .child(theme::button(
                                "reembed",
                                "残り全部を読み直す",
                                can_reembed,
                                cx.listener(|this, _, _, cx| {
                                    this.session.update(cx, |s, cx| s.start_reembed(None, cx))
                                }),
                            )),
                    )
                    .child(section("新旧のモデルの比較"))
                    .child(div().text_xs().text_color(theme::dim()).child(
                        "古いモデルと新しいモデルで同じことをして、数字を並べます（候補も判断も変わりません）。新しい特徴がそろったファイルだけで比べるので、上の読み直しが終わってから流してください",
                    ))
                    .child(div().flex().flex_row().child(theme::button(
                        "compare-models",
                        "新旧を比べる",
                        can_compare,
                        cx.listener(|this, _, _, cx| {
                            this.session
                                .update(cx, |s, cx| s.start(JobKind::CompareModels, cx))
                        }),
                    )))
                    .when_some(self.compared.clone(), |d, c| d.child(compared_table(c)))
                    .child(section("切り抜き探しのしきい値"))
                    .child(div().text_xs().text_color(theme::dim()).child(
                        "見つかっている切り抜きを正解にして、粗い絞り込み（DINOv3）のしきい値ごとに、どれだけ見つかるかと、精査で読む量を数えます（何も書きません。ファイルも読みません）",
                    ))
                    .child(div().text_xs().text_color(theme::dim()).child(format!(
                        "「少しだけ流して速さを測る」は、今のしきい値で似ている順に {FRAMEGRAB_TRIAL} 枚だけ本当に精査し（NAS から読みます。見つかったものは記録され、あとで確かめられます）、1 組あたりの秒数から、しきい値ごとの見込み時間を表に足します。「残り全部を探す」は、まだ調べていない画像を全部精査します（途中で止めても、次は続きから。「全部まとめて」と毎晩の取り込みでも、候補作りのあとに流れます）"
                    )))
                    .child(
                        div()
                            .flex()
                            .flex_row()
                            .gap_2()
                            .child(theme::button(
                                "measure-framegrab",
                                "しきい値を測る",
                                can_measure,
                                cx.listener(|this, _, _, cx| {
                                    this.session
                                        .update(cx, |s, cx| s.start(JobKind::MeasureFramegrab, cx))
                                }),
                            ))
                            .child(theme::button(
                                "time-framegrab",
                                "少しだけ流して速さを測る",
                                can_time,
                                cx.listener(|this, _, _, cx| {
                                    this.session.update(cx, |s, cx| {
                                        s.start_framegrab(Some(FRAMEGRAB_TRIAL), cx)
                                    })
                                }),
                            ))
                            .child(theme::button(
                                "framegrab",
                                "残り全部を探す",
                                can_time,
                                cx.listener(|this, _, _, cx| {
                                    this.session
                                        .update(cx, |s, cx| s.start_framegrab(None, cx))
                                }),
                            )),
                    )
                    .when_some(self.measured.clone(), |d, m| d.child(measured_table(m)))
                    .child(section("顔のモデルの切り替え"))
                    .child(div().text_sm().child(if switched {
                        "今のモデル: 新しいモデル（KPRPE）。切り替え済みです"
                    } else {
                        "今のモデル: 古いモデル（buffalo_l）"
                    }))
                    .when(!switched, |d| {
                        d.child(div().text_xs().text_color(theme::dim()).child(
                            "候補・統合候補・混入候補を、新しいモデルの特徴で作るようにします。自分で決めた役割・判断・表紙は変わりません。上の比較の数字を見てから決めてください",
                        ))
                        .when_some(switch_blocked, |d, why| {
                            d.child(div().text_xs().text_color(theme::warn()).child(why))
                        })
                        .when(asking.is_none(), |d| {
                            d.child(div().flex().flex_row().child(theme::button(
                                "switch-model",
                                "新しいモデルに切り替える",
                                can_switch,
                                cx.listener(|this, _, _, cx| this.ask_switch(cx)),
                            )))
                        })
                    })
                    .when_some(asking, |d, question| {
                        d.child(div().text_sm().text_color(theme::warn()).child(question))
                            .child(
                                div()
                                    .flex()
                                    .flex_row()
                                    .gap_2()
                                    .child(theme::button(
                                        "switch-yes",
                                        "切り替える",
                                        can_switch,
                                        cx.listener(|this, _, _, cx| this.answer_switch(true, cx)),
                                    ))
                                    .child(theme::button(
                                        "switch-no",
                                        "やめる",
                                        true,
                                        cx.listener(|this, _, _, cx| this.answer_switch(false, cx)),
                                    )),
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
            .child(theme::key_hints(&[
                ("S", "走査する"),
                ("A", "全部まとめて"),
                ("Esc", "全部止める"),
            ]))
    }
}

#[cfg(test)]
mod tests {
    use super::{Left, about, left_line, reembed_result, result_numbers, switch_question};

    #[test]
    fn what_reembed_did_and_has_left_in_words() {
        let r = serde_json::json!({
            "done": 490, "unmatched": 5, "errors": 1, "retried": 4,
            "timings": {"total_s": 600.0, "files_per_s": 0.8}
        });
        assert_eq!(
            reembed_result(r.as_object().unwrap()),
            "490 件に足しました。顔かコマが合わず足さなかった 5 件（1.0%）・エラー 1 件・次に回した 4 件。かかった時間 約 10 分"
        );
        let none = serde_json::json!({"done": 0, "timings": {}});
        assert_eq!(
            reembed_result(none.as_object().unwrap()),
            "足すものがありませんでした"
        );
        let line = |files, speed| left_line(Some(&Ok(Left { files, speed })));
        assert_eq!(
            line(36000, Some(2.)),
            "残り 36000 件（前に終わった回の速さで 約 5.0 時間）"
        );
        assert!(line(3, None).starts_with("残り 3 件") && line(0, None).contains("そろって"));
        assert!(left_line(None).contains("数えています"));
        assert_eq!(about(20.), "1 分以内");
        let ask = |files| switch_question(&Left { files, speed: None });
        assert!(ask(12).contains("12 件") && ask(0).contains("全部そろって"));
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

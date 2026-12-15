//! Frame timing and process memory sampling.

use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use windows::Win32::System::ProcessStatus::{GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS_EX};
use windows::Win32::System::Threading::GetCurrentProcess;

pub static WORKING_SET: AtomicU64 = AtomicU64::new(0);
pub static PRIVATE_BYTES: AtomicU64 = AtomicU64::new(0);
pub static PEAK_PRIVATE: AtomicU64 = AtomicU64::new(0);

pub fn sample_memory() -> (u64, u64) {
    let mut c = PROCESS_MEMORY_COUNTERS_EX::default();
    let ok = unsafe {
        GetProcessMemoryInfo(
            GetCurrentProcess(),
            &mut c as *mut _ as *mut _,
            std::mem::size_of::<PROCESS_MEMORY_COUNTERS_EX>() as u32,
        )
    };
    if ok.is_err() {
        return (0, 0);
    }
    (c.WorkingSetSize as u64, c.PrivateUsage as u64)
}

/// Sample memory once a second; optionally print it.
pub fn start_memory_thread(print: bool) {
    std::thread::spawn(move || {
        loop {
            let (ws, private) = sample_memory();
            WORKING_SET.store(ws, Ordering::Relaxed);
            PRIVATE_BYTES.store(private, Ordering::Relaxed);
            PEAK_PRIVATE.fetch_max(private, Ordering::Relaxed);
            if print {
                eprintln!("[mem] working_set={}MB private={}MB", ws >> 20, private >> 20);
            }
            std::thread::sleep(Duration::from_secs(1));
        }
    });
}

pub fn mb(bytes: u64) -> u64 {
    bytes >> 20
}

#[derive(Default, Clone)]
pub struct FrameStats {
    pub samples_ms: Vec<f64>,
}

impl FrameStats {
    pub fn push(&mut self, ms: f64) {
        self.samples_ms.push(ms);
    }

    pub fn summary(&self) -> Summary {
        let mut v = self.samples_ms.clone();
        v.sort_by(|a, b| a.partial_cmp(b).unwrap());
        let pick = |q: f64| -> f64 {
            if v.is_empty() {
                return 0.0;
            }
            let i = ((v.len() as f64 - 1.0) * q).round() as usize;
            v[i]
        };
        Summary {
            frames: v.len(),
            median_ms: pick(0.5),
            p95_ms: pick(0.95),
            p99_ms: pick(0.99),
            max_ms: v.last().copied().unwrap_or(0.0),
            over_100ms: v.iter().filter(|x| **x >= 100.0).count(),
        }
    }
}

#[derive(serde::Serialize, Debug, Clone, Copy)]
pub struct Summary {
    pub frames: usize,
    pub median_ms: f64,
    pub p95_ms: f64,
    pub p99_ms: f64,
    pub max_ms: f64,
    pub over_100ms: usize,
}

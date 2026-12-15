//! A Job Object that ends the worker and everything it started (M0 T7).
//!
//! With KILL_ON_JOB_CLOSE the processes in the job end when the last handle to it closes, so they also
//! end when this process is killed. [`Job::terminate`] ends them now (cancel timeout, `Worker::kill`).

use std::os::windows::io::AsRawHandle;

use windows::Win32::Foundation::{CloseHandle, HANDLE};
use windows::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JobObjectExtendedLimitInformation,
    SetInformationJobObject, TerminateJobObject,
};

/// The exit code the processes get when the job is ended.
pub const KILLED_CODE: u32 = 0xC000_013A; // STATUS_CONTROL_C_EXIT, what Windows uses for "stopped"

pub struct Job(HANDLE);

// SAFETY: a job handle may be used and closed from any thread.
unsafe impl Send for Job {}
unsafe impl Sync for Job {}

impl Job {
    /// A new job holding `child`.
    pub fn holding(child: &std::process::Child) -> windows::core::Result<Self> {
        // SAFETY: plain Win32 calls with valid arguments; the handle is owned by the returned Job.
        unsafe {
            let job = Self(CreateJobObjectW(None, None)?);
            let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            SetInformationJobObject(
                job.0,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const _,
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            )?;
            AssignProcessToJobObject(job.0, HANDLE(child.as_raw_handle()))?;
            Ok(job)
        }
    }

    /// Ends every process in the job now.
    pub fn terminate(&self) {
        // SAFETY: the handle is open until drop.
        if let Err(e) = unsafe { TerminateJobObject(self.0, KILLED_CODE) } {
            eprintln!("[worker] could not end the job: {e}");
        }
    }
}

impl Drop for Job {
    fn drop(&mut self) {
        // SAFETY: we own the handle and close it once.
        let _ = unsafe { CloseHandle(self.0) };
    }
}

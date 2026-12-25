//! How long nobody has touched the PC.

use std::time::Duration;

use windows::Win32::System::SystemInformation::GetTickCount;
use windows::Win32::UI::Input::KeyboardAndMouse::{GetLastInputInfo, LASTINPUTINFO};

/// The time since the last key or mouse input in this logon session (zero when Windows does not say).
pub fn idle_for() -> Duration {
    let mut last = LASTINPUTINFO {
        cbSize: size_of::<LASTINPUTINFO>() as u32,
        dwTime: 0,
    };
    // SAFETY: `last` is a valid LASTINPUTINFO with its size set.
    unsafe {
        if !GetLastInputInfo(&mut last).as_bool() {
            return Duration::ZERO;
        }
        // both count milliseconds in 32 bits, and start again together
        Duration::from_millis(u64::from(GetTickCount().wrapping_sub(last.dwTime)))
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn it_is_not_longer_than_the_pc_is_on() {
        // SAFETY: a call without arguments.
        let on = unsafe { windows::Win32::System::SystemInformation::GetTickCount64() };
        assert!(super::idle_for().as_millis() <= u128::from(on) + 1000);
    }
}

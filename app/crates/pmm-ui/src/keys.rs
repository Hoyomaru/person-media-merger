//! Keys held down.

use gpui::KeyDownEvent;

/// Whether a held key is only repeating, and must not do again what it did: a move, a decision or an undo would go on
/// to the next folder, file or operation that took its place. The keys that go from one to the next may repeat.
pub fn repeats(ev: &KeyDownEvent) -> bool {
    const GO: [&str; 8] = [
        "up", "down", "left", "right", "home", "end", "pageup", "pagedown",
    ];
    ev.is_held && !GO.contains(&ev.keystroke.key.as_str())
}

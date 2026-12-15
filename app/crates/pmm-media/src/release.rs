//! The queue of images waiting to be released from the GPU (M1 plan A3, M0 results 5.1).
//!
//! Releasing about 4,000 images in one frame stalled that frame for 75 ms, so images that fall out of
//! the cache wait here and only [`RELEASE_PER_FRAME`] of them are released at the end of each frame.
//! An image that is wanted again before its turn is taken back out ([`ReleaseQueue::reclaim`]) instead
//! of being decoded again.

use std::collections::{HashMap, VecDeque};
use std::hash::Hash;

/// How many images to release per frame. A constant, not a setting: M0 measured 64 as small enough to
/// keep a frame under 16.7 ms while the queue still empties within a second after the largest
/// eviction (about 4,000 images, 63 frames).
pub const RELEASE_PER_FRAME: usize = 64;

/// Images waiting to be released, oldest first.
pub struct ReleaseQueue<K, V> {
    order: VecDeque<(K, u64)>,
    waiting: HashMap<K, (u64, V)>,
    next_gen: u64,
}

impl<K: Clone + Eq + Hash, V> Default for ReleaseQueue<K, V> {
    fn default() -> Self {
        Self {
            order: VecDeque::new(),
            waiting: HashMap::new(),
            next_gen: 0,
        }
    }
}

impl<K: Clone + Eq + Hash, V> ReleaseQueue<K, V> {
    pub fn new() -> Self {
        Self::default()
    }

    /// Puts `value` at the back of the queue. If `key` is already waiting, the older value is returned
    /// so it can be released at once (it is no longer reachable through the key).
    pub fn push(&mut self, key: K, value: V) -> Option<V> {
        let generation = self.next_gen;
        self.next_gen += 1;
        self.order.push_back((key.clone(), generation));
        self.waiting
            .insert(key, (generation, value))
            .map(|(_, old)| old)
    }

    /// Takes `key` back out of the queue, if it is still waiting.
    pub fn reclaim(&mut self, key: &K) -> Option<V> {
        // Its entry in `order` stays and is skipped by `take`.
        self.waiting.remove(key).map(|(_, v)| v)
    }

    /// Takes at most `limit` values from the front: the ones to release this frame.
    pub fn take(&mut self, limit: usize) -> Vec<V> {
        let mut out = Vec::new();
        while out.len() < limit {
            let Some((key, generation)) = self.order.pop_front() else {
                break;
            };
            // Skip entries that were reclaimed, or pushed again later (a newer entry owns the key).
            if self
                .waiting
                .get(&key)
                .is_some_and(|(g, _)| *g == generation)
                && let Some((_, v)) = self.waiting.remove(&key)
            {
                out.push(v);
            }
        }
        if self.waiting.is_empty() {
            self.order.clear();
        }
        out
    }

    /// How many images are waiting.
    pub fn len(&self) -> usize {
        self.waiting.len()
    }

    pub fn is_empty(&self) -> bool {
        self.waiting.is_empty()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Frames needed to empty a queue of `n` images at the fixed rate.
    fn frames_to_empty(n: usize) -> usize {
        let mut q = ReleaseQueue::new();
        for i in 0..n {
            q.push(i, i);
        }
        let mut frames = 0;
        while !q.is_empty() {
            let taken = q.take(RELEASE_PER_FRAME);
            assert!(taken.len() <= RELEASE_PER_FRAME);
            frames += 1;
        }
        frames
    }

    #[test]
    fn releases_at_most_the_fixed_number_per_frame() {
        assert_eq!(frames_to_empty(0), 0);
        assert_eq!(frames_to_empty(1), 1);
        assert_eq!(frames_to_empty(64), 1);
        assert_eq!(frames_to_empty(65), 2);
        // The largest eviction M0 saw: gone in about a second at 60 frames per second.
        assert_eq!(frames_to_empty(4000), 63);
    }

    #[test]
    fn releases_oldest_first() {
        let mut q = ReleaseQueue::new();
        for i in 0..5 {
            q.push(i, i * 10);
        }
        assert_eq!(q.take(2), vec![0, 10]);
        assert_eq!(q.take(10), vec![20, 30, 40]);
        assert!(q.take(10).is_empty());
    }

    #[test]
    fn an_image_wanted_again_leaves_the_queue() {
        let mut q = ReleaseQueue::new();
        q.push("a", 1);
        q.push("b", 2);
        q.push("c", 3);
        assert_eq!(q.reclaim(&"b"), Some(2));
        assert_eq!(q.reclaim(&"b"), None);
        assert_eq!(q.len(), 2);
        // The reclaimed one is skipped and does not use up the frame's share.
        assert_eq!(q.take(2), vec![1, 3]);
        assert!(q.is_empty());
    }

    #[test]
    fn pushing_a_key_again_keeps_only_the_newest_and_its_place() {
        let mut q = ReleaseQueue::new();
        q.push("a", 1);
        q.push("b", 2);
        assert_eq!(q.push("a", 3), Some(1));
        assert_eq!(q.len(), 2);
        assert_eq!(q.take(1), vec![2]);
        assert_eq!(q.take(1), vec![3]);
        assert!(q.is_empty());
    }

    #[test]
    fn reclaimed_then_pushed_again_is_released_once() {
        let mut q = ReleaseQueue::new();
        q.push("a", 1);
        assert_eq!(q.reclaim(&"a"), Some(1));
        q.push("a", 2);
        assert_eq!(q.take(10), vec![2]);
        assert!(q.take(10).is_empty());
    }
}

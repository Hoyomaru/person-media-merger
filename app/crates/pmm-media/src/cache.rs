//! The in-memory image cache, limited by the total size of its images (M1 plan A3; 256 MB in M0).

use std::collections::HashMap;
use std::hash::Hash;

/// The cache's size limit in M0 and M1.
pub const CACHE_LIMIT_BYTES: usize = 256 << 20;

struct Entry<V> {
    value: V,
    bytes: usize,
    last_used: u64,
}

/// A least-recently-used cache counted in bytes. "Used" means drawn in a frame: callers pass the frame
/// number, and images drawn in the current or the previous frame are never evicted.
pub struct ByteLru<K, V> {
    entries: HashMap<K, Entry<V>>,
    bytes: usize,
    limit: usize,
}

impl<K: Clone + Eq + Hash, V> ByteLru<K, V> {
    pub fn new(limit: usize) -> Self {
        Self {
            entries: HashMap::new(),
            bytes: 0,
            limit,
        }
    }

    /// The value for `key`, marking it used in `frame`.
    pub fn get(&mut self, key: &K, frame: u64) -> Option<&V> {
        let e = self.entries.get_mut(key)?;
        e.last_used = frame;
        Some(&e.value)
    }

    pub fn contains(&self, key: &K) -> bool {
        self.entries.contains_key(key)
    }

    /// Adds `value` of `bytes` bytes, used in `frame`. Returns the value it replaced, if any.
    pub fn insert(&mut self, key: K, value: V, bytes: usize, frame: u64) -> Option<V> {
        self.bytes += bytes;
        let old = self.entries.insert(
            key,
            Entry {
                value,
                bytes,
                last_used: frame,
            },
        )?;
        self.bytes -= old.bytes;
        Some(old.value)
    }

    /// If the cache is over its limit, removes the least recently used images until it is down to 80%
    /// of it, and returns them. Images used in `frame` or the frame before stay, even if that leaves the
    /// cache over the limit.
    pub fn evict(&mut self, frame: u64) -> Vec<(K, V)> {
        if self.bytes <= self.limit {
            return Vec::new();
        }
        self.remove_oldest(self.limit / 10 * 8, |e| e.last_used + 1 < frame)
    }

    /// Removes the least recently used images until at most `bytes` are left, whatever the limit, and returns them:
    /// for a cache nothing is drawn from now.
    pub fn shrink(&mut self, bytes: usize) -> Vec<(K, V)> {
        self.remove_oldest(bytes, |_| true)
    }

    fn remove_oldest(&mut self, target: usize, may_go: impl Fn(&Entry<V>) -> bool) -> Vec<(K, V)> {
        if self.bytes <= target {
            return Vec::new();
        }
        let mut old: Vec<(u64, K)> = self
            .entries
            .iter()
            .filter(|(_, e)| may_go(e))
            .map(|(k, e)| (e.last_used, k.clone()))
            .collect();
        old.sort_unstable_by_key(|(t, _)| *t);
        let mut out = Vec::new();
        for (_, k) in old {
            if self.bytes <= target {
                break;
            }
            if let Some(e) = self.entries.remove(&k) {
                self.bytes -= e.bytes;
                out.push((k, e.value));
            }
        }
        out
    }

    /// The total size of the cached images.
    pub fn bytes(&self) -> usize {
        self.bytes
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn counts_bytes_and_replaces() {
        let mut c = ByteLru::new(1000);
        assert_eq!(c.insert(1, "a", 100, 0), None);
        assert_eq!(c.insert(2, "b", 200, 0), None);
        assert_eq!(c.bytes(), 300);
        assert_eq!(c.insert(1, "c", 50, 0), Some("a"));
        assert_eq!(c.bytes(), 250);
        assert_eq!(c.len(), 2);
        assert_eq!(c.get(&1, 1), Some(&"c"));
    }

    #[test]
    fn under_the_limit_nothing_is_evicted() {
        let mut c = ByteLru::new(1000);
        c.insert(1, (), 1000, 0);
        assert!(c.evict(10).is_empty());
    }

    #[test]
    fn evicts_least_recently_used_down_to_80_percent() {
        let mut c = ByteLru::new(1000);
        for i in 0..11u64 {
            c.insert(i, i, 100, i);
        }
        // Used again lately, so it outlives the ones after it.
        c.get(&0, 9);
        let gone: Vec<u64> = c.evict(20).into_iter().map(|(k, _)| k).collect();
        assert_eq!(gone, vec![1, 2, 3]);
        assert_eq!(c.bytes(), 800);
        assert!(c.contains(&0));
    }

    #[test]
    fn shrinking_keeps_the_ones_used_last_even_under_the_limit() {
        let mut c = ByteLru::new(1000);
        for i in 0..5u64 {
            c.insert(i, i, 100, i);
        }
        let gone: Vec<u64> = c.shrink(200).into_iter().map(|(k, _)| k).collect();
        assert_eq!(gone, vec![0, 1, 2]);
        assert_eq!(c.bytes(), 200);
        assert!(c.shrink(200).is_empty());
    }

    #[test]
    fn images_drawn_in_this_or_the_last_frame_stay() {
        let mut c = ByteLru::new(100);
        c.insert(1, (), 100, 5);
        c.insert(2, (), 100, 4);
        c.insert(3, (), 100, 3);
        let gone: Vec<i32> = c.evict(5).into_iter().map(|(k, _)| k).collect();
        assert_eq!(gone, vec![3]);
        // Still over the limit: the rest is on screen.
        assert_eq!(c.bytes(), 200);
    }
}

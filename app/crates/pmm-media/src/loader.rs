//! Loading images on background threads, the ones on screen first (M1 plan A3).

use std::collections::{HashSet, VecDeque};
use std::hash::Hash;
use std::sync::mpsc;
use std::sync::{Arc, Condvar, Mutex};

/// The threads M0 used for decoding thumbnails.
pub const LOADER_THREADS: usize = 6;

/// One finished load: the key, and the value with its size in bytes, or `None` if it could not be
/// loaded (missing or broken file).
pub struct Loaded<K, V> {
    pub key: K,
    pub value: Option<(V, usize)>,
}

struct Queue<K> {
    items: VecDeque<K>,
    in_flight: HashSet<K>,
    closed: bool,
}

type Shared<K> = Arc<(Mutex<Queue<K>>, Condvar)>;

/// A pool of threads that run `load` on the keys asked for, in the order asked. Dropping the loader
/// stops the threads after the loads they are on.
pub struct Loader<K, V> {
    shared: Shared<K>,
    rx: mpsc::Receiver<Loaded<K, V>>,
}

impl<K, V> Loader<K, V>
where
    K: Clone + Eq + Hash + Send + 'static,
    V: Send + 'static,
{
    pub fn new(
        threads: usize,
        load: impl Fn(&K) -> Option<(V, usize)> + Send + Sync + 'static,
    ) -> Self {
        let shared: Shared<K> = Arc::new((
            Mutex::new(Queue {
                items: VecDeque::new(),
                in_flight: HashSet::new(),
                closed: false,
            }),
            Condvar::new(),
        ));
        let load = Arc::new(load);
        let (tx, rx) = mpsc::channel();
        for _ in 0..threads.max(1) {
            let shared = shared.clone();
            let load = load.clone();
            let tx = tx.clone();
            std::thread::spawn(move || {
                while let Some(key) = next(&shared) {
                    let value = load(&key);
                    if tx.send(Loaded { key, value }).is_err() {
                        return;
                    }
                }
            });
        }
        Self { shared, rx }
    }

    /// Replaces what is waiting to be loaded: `wanted` in order (what is on screen first, then what
    /// is near it). Keys being loaded right now are not asked for twice.
    pub fn set_wanted(&self, wanted: impl IntoIterator<Item = K>) {
        let (lock, cv) = &*self.shared;
        let mut q = lock.lock().unwrap_or_else(|e| e.into_inner());
        q.items.clear();
        for k in wanted {
            if !q.in_flight.contains(&k) {
                q.items.push_back(k);
            }
        }
        cv.notify_all();
    }

    /// Whether a load is waiting or running, or has ended without [`Loader::finished`] having given it out yet.
    pub fn busy(&self) -> bool {
        let q = self.shared.0.lock().unwrap_or_else(|e| e.into_inner());
        !q.items.is_empty() || !q.in_flight.is_empty()
    }

    /// The loads finished since the last call.
    pub fn finished(&self) -> Vec<Loaded<K, V>> {
        let done: Vec<Loaded<K, V>> = self.rx.try_iter().collect();
        if !done.is_empty() {
            let mut q = self.shared.0.lock().unwrap_or_else(|e| e.into_inner());
            for d in &done {
                q.in_flight.remove(&d.key);
            }
        }
        done
    }
}

impl<K, V> Drop for Loader<K, V> {
    fn drop(&mut self) {
        let (lock, cv) = &*self.shared;
        lock.lock().unwrap_or_else(|e| e.into_inner()).closed = true;
        cv.notify_all();
    }
}

/// The next key to load, waiting for one; `None` once the loader is dropped.
fn next<K: Clone + Eq + Hash>(shared: &Shared<K>) -> Option<K> {
    let (lock, cv) = &**shared;
    let mut q = lock.lock().unwrap_or_else(|e| e.into_inner());
    loop {
        if q.closed {
            return None;
        }
        if let Some(k) = q.items.pop_front() {
            q.in_flight.insert(k.clone());
            return Some(k);
        }
        q = cv.wait(q).unwrap_or_else(|e| e.into_inner());
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{Duration, Instant};

    fn wait_for<K, V>(loader: &Loader<K, V>, n: usize) -> Vec<Loaded<K, V>>
    where
        K: Clone + Eq + Hash + Send + 'static,
        V: Send + 'static,
    {
        let deadline = Instant::now() + Duration::from_secs(10);
        let mut all = Vec::new();
        while all.len() < n {
            assert!(
                Instant::now() < deadline,
                "only {} of {n} loads came back",
                all.len()
            );
            all.extend(loader.finished());
            std::thread::sleep(Duration::from_millis(1));
        }
        all
    }

    #[test]
    fn loads_everything_asked_for() {
        let loader = Loader::new(3, |k: &u32| (*k != 7).then(|| (k * 2, 4)));
        loader.set_wanted(0..10);
        assert!(loader.busy());
        let mut done = wait_for(&loader, 10);
        assert!(!loader.busy(), "all were given out");
        done.sort_by_key(|d| d.key);
        assert_eq!(done[3].value, Some((6, 4)));
        assert!(done[7].value.is_none());
    }

    #[test]
    fn keys_on_screen_come_first_and_old_wishes_are_dropped() {
        // One thread, held at the first key until the test lets it go.
        let gate = Arc::new(Mutex::new(()));
        let held = gate.lock().unwrap();
        let g = gate.clone();
        let loader = Loader::new(1, move |k: &u32| {
            drop(g.lock().unwrap());
            Some((*k, 1))
        });
        loader.set_wanted([0]);
        std::thread::sleep(Duration::from_millis(50));
        // Scrolled on: 1 and 2 are no longer wanted, 9 and 8 are on screen now.
        loader.set_wanted([1, 2]);
        loader.set_wanted([9, 8]);
        drop(held);
        let order: Vec<u32> = wait_for(&loader, 3).into_iter().map(|d| d.key).collect();
        assert_eq!(order, vec![0, 9, 8]);
        std::thread::sleep(Duration::from_millis(50));
        assert!(loader.finished().is_empty());
    }
}

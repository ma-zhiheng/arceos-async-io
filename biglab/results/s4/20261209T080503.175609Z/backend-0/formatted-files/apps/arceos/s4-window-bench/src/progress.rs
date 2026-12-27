//! Fixed compute work and bounded observation, separate from I/O task polling.

use core::{
    future::{Future, poll_fn},
    pin::{Pin, pin},
    task::{Context, Poll},
};
use std::{
    sync::{
        Arc, OnceLock,
        atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering},
    },
    task::{Wake, Waker},
    time::Instant,
};

/// These atomics are independent diagnostic counters, not resource authority.
#[derive(Default)]
pub(super) struct Progress {
    pub epoch: OnceLock<Instant>,
    pub ready: AtomicBool,
    pub outstanding: AtomicUsize,
    pub polls: AtomicUsize,
    pub wakes: AtomicUsize,
    pub chunks: AtomicUsize,
    pub during_io: AtomicUsize,
    pub checksum: AtomicU64,
    pub max_gap: AtomicU64,
}

struct IoWake {
    delegate: Waker,
    progress: Arc<Progress>,
}
impl Wake for IoWake {
    fn wake(self: Arc<Self>) {
        self.wake_by_ref();
    }
    fn wake_by_ref(self: &Arc<Self>) {
        self.progress.wakes.fetch_add(1, Ordering::Relaxed);
        self.delegate.wake_by_ref();
    }
}

pub(super) async fn observe<F: Future>(future: F, progress: &Arc<Progress>) -> F::Output {
    let mut future = pin!(future);
    let mut proxy = None;
    poll_fn(|context| {
        let waker = proxy.get_or_insert_with(|| {
            Waker::from(Arc::new(IoWake {
                delegate: context.waker().clone(),
                progress: progress.clone(),
            }))
        });
        progress.polls.fetch_add(1, Ordering::Relaxed);
        future.as_mut().poll(&mut Context::from_waker(waker))
    })
    .await
}

pub(super) struct Compute {
    progress: Arc<Progress>,
    target: usize,
    done: usize,
    checksum: u64,
    last: u64,
}

impl Compute {
    pub fn new(progress: Arc<Progress>, target: usize) -> Self {
        Self {
            progress,
            target,
            done: 0,
            checksum: 0,
            last: 0,
        }
    }

    fn chunk(&mut self) {
        for word in 0..1024u64 {
            self.checksum = std::hint::black_box(
                self.checksum
                    .rotate_left(7)
                    .wrapping_add(word ^ 0x5334_434f_4d50_5554),
            );
        }
        let now = super::nanos(
            self.progress
                .epoch
                .get()
                .expect("epoch published before compute")
                .elapsed(),
        );
        self.progress
            .max_gap
            .fetch_max(now - self.last, Ordering::Relaxed);
        self.last = now;
        self.done += 1;
        self.progress.chunks.store(self.done, Ordering::Relaxed);
        if self.progress.outstanding.load(Ordering::Relaxed) != 0 {
            self.progress.during_io.fetch_add(1, Ordering::Relaxed);
        }
        self.progress
            .checksum
            .store(self.checksum, Ordering::Relaxed);
    }

    pub fn run_thread(mut self) {
        // Readiness publishes no payload; OnceLock publishes the start instant.
        self.progress.ready.store(true, Ordering::Release);
        while self.progress.epoch.get().is_none() {
            std::thread::yield_now();
        }
        while self.done < self.target {
            self.chunk();
            std::thread::yield_now();
        }
    }
}

impl Future for Compute {
    type Output = ();
    fn poll(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<()> {
        if self.done == self.target {
            return Poll::Ready(());
        }
        self.chunk();
        context.waker().wake_by_ref();
        Poll::Pending
    }
}

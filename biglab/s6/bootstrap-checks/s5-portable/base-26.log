//! Observe two independently scheduled coroutines on one LocalExecutor.

use core::{
    future::{Future, poll_fn},
    pin::{Pin, pin},
    task::{Context, Poll},
};
use std::{
    sync::{
        Arc,
        atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering},
    },
    task::{Wake, Waker},
};

use atomic_waker::AtomicWaker;
use ax_std::os::arceos::task::thread::current::current_thread_handle;

#[derive(Default)]
pub struct Progress {
    pub polls: AtomicUsize,
    pub pending: AtomicUsize,
    pub wakes: AtomicUsize,
    pub io_pending: AtomicBool,
    pub io_done: AtomicBool,
    pub compute_done: AtomicBool,
    pub chunks: AtomicUsize,
    pub chunks_while_pending: AtomicUsize,
    pub checksum: AtomicU64,
    pub compute_owner: AtomicU64,
    finished: AtomicWaker,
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

pub async fn observe<F: Future>(future: F, progress: &Arc<Progress>) -> F::Output {
    let mut future = pin!(future);
    let mut waker = None;
    poll_fn(|context| {
        let observed_waker = waker.get_or_insert_with(|| {
            Waker::from(Arc::new(IoWake {
                delegate: context.waker().clone(),
                progress: progress.clone(),
            }))
        });
        progress.polls.fetch_add(1, Ordering::Relaxed);
        let result = future
            .as_mut()
            .poll(&mut Context::from_waker(observed_waker));
        // The flag describes the observed interval until the next I/O poll;
        // the compute task counts actual processed chunks inside that interval.
        progress
            .io_pending
            .store(result.is_pending(), Ordering::Release);
        if result.is_pending() {
            progress.pending.fetch_add(1, Ordering::Relaxed);
        }
        result
    })
    .await
}

pub struct Compute(pub Arc<Progress>);

impl Future for Compute {
    type Output = ();

    fn poll(self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<()> {
        let owner = current_thread_handle()
            .expect("compute coroutine has a scheduler owner")
            .wake_handle()
            .thread_id()
            .as_u64();
        self.0.compute_owner.store(owner, Ordering::Relaxed);
        if self.0.io_done.load(Ordering::Acquire) {
            self.0.compute_done.store(true, Ordering::Release);
            self.0.finished.wake();
            return Poll::Ready(());
        }
        let mut checksum = self.0.checksum.load(Ordering::Relaxed);
        for word in 0..1024u64 {
            checksum = checksum
                .rotate_left(7)
                .wrapping_add(word ^ 0x5332_434f_4d50_5554);
        }
        self.0.checksum.store(checksum, Ordering::Relaxed);
        self.0.chunks.fetch_add(1, Ordering::Relaxed);
        if self.0.io_pending.load(Ordering::Acquire) {
            self.0.chunks_while_pending.fetch_add(1, Ordering::Relaxed);
        }
        // One bounded compute chunk per poll; this yields to the peer coroutine.
        context.waker().wake_by_ref();
        Poll::Pending
    }
}

pub async fn finish_compute(progress: &Progress) {
    progress.io_done.store(true, Ordering::Release);
    poll_fn(|context| {
        progress.finished.register(context.waker());
        if progress.compute_done.load(Ordering::Acquire) {
            Poll::Ready(())
        } else {
            Poll::Pending
        }
    })
    .await;
}

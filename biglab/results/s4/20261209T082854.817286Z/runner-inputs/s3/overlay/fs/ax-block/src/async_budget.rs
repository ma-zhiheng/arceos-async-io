//! Bounded FIFO admission before allocating payload DMA or request metadata.
//!
//! One IRQ-save lock protects every accounting invariant. No DMA allocation,
//! runtime/device call, waker drop or wake occurs while that lock is held.

use alloc::sync::Arc;
use core::{
    future::poll_fn,
    sync::atomic::{AtomicBool, Ordering},
    task::{Poll, Waker},
};

use crate::{BlockError, BlockResult, os::sync::RawSpinLock};

const MAX_PRODUCERS: usize = 8;
const MAX_WAITERS: usize = 64;

/// Device-wide limits shared by all clones and producers of one raw endpoint.
#[derive(Clone, Copy, Debug)]
pub struct QuotaConfig {
    /// Page-rounded payload reservations, including unread completed results.
    pub dma_bytes: usize,
    /// Logical requests from reservation until final resource release.
    pub requests: usize,
    /// Waiting submissions; overflow returns `ResourceBusy` before allocation.
    pub waiters: usize,
}

impl Default for QuotaConfig {
    fn default() -> Self {
        Self {
            dma_bytes: 8 * 1024 * 1024,
            requests: 128,
            waiters: MAX_WAITERS,
        }
    }
}

/// Authoritative current usage and high-water marks, read under one lock.
#[derive(Clone, Copy, Debug, Default)]
pub struct QuotaSnapshot {
    pub dma_bytes: usize,
    pub requests: usize,
    pub batches: usize,
    pub waiters: usize,
    pub peak_dma_bytes: usize,
    pub peak_requests: usize,
    pub peak_waiters: usize,
    /// Whole batch reservations retained by unsafe-to-recycle backing.
    pub quarantined_bytes: usize,
    pub admitted_batches: u64,
    pub closed: bool,
}

pub(crate) struct Budget {
    config: QuotaConfig,
    state: RawSpinLock<State>,
}

struct State {
    usage: QuotaSnapshot,
    producers: [ProducerState; MAX_PRODUCERS],
    waiters: [Option<Waiter>; MAX_WAITERS],
    next_ticket: u64,
    unknown_quiescence: bool,
}

#[derive(Clone, Copy, Default)]
struct ProducerState {
    window: usize,
    batches: usize,
}

struct Waiter {
    ticket: u64,
    waker: Option<Waker>,
}

/// Clones share one producer identity and cannot multiply its window.
pub(crate) struct Producer {
    budget: Arc<Budget>,
    id: usize,
}

/// A batch keeps its complete reservation until its final DMA/cell is dropped.
/// Quarantine deliberately keeps the reservation alive rather than understating
/// unsafe-to-recycle memory. Metadata and a window slot follow the same lease.
pub(crate) struct BatchLease {
    producer: Arc<Producer>,
    bytes: usize,
    requests: usize,
    quarantined: AtomicBool,
}

struct Registration {
    budget: Arc<Budget>,
    slot: Option<usize>,
}

impl Budget {
    pub(crate) fn new(config: QuotaConfig) -> BlockResult<Arc<Self>> {
        if config.dma_bytes == 0
            || config.dma_bytes > 64 * 1024 * 1024
            || config.requests == 0
            || config.requests > 256
            || config.waiters == 0
            || config.waiters > MAX_WAITERS
        {
            return Err(BlockError::InvalidRequest);
        }
        Ok(Arc::new(Self {
            config,
            state: RawSpinLock::new(State {
                usage: QuotaSnapshot::default(),
                producers: [ProducerState::default(); MAX_PRODUCERS],
                waiters: core::array::from_fn(|_| None),
                next_ticket: 0,
                unknown_quiescence: false,
            }),
        }))
    }

    pub(crate) fn producer(self: &Arc<Self>, window: usize) -> BlockResult<Arc<Producer>> {
        validate_window(window)?;
        let id = {
            let mut state = self.state.lock_irqsave();
            if state.usage.closed {
                return Err(BlockError::Io);
            }
            let id = state
                .producers
                .iter()
                .position(|p| p.window == 0)
                .ok_or(BlockError::ResourceBusy)?;
            state.producers[id].window = window;
            id
        };
        Ok(Arc::new(Producer {
            budget: self.clone(),
            id,
        }))
    }

    pub(crate) fn snapshot(&self) -> QuotaSnapshot {
        let state = self.state.lock_irqsave();
        let mut usage = state.usage;
        if state.unknown_quiescence {
            usage.quarantined_bytes = usage.dma_bytes;
        }
        usage
    }

    pub(crate) fn quarantine_outstanding(&self) {
        {
            let mut state = self.state.lock_irqsave();
            state.unknown_quiescence = true;
            state.usage.closed = true;
        }
        self.wake_waiters();
    }

    pub(crate) fn close(&self) {
        self.state.lock_irqsave().usage.closed = true;
        self.wake_waiters();
    }

    fn wake_waiters(&self) {
        let wakes: [Option<Waker>; MAX_WAITERS] = {
            let mut state = self.state.lock_irqsave();
            core::array::from_fn(|i| state.waiters[i].as_mut().and_then(|w| w.waker.take()))
        };
        for wake in wakes.into_iter().flatten() {
            wake.wake();
        }
    }
}

impl Producer {
    pub(crate) fn budget(&self) -> &Arc<Budget> {
        &self.budget
    }

    pub(crate) fn set_window(&self, window: usize) -> BlockResult<()> {
        validate_window(window)?;
        self.budget.state.lock_irqsave().producers[self.id].window = window;
        // Lowering never revokes active backing. It just prevents new admission.
        self.budget.wake_waiters();
        Ok(())
    }

    pub(crate) async fn reserve(
        self: &Arc<Self>,
        bytes: usize,
        requests: usize,
    ) -> BlockResult<Arc<BatchLease>> {
        if requests == 0
            || bytes > self.budget.config.dma_bytes
            || requests > self.budget.config.requests
        {
            return Err(BlockError::InvalidRequest);
        }
        let mut registration = Registration {
            budget: self.budget.clone(),
            slot: None,
        };
        poll_fn(|context| {
            // Clone/drop arbitrary executor-owned objects outside the lock.
            let mut incoming = Some(context.waker().clone());
            let mut retired = None;
            let outcome = {
                let mut state = self.budget.state.lock_irqsave();
                if state.usage.closed {
                    Poll::Ready(Err(BlockError::Io))
                } else {
                    let first = state.waiters.iter().flatten().map(|w| w.ticket).min();
                    let at_front = match registration.slot {
                        Some(slot) => {
                            Some(state.waiters[slot].as_ref().expect("owned waiter").ticket)
                                == first
                        }
                        None => first.is_none(),
                    };
                    let available = state.usage.dma_bytes <= self.budget.config.dma_bytes - bytes
                        && state.usage.requests <= self.budget.config.requests - requests
                        && state.producers[self.id].batches < state.producers[self.id].window;
                    if at_front && available {
                        if let Some(slot) = registration.slot.take() {
                            retired = state.waiters[slot].take().and_then(|w| w.waker);
                            state.usage.waiters -= 1;
                        }
                        state.usage.dma_bytes += bytes;
                        state.usage.requests += requests;
                        state.usage.batches += 1;
                        state.producers[self.id].batches += 1;
                        state.usage.admitted_batches =
                            state.usage.admitted_batches.saturating_add(1);
                        state.usage.peak_dma_bytes =
                            state.usage.peak_dma_bytes.max(state.usage.dma_bytes);
                        state.usage.peak_requests =
                            state.usage.peak_requests.max(state.usage.requests);
                        Poll::Ready(Ok(()))
                    } else if let Some(slot) = registration.slot {
                        retired = state.waiters[slot]
                            .as_mut()
                            .expect("owned waiter")
                            .waker
                            .replace(incoming.take().expect("new waker"));
                        Poll::Pending
                    } else if state.usage.waiters == self.budget.config.waiters {
                        Poll::Ready(Err(BlockError::ResourceBusy))
                    } else if let Some(next) = state.next_ticket.checked_add(1) {
                        let slot = state
                            .waiters
                            .iter()
                            .position(Option::is_none)
                            .expect("bounded waiter table");
                        state.waiters[slot] = Some(Waiter {
                            ticket: state.next_ticket,
                            waker: incoming.take(),
                        });
                        state.next_ticket = next;
                        registration.slot = Some(slot);
                        state.usage.waiters += 1;
                        state.usage.peak_waiters =
                            state.usage.peak_waiters.max(state.usage.waiters);
                        Poll::Pending
                    } else {
                        Poll::Ready(Err(BlockError::InvalidState))
                    }
                }
            };
            drop(retired);
            drop(incoming);
            match outcome {
                Poll::Ready(Ok(())) => {
                    self.budget.wake_waiters();
                    Poll::Ready(Ok(Arc::new(BatchLease {
                        producer: self.clone(),
                        bytes,
                        requests,
                        quarantined: AtomicBool::new(false),
                    })))
                }
                Poll::Ready(Err(error)) => Poll::Ready(Err(error)),
                Poll::Pending => Poll::Pending,
            }
        })
        .await
    }
}

impl Drop for Registration {
    fn drop(&mut self) {
        if let Some(slot) = self.slot.take() {
            let retired = {
                let mut state = self.budget.state.lock_irqsave();
                let retired = state.waiters[slot].take();
                state.usage.waiters -= 1;
                retired
            };
            drop(retired);
            self.budget.wake_waiters();
        }
    }
}

impl Drop for Producer {
    fn drop(&mut self) {
        let mut state = self.budget.state.lock_irqsave();
        assert_eq!(
            state.producers[self.id].batches, 0,
            "leases retain their producer"
        );
        state.producers[self.id].window = 0;
    }
}

impl Drop for BatchLease {
    fn drop(&mut self) {
        {
            let mut state = self.producer.budget.state.lock_irqsave();
            state.usage.dma_bytes -= self.bytes;
            state.usage.requests -= self.requests;
            state.usage.batches -= 1;
            state.producers[self.producer.id].batches -= 1;
            if self.quarantined.load(Ordering::Relaxed) {
                state.usage.quarantined_bytes -= self.bytes;
            }
        }
        self.producer.budget.wake_waiters();
    }
}

impl dma_api::DmaRetention for BatchLease {
    fn quarantined(&self) {
        // Only this bit elects the counter updater; accounting itself is locked.
        if !self.quarantined.swap(true, Ordering::Relaxed) {
            self.producer
                .budget
                .state
                .lock_irqsave()
                .usage
                .quarantined_bytes += self.bytes;
        }
    }
}

fn validate_window(window: usize) -> BlockResult<()> {
    match window {
        1 | 2 | 4 | 8 => Ok(()),
        _ => Err(BlockError::InvalidRequest),
    }
}

#[cfg(test)]
mod tests {
    use alloc::{boxed::Box, task::Wake};
    use core::{future::Future, pin::Pin, sync::atomic::AtomicUsize, task::Context};

    use super::*;

    struct WakeProbe {
        budget: Arc<Budget>,
        wakes: AtomicUsize,
    }
    impl Wake for WakeProbe {
        fn wake(self: Arc<Self>) {
            self.wake_by_ref();
        }
        fn wake_by_ref(self: &Arc<Self>) {
            assert!(
                self.budget.state.try_lock_irqsave().is_some(),
                "wake outside budget lock"
            );
            self.wakes.fetch_add(1, Ordering::Relaxed);
        }
    }

    fn poll<F: Future>(future: Pin<&mut F>, waker: &Waker) -> Poll<F::Output> {
        future.poll(&mut Context::from_waker(waker))
    }

    fn ready<F: Future>(future: F) -> F::Output {
        let mut future = core::pin::pin!(future);
        match poll(future.as_mut(), Waker::noop()) {
            Poll::Ready(value) => value,
            Poll::Pending => panic!("controlled admission must be ready"),
        }
    }

    #[test]
    fn quota_fifo_cancel_close_and_window_changes_preserve_bounds() {
        let budget = Budget::new(QuotaConfig {
            dma_bytes: 8192,
            requests: 2,
            waiters: 2,
        })
        .unwrap();
        let a = budget.producer(1).unwrap();
        let b = budget.producer(8).unwrap();
        assert!(matches!(
            budget.producer(3),
            Err(BlockError::InvalidRequest)
        ));
        let probe = Arc::new(WakeProbe {
            budget: budget.clone(),
            wakes: AtomicUsize::new(0),
        });
        let waker = Waker::from(probe.clone());
        let lease1 = ready(a.reserve(4096, 1)).unwrap();
        let mut growing = Box::pin(a.reserve(4096, 1));
        assert!(poll(growing.as_mut(), &waker).is_pending());
        a.set_window(2).unwrap();
        assert_eq!(
            probe.wakes.load(Ordering::Relaxed),
            1,
            "window expansion wakes its waiter"
        );
        let lease2 = match poll(growing.as_mut(), &waker) {
            Poll::Ready(Ok(lease)) => lease,
            _ => panic!("increasing the window must admit its pending producer"),
        };
        drop(growing);
        a.set_window(1).unwrap();
        assert!(matches!(a.set_window(0), Err(BlockError::InvalidRequest)));
        let mut first = Box::pin(a.reserve(4096, 1));
        let mut second = Box::pin(b.reserve(4096, 1));
        assert!(poll(first.as_mut(), &waker).is_pending());
        assert!(poll(second.as_mut(), &waker).is_pending());
        assert!(matches!(
            ready(b.reserve(4096, 1)),
            Err(BlockError::ResourceBusy)
        ));
        assert!(matches!(
            ready(b.reserve(12288, 1)),
            Err(BlockError::InvalidRequest)
        ));
        drop(lease1);
        // Lowering the window does not revoke lease2; strict FIFO also prevents
        // a later producer bypassing the waiting head while it is window-bound.
        assert!(poll(first.as_mut(), &waker).is_pending());
        assert!(poll(second.as_mut(), &waker).is_pending());
        drop(first);
        let second_lease = match poll(second.as_mut(), &waker) {
            Poll::Ready(Ok(lease)) => lease,
            _ => panic!("canceling FIFO head must unblock the next producer"),
        };
        drop(second);
        let mut closed = Box::pin(b.reserve(4096, 1));
        assert!(poll(closed.as_mut(), &waker).is_pending());
        budget.close();
        assert!(matches!(
            poll(closed.as_mut(), &waker),
            Poll::Ready(Err(BlockError::Io))
        ));
        drop(closed);
        assert!(probe.wakes.load(Ordering::Relaxed) > 0);
        drop(lease2);
        drop(second_lease);
        let final_usage = budget.snapshot();
        assert_eq!(
            (
                final_usage.dma_bytes,
                final_usage.requests,
                final_usage.batches,
                final_usage.waiters
            ),
            (0, 0, 0, 0)
        );
        assert_eq!(
            (
                final_usage.peak_dma_bytes,
                final_usage.peak_requests,
                final_usage.peak_waiters
            ),
            (8192, 2, 2)
        );
        assert!(final_usage.closed);
        drop(a);
        drop(b);
    }

    #[test]
    fn quota_retains_results_and_quarantine_until_last_resource_owner() {
        use dma_api::DmaRetention;
        let budget = Budget::new(QuotaConfig {
            dma_bytes: 4096,
            requests: 2,
            waiters: 2,
        })
        .unwrap();
        let producer = budget.producer(8).unwrap();
        assert!(Arc::ptr_eq(producer.budget(), &budget));
        let lease = ready(producer.reserve(4096, 1)).unwrap();
        let unread_result = lease.clone();
        drop(lease);
        let mut waiting = Box::pin(producer.reserve(4096, 1));
        assert!(poll(waiting.as_mut(), Waker::noop()).is_pending());
        assert_eq!(budget.snapshot().dma_bytes, 4096);
        unread_result.quarantined();
        unread_result.quarantined();
        assert_eq!(budget.snapshot().quarantined_bytes, 4096);
        // The DMA library leaks this lease when hardware cannot quiesce. Here
        // retain it explicitly to verify the same unavailable capacity state.
        assert!(poll(waiting.as_mut(), Waker::noop()).is_pending());
        drop(waiting);
        drop(unread_result);
        assert_eq!(budget.snapshot().quarantined_bytes, 0);
        let flush = ready(producer.reserve(0, 1)).unwrap();
        assert_eq!(
            (budget.snapshot().dma_bytes, budget.snapshot().requests),
            (0, 1)
        );
        let flush2 = ready(producer.reserve(0, 1)).unwrap();
        let mut metadata_wait = Box::pin(producer.reserve(0, 1));
        assert!(
            poll(metadata_wait.as_mut(), Waker::noop()).is_pending(),
            "zero-DMA control requests must still obey the shared request cap"
        );
        assert_eq!(
            (budget.snapshot().dma_bytes, budget.snapshot().requests),
            (0, 2)
        );
        drop(metadata_wait);
        drop(flush);
        drop(flush2);
        assert_eq!(budget.snapshot().requests, 0);
        assert!(
            Budget::new(QuotaConfig {
                waiters: 65,
                ..QuotaConfig::default()
            })
            .is_err()
        );
        let mut producers = alloc::vec::Vec::new();
        for _ in 1..MAX_PRODUCERS {
            producers.push(budget.producer(4).unwrap());
        }
        assert!(matches!(budget.producer(4), Err(BlockError::ResourceBusy)));
        drop(producers.pop());
        drop(budget.producer(4).unwrap());
        let unresolved = ready(producer.reserve(4096, 1)).unwrap();
        budget.quarantine_outstanding();
        assert_eq!(budget.snapshot().quarantined_bytes, 4096);
        drop(unresolved);
        budget.close();
        assert!(matches!(budget.producer(4), Err(BlockError::Io)));
    }
}

//! Eight persistent logical lanes; one shared producer window controls admission.
use std::{
    cell::{Cell, RefCell},
    future::poll_fn,
    rc::Rc,
    sync::{
        Arc, OnceLock,
        atomic::{AtomicUsize, Ordering},
    },
    task::Poll,
    time::{Duration, Instant},
};

use atomic_waker::AtomicWaker;
use ax_block::{
    DeviceRef, VolumeDescriptor,
    async_io::{AsyncVolume, BatchIo},
};
use ax_std::os::arceos::task::{
    executor::LocalExecutor, sync::WaitQueue, thread::current::current_thread_handle,
};
use s4_bench_metrics::Histogram;
use s5_window_control::{Controller, Observation};

use super::{
    QUOTA, RunConfig, histogram_json, lba, message, nanos, open, pressure,
    progress::{Compute, Progress, observe},
    read_owned, retire, verify,
};

const LANES: usize = 8;
const TRACE_CAPACITY: usize = 256;

struct Pacer {
    offered: AtomicUsize,
    wakers: [AtomicWaker; LANES],
    start: OnceLock<Instant>,
}
impl Pacer {
    fn wake_all(&self) {
        for w in &self.wakers {
            w.wake();
        }
    }
}

struct Gate {
    window: Cell<usize>,
    active: Cell<usize>,
    next: Cell<usize>,
    requests: usize,
    left: Cell<usize>,
    io_finish: Cell<u64>,
    finished: AtomicWaker,
    pacer: Arc<Pacer>,
}
impl Gate {
    async fn claim(&self, lane: usize) -> Option<usize> {
        poll_fn(|cx| {
            self.pacer.wakers[lane].register(cx.waker());
            let index = self.next.get();
            if index == self.requests {
                return Poll::Ready(None);
            }
            if self.active.get() < self.window.get()
                && index < self.pacer.offered.load(Ordering::Acquire)
            {
                self.active.set(self.active.get() + 1);
                self.next.set(index + 1);
                Poll::Ready(Some(index))
            } else {
                Poll::Pending
            }
        })
        .await
    }
    fn release(&self) {
        self.active.set(self.active.get() - 1);
        self.pacer.wake_all();
    }
    fn finish(&self) {
        self.left.set(self.left.get() - 1);
        self.finished.wake();
    }
    async fn wait(&self) {
        poll_fn(|cx| {
            self.finished.register(cx.waker());
            if self.left.get() == 0 {
                Poll::Ready(())
            } else {
                Poll::Pending
            }
        })
        .await;
    }
}

struct Epoch {
    end_ns: u64,
    elapsed_ns: u64,
    before: usize,
    after: usize,
    reason: u8,
    histogram: Histogram,
    admission_sum: u128,
    completion_sum: u128,
    peer_gap_ns: u64,
    dma_max: usize,
    backlog: bool,
    policy_ns: u64,
}

struct Stats {
    e2e: Histogram,
    admission: Histogram,
    completion: Histogram,
    epoch: Histogram,
    admission_sum: u128,
    completion_sum: u128,
    last: u64,
    dma_max: usize,
    heap: usize,
    peer_max: u64,
    monitor_ns: u64,
    epochs: Vec<Epoch>,
    error: Option<String>,
}
impl Stats {
    fn new() -> Self {
        Self {
            e2e: Histogram::default(),
            admission: Histogram::default(),
            completion: Histogram::default(),
            epoch: Histogram::default(),
            admission_sum: 0,
            completion_sum: 0,
            last: 0,
            dma_max: 0,
            heap: 0,
            peer_max: 0,
            monitor_ns: 0,
            epochs: Vec::with_capacity(TRACE_CAPACITY),
            error: None,
        }
    }
}

pub(super) fn sequence(
    device: &Arc<DeviceRef>,
    descriptor: &VolumeDescriptor,
    run: &RunConfig,
    mode: usize,
) -> Result<(), String> {
    let initial = if mode == 11 {
        1
    } else if mode == 10 {
        2
    } else {
        mode
    };
    let volume = open(device, descriptor, initial)?;
    for index in 0..64 {
        drop(read_owned(&volume, lba(run.seed, index))?);
    }
    retire(&volume, 0)?;
    let controller = Rc::new(RefCell::new(
        Controller::new(run.config, initial).ok_or("controller configuration")?,
    ));
    let phases = if run.stage == 2 {
        [1, 2, 3, 4, 0]
    } else {
        [0, 1, 3, 2, 4]
    };
    let started = Instant::now();
    let mut work_ns = 0u64;
    for (position, phase) in phases.into_iter().enumerate() {
        let held = if phase == 3 {
            Some(pressure(&volume)?)
        } else {
            None
        };
        work_ns += measure(
            device,
            &volume,
            run,
            mode,
            position,
            phase,
            controller.clone(),
        )?;
        drop(held);
        retire(&volume, 0)?;
    }
    let q = volume.quota_snapshot();
    println!(
        "S5_MODE {{\"stage\":{},\"repetition\":{},\"mode\":{mode},\"work_ns\":{work_ns},\"\
         elapsed_ns\":{},\"final_window\":{},\"dma_peak\":{},\"quota_end\":0,\"trace_capacity\":\
         {TRACE_CAPACITY},\"trace_reserved_bytes\":{}}}",
        run.stage,
        run.repetition,
        nanos(started.elapsed()),
        if mode == 11 {
            controller.borrow().window()
        } else {
            initial
        },
        q.peak_dma_bytes,
        TRACE_CAPACITY * core::mem::size_of::<Epoch>()
    );
    Ok(())
}

fn sample(
    stats: &mut Stats,
    volume: &AsyncVolume,
    gate: &Gate,
    progress: &Progress,
    policy: (&RefCell<Controller>, &RunConfig, usize),
    clock: (u64, bool),
) -> Result<(), String> {
    let (controller, run, mode) = policy;
    let (end, force) = clock;
    if mode < 10 || (!force && end - stats.last < run.config.period_ns) {
        return Ok(());
    }
    if stats.epochs.len() == TRACE_CAPACITY {
        return Err("bounded S5 trace capacity exceeded".into());
    }
    let start = Instant::now();
    let (samples, logical_ns, _) = stats.epoch.totals();
    let gap = progress.max_gap.swap(0, Ordering::Relaxed);
    stats.peer_max = stats.peer_max.max(gap);
    let value = Observation {
        elapsed_ns: end - stats.last,
        samples,
        p99_ns: stats.epoch.percentile(99).unwrap_or(0),
        admission_mean_ns: if samples == 0 {
            0
        } else {
            (stats.admission_sum / u128::from(samples)) as u64
        },
        completion_mean_ns: if samples == 0 {
            0
        } else {
            (stats.completion_sum / u128::from(samples)) as u64
        },
        peer_gap_ns: gap,
        dma_peak_bytes: stats.dma_max,
        dma_limit_bytes: QUOTA,
        logical_ns,
        backlog: gate.next.get() < gate.pacer.offered.load(Ordering::Acquire),
    };
    let before = gate.window.get();
    let mut after = before;
    let mut reason = 254;
    let policy = Instant::now();
    if mode == 11 {
        let decision = controller.borrow_mut().observe(value);
        if decision.before != before {
            return Err("policy/application window diverged".into());
        }
        after = decision.after;
        reason = decision.reason as u8;
    }
    let policy_ns = if mode == 11 {
        nanos(policy.elapsed())
    } else {
        0
    };
    if after != before {
        volume.set_window(after).map_err(message)?;
        gate.window.set(after);
        gate.pacer.wake_all();
    }
    stats.epochs.push(Epoch {
        end_ns: end,
        elapsed_ns: value.elapsed_ns,
        before,
        after,
        reason,
        histogram: core::mem::take(&mut stats.epoch),
        admission_sum: stats.admission_sum,
        completion_sum: stats.completion_sum,
        peer_gap_ns: gap,
        dma_max: stats.dma_max,
        backlog: value.backlog,
        policy_ns,
    });
    stats.last = end;
    stats.admission_sum = 0;
    stats.completion_sum = 0;
    stats.dma_max = 0;
    stats.monitor_ns += nanos(start.elapsed());
    Ok(())
}

fn measure(
    device: &Arc<DeviceRef>,
    volume: &AsyncVolume,
    run: &RunConfig,
    mode: usize,
    position: usize,
    phase: usize,
    controller: Rc<RefCell<Controller>>,
) -> Result<u64, String> {
    let requests = if phase == 0 { 128 } else { 4096 };
    let window = if mode == 11 {
        controller.borrow().window()
    } else if mode == 10 {
        2
    } else {
        mode
    };
    let volume = volume.clone();
    volume.set_window(window).map_err(message)?;
    let owner = current_thread_handle().map_err(message)?;
    let executor = LocalExecutor::new(owner.wake_handle()).map_err(message)?;
    let wait = WaitQueue::new();
    let progress = Arc::new(Progress::default());
    let pacer = Arc::new(Pacer {
        offered: AtomicUsize::new(if phase == 0 { 0 } else { requests }),
        wakers: core::array::from_fn(|_| AtomicWaker::new()),
        start: OnceLock::new(),
    });
    let gate = Rc::new(Gate {
        window: Cell::new(window),
        active: Cell::new(0),
        next: Cell::new(0),
        requests,
        left: Cell::new(LANES + usize::from(phase == 2)),
        io_finish: Cell::new(0),
        finished: AtomicWaker::new(),
        pacer: pacer.clone(),
    });
    let stats = Rc::new(RefCell::new(Stats::new()));
    for lane in 0..LANES {
        let (gate, stats, progress, controller, volume, run) = (
            gate.clone(),
            stats.clone(),
            progress.clone(),
            controller.clone(),
            volume.clone(),
            run.clone(),
        );
        executor.spawn(async move {
            let result = observe(
                worker(
                    &volume,
                    &gate,
                    &stats,
                    &progress,
                    &controller,
                    &run,
                    (mode, lane),
                ),
                &progress,
            )
            .await;
            if let Err(error) = result {
                stats.borrow_mut().error = Some(error);
            }
            gate.finish();
        });
    }
    let compute_target = if phase == 2 { requests * 16 } else { 0 };
    if phase == 2 {
        let gate = gate.clone();
        let compute = Compute::new(progress.clone(), compute_target);
        executor.spawn(async move {
            compute.await;
            gate.finish();
        });
    }
    let pacing = if phase == 0 {
        let pacer = pacer.clone();
        Some(std::thread::spawn(move || {
            while pacer.start.get().is_none() {
                std::thread::yield_now();
            }
            let epoch = *pacer.start.get().expect("pacer epoch");
            for released in 1..=requests {
                let deadline = epoch + Duration::from_nanos(released as u64 * 20_000_000);
                std::thread::sleep(deadline.saturating_duration_since(Instant::now()));
                pacer.offered.store(released, Ordering::Release);
                pacer.wake_all();
            }
        }))
    } else {
        None
    };
    let before = device.io_stats();
    let epoch = Instant::now();
    progress
        .epoch
        .set(epoch)
        .map_err(|_| "duplicate progress epoch")?;
    pacer
        .start
        .set(epoch)
        .map_err(|_| "duplicate pacing epoch")?;
    executor.run(gate.wait(), |condition| {
        wait.wait_until(|| condition.should_abort());
    });
    if let Some(thread) = pacing {
        thread.join().map_err(|_| "pacer thread panicked")?;
    }
    drop(executor);
    let mut stats = stats.borrow_mut();
    if let Some(error) = &stats.error {
        return Err(error.clone());
    }
    let io_end = gate.io_finish.get();
    sample(
        &mut stats,
        &volume,
        &gate,
        &progress,
        (&controller, run, mode),
        (nanos(epoch.elapsed()), true),
    )?;
    let after = device.io_stats();
    if after.reads - before.reads != requests as u64
        || after.sectors_read - before.sectors_read != (requests * 8) as u64
        || after.writes != before.writes
        || after.failed_requests != before.failed_requests
        || after.inflight != 0
    {
        return Err(format!("S5 device accounting {before:?} -> {after:?}"));
    }
    retire(&volume, if phase == 3 { 24576 } else { 0 })?;
    let wall = nanos(epoch.elapsed());
    if progress.chunks.load(Ordering::Relaxed) != compute_target {
        return Err("S5 compute work mismatch".into());
    }
    stats.peer_max = stats.peer_max.max(progress.max_gap.load(Ordering::Relaxed));
    println!(
        "S5_PHASE {{\"stage\":{},\"repetition\":{},\"mode\":{mode},\"position\":{position},\"\
         phase\":{phase},\"requests\":{requests},\"bytes\":4096,\"window_start\":{window},\"\
         window_end\":{},\"wall_ns\":{wall},\"io_finish_ns\":{io_end},\"held_bytes\":{},\"\
         quota_bytes_end\":{},\"quota_requests_end\":{},\"quota_waiters_end\":0,\"device_reads\":\
         {},\"device_sectors\":{},\"errors\":0,\"failed\":0,\"sampled_heap\":{},\"monitor_ns\":{},\
         \"epochs\":{},\"peer_target\":{compute_target},\"peer_chunks\":{},\"peer_checksum\":{},\"\
         peer_max_gap_ns\":{},\"e2e\":{},\"admission\":{},\"completion\":{}}}",
        run.stage,
        run.repetition,
        gate.window.get(),
        if phase == 3 { 24576 } else { 0 },
        if phase == 3 { 24576 } else { 0 },
        if phase == 3 { 6 } else { 0 },
        after.reads - before.reads,
        after.sectors_read - before.sectors_read,
        stats.heap,
        stats.monitor_ns,
        stats.epochs.len(),
        progress.chunks.load(Ordering::Relaxed),
        progress.checksum.load(Ordering::Relaxed),
        stats.peer_max,
        histogram_json(&stats.e2e),
        histogram_json(&stats.admission),
        histogram_json(&stats.completion)
    );
    for (index, observation) in stats.epochs.iter().enumerate() {
        println!(
            "S5_EPOCH {{\"stage\":{},\"repetition\":{},\"mode\":{mode},\"position\":{position},\"\
             phase\":{phase},\"epoch\":{index},\"end_ns\":{},\"elapsed_ns\":{},\"before\":{},\"\
             after\":{},\"reason\":{},\"admission_sum\":{},\"completion_sum\":{},\"peer_gap_ns\":\
             {},\"dma_observed_max\":{},\"backlog\":{},\"policy_ns\":{},\"e2e\":{}}}",
            run.stage,
            run.repetition,
            observation.end_ns,
            observation.elapsed_ns,
            observation.before,
            observation.after,
            observation.reason,
            observation.admission_sum,
            observation.completion_sum,
            observation.peer_gap_ns,
            observation.dma_max,
            observation.backlog,
            observation.policy_ns,
            histogram_json(&observation.histogram)
        );
    }
    Ok(wall)
}

async fn worker(
    volume: &AsyncVolume,
    gate: &Gate,
    stats: &RefCell<Stats>,
    progress: &Progress,
    controller: &RefCell<Controller>,
    run: &RunConfig,
    (mode, lane): (usize, usize),
) -> Result<(), String> {
    let mut buffer = [0u8; 4096];
    while let Some(index) = gate.claim(lane).await {
        let address = lba(run.seed, index);
        progress.outstanding.fetch_add(1, Ordering::Relaxed);
        let t0 = Instant::now();
        let group = volume
            .submit_batch(&[BatchIo::Read {
                lba: address,
                block_count: 8,
            }])
            .await
            .map_err(message)?;
        let t1 = Instant::now();
        let results = group.recv_async().await.map_err(message)?;
        let t2 = Instant::now();
        progress.outstanding.fetch_sub(1, Ordering::Relaxed);
        if results.len() != 1 {
            return Err("S5 request count".into());
        }
        for result in results {
            result.result.map_err(message)?;
            let completed = result.data.ok_or("S5 DMA missing")?;
            completed.copy_to_slice_cpu(&mut buffer);
            let q = volume.quota_snapshot();
            let mut stats = stats.borrow_mut();
            if q.dma_bytes > QUOTA {
                return Err("S5 authoritative quota overflow".into());
            }
            stats.dma_max = stats.dma_max.max(q.dma_bytes);
            stats.heap = stats.heap.max(ax_alloc::global_allocator().used_bytes());
        }
        verify(&buffer, address)?;
        gate.release();
        if gate.next.get() == gate.requests && gate.active.get() == 0 {
            gate.io_finish
                .set(nanos(progress.epoch.get().expect("epoch").elapsed()));
        }
        let mut stats = stats.borrow_mut();
        let latency = nanos(t2.duration_since(t0));
        let admission = nanos(t1.duration_since(t0));
        let completion = nanos(t2.duration_since(t1));
        stats.e2e.record(latency);
        stats.admission.record(admission);
        stats.completion.record(completion);
        if mode >= 10 {
            stats.epoch.record(latency);
            stats.admission_sum += u128::from(admission);
            stats.completion_sum += u128::from(completion);
        }
        sample(
            &mut stats,
            volume,
            gate,
            progress,
            (controller, run, mode),
            (nanos(progress.epoch.get().expect("epoch").elapsed()), false),
        )?;
    }
    Ok(())
}

//! Identical admission and DMA path with blocking or asynchronous completion.

use std::{
    cell::{Cell, RefCell},
    future::poll_fn,
    rc::Rc,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    task::Poll,
    time::{Duration, Instant},
};

use atomic_waker::AtomicWaker;
use ax_block::{
    DeviceRef, VolumeAccess, VolumeDescriptor,
    async_io::{AsyncVolume, BatchIo, QuotaConfig, QuotaSnapshot},
};
use ax_std::os::arceos::task::{
    executor::{LocalExecutor, block_on},
    sync::WaitQueue,
    thread::current::current_thread_handle,
};

use super::{
    Config, Measurements, message, nanos,
    progress::{Compute, Progress, observe},
    report_stats, validate_counts, verify,
};

struct Done {
    remaining: Cell<usize>,
    finished: AtomicWaker,
}
impl Done {
    fn finish(&self) {
        self.remaining.set(self.remaining.get() - 1);
        self.finished.wake();
    }
    async fn wait(&self) {
        poll_fn(|context| {
            self.finished.register(context.waker());
            if self.remaining.get() == 0 {
                Poll::Ready(())
            } else {
                Poll::Pending
            }
        })
        .await;
    }
}

pub(super) fn measure(
    device: &Arc<DeviceRef>,
    descriptor: &VolumeDescriptor,
    config: Config,
) -> Result<String, String> {
    let volume = device
        .open_async_volume_with_quota(
            descriptor,
            VolumeAccess::ReadOnly,
            QuotaConfig {
                dma_bytes: config.quota,
                requests: 64,
                waiters: 64,
            },
        )
        .map_err(message)?;
    volume.set_window(config.window).map_err(message)?;
    let owner = current_thread_handle().map_err(message)?;
    let executor = LocalExecutor::new(owner.wake_handle()).map_err(message)?;
    let wait = WaitQueue::new();
    let progress = Arc::new(Progress::default());
    let stats = Rc::new(RefCell::new(Measurements::default()));
    let target = if config.compute {
        config.requests * 4
    } else {
        0
    };
    let asynchronous_peer = config.compute && !config.blocking;
    let done = Rc::new(Done {
        remaining: Cell::new(config.window + usize::from(asynchronous_peer)),
        finished: AtomicWaker::new(),
    });
    let io_finish = Rc::new(Cell::new(0u64));
    let lanes_left = Rc::new(Cell::new(config.window));
    for lane in 0..config.window {
        let volume = volume.clone();
        let stats = stats.clone();
        let progress = progress.clone();
        let done = done.clone();
        let io_finish = io_finish.clone();
        let lanes_left = lanes_left.clone();
        let buffer = vec![0u8; config.bytes];
        executor.spawn(async move {
            let result = observe(
                run_lane(&volume, config, lane, buffer, &stats, &progress),
                &progress,
            )
            .await;
            if let Err(error) = result {
                stats.borrow_mut().error = Some(error);
            }
            lanes_left.set(lanes_left.get() - 1);
            if lanes_left.get() == 0 {
                io_finish.set(nanos(
                    progress.epoch.get().expect("published epoch").elapsed(),
                ));
            }
            done.finish();
        });
    }
    if asynchronous_peer {
        let done = done.clone();
        let compute = Compute::new(progress.clone(), target);
        executor.spawn(async move {
            compute.await;
            done.finish();
        });
    }
    let thread = if config.compute && config.blocking {
        let compute = Compute::new(progress.clone(), target);
        let thread = std::thread::Builder::new()
            .name("s4-compute".into())
            .spawn(move || compute.run_thread())
            .map_err(message)?;
        while !progress.ready.load(Ordering::Acquire) {
            std::thread::yield_now();
        }
        Some(thread)
    } else {
        None
    };
    let before = device.io_stats();
    progress
        .epoch
        .set(Instant::now())
        .map_err(|_| "duplicate epoch")?;
    executor.run(done.wait(), |condition| {
        wait.wait_until(|| condition.should_abort());
    });
    if let Some(thread) = thread {
        thread.join().map_err(|_| "compute thread panicked")?;
    }
    drop(executor);
    let stats = stats.borrow();
    if let Some(error) = &stats.error {
        return Err(error.clone());
    }
    let accounting = validate_counts(config, before, device.io_stats())?;
    let retirement = wait_retired(&volume, || {})?;
    let quota = retirement.quota;
    let wall = nanos(progress.epoch.get().expect("published epoch").elapsed());
    if progress.chunks.load(Ordering::Relaxed) != target {
        return Err("compute work mismatch".into());
    }
    Ok(format!(
        "\"wall_ns\":{wall},\"retirement_ns\":{},\"retirement_yields\":{},\"io_finish_ns\":{},\"\
         dma_peak\":{},\"requests_peak\":{},\"waiters_peak\":{},\"quota_end\":0,\"polls\":{},\"\
         wakes\":{},\"sync_waits\":{},\"peer_target\":{target},\"peer_chunks\":{},\"\
         peer_during_io\":{},\"peer_checksum\":{},\"peer_max_gap_ns\":{},\"app_threads\":{},\
         {accounting},{}",
        retirement.elapsed_ns,
        retirement.yields,
        io_finish.get(),
        quota.peak_dma_bytes,
        quota.peak_requests,
        quota.peak_waiters,
        progress.polls.load(Ordering::Relaxed),
        progress.wakes.load(Ordering::Relaxed),
        if config.blocking { config.requests } else { 0 },
        progress.chunks.load(Ordering::Relaxed),
        progress.during_io.load(Ordering::Relaxed),
        progress.checksum.load(Ordering::Relaxed),
        progress.max_gap.load(Ordering::Relaxed),
        if config.compute && config.blocking {
            2
        } else {
            1
        },
        report_stats(&stats)
    ))
}

struct Retirement {
    quota: QuotaSnapshot,
    elapsed_ns: u64,
    yields: usize,
}

fn wait_retired(volume: &AsyncVolume, mut on_wait: impl FnMut()) -> Result<Retirement, String> {
    let started = Instant::now();
    let mut yields = 0;
    loop {
        let snapshot = volume.quota_snapshot();
        // Do not confuse completion delivery with final resource retirement.
        if snapshot.quarantined_bytes != 0 || snapshot.closed {
            return Err(format!(
                "unexpected isolation/closure at retirement: {snapshot:?}"
            ));
        }
        if snapshot.dma_bytes == 0
            && snapshot.requests == 0
            && snapshot.batches == 0
            && snapshot.waiters == 0
        {
            return Ok(Retirement {
                quota: snapshot,
                elapsed_ns: nanos(started.elapsed()),
                yields,
            });
        }
        if started.elapsed() > Duration::from_secs(5) {
            return Err(format!(
                "resources did not retire within five seconds: {snapshot:?}"
            ));
        }
        on_wait();
        yields += 1;
        std::thread::yield_now();
    }
}

pub(super) fn retirement_probe(
    device: &Arc<DeviceRef>,
    descriptor: &VolumeDescriptor,
) -> Result<(), String> {
    let volume = device
        .open_async_volume_with_quota(
            descriptor,
            VolumeAccess::ReadOnly,
            QuotaConfig {
                dma_bytes: 8192,
                requests: 4,
                waiters: 4,
            },
        )
        .map_err(message)?;
    let group = block_on(volume.submit_batch(&[BatchIo::Read {
        lba: super::START_LBA,
        block_count: 8,
    }]))
    .map_err(message)?;
    let mut results = group.recv().map_err(message)?;
    if results.len() != 1 {
        return Err("retirement probe completion count".into());
    }
    let result = results.remove(0);
    result.result.map_err(message)?;
    let completed = result.data.ok_or("retirement probe lost DMA")?;
    let mut buffer = [0u8; 4096];
    completed.copy_to_slice_cpu(&mut buffer);
    verify(&buffer, super::START_LBA)?;
    let ready = Arc::new(AtomicBool::new(false));
    let release = Arc::new(AtomicBool::new(false));
    let held = volume.quota_snapshot().dma_bytes;
    let worker_ready = ready.clone();
    let worker_release = release.clone();
    let worker = std::thread::spawn(move || {
        worker_ready.store(true, Ordering::Release);
        while !worker_release.load(Ordering::Acquire) {
            std::thread::yield_now();
        }
        drop(completed);
    });
    while !ready.load(Ordering::Acquire) {
        std::thread::yield_now();
    }
    let outcome = wait_retired(&volume, || release.store(true, Ordering::Release));
    release.store(true, Ordering::Release);
    worker
        .join()
        .map_err(|_| "retirement probe worker panicked")?;
    let retirement = outcome?;
    if held != 4096 || retirement.yields == 0 {
        return Err("retirement probe did not observe a deliberately retained lease".into());
    }
    println!(
        "S4_RETIRE_PROBE held={held} yields={} final_bytes=0 final_requests=0",
        retirement.yields
    );
    Ok(())
}

async fn run_lane(
    volume: &AsyncVolume,
    config: Config,
    lane: usize,
    mut buffer: Vec<u8>,
    stats: &RefCell<Measurements>,
    progress: &Progress,
) -> Result<(), String> {
    for index in (lane..config.requests).step_by(config.window) {
        let lba = config.lba(index);
        progress.outstanding.fetch_add(1, Ordering::Relaxed);
        let t0 = Instant::now();
        let group = volume
            .submit_batch(&[BatchIo::Read {
                lba,
                block_count: (config.bytes / 512) as u32,
            }])
            .await
            .map_err(message)?;
        let t1 = Instant::now();
        let results = if config.blocking {
            group.recv()
        } else {
            group.recv_async().await
        }
        .map_err(message)?;
        let t2 = Instant::now();
        progress.outstanding.fetch_sub(1, Ordering::Relaxed);
        if results.len() != 1 {
            return Err("single-request completion group length mismatch".into());
        }
        for result in results {
            result.result.map_err(message)?;
            let completed = result.data.ok_or("read returned no DMA")?;
            if completed.len().get() != config.bytes {
                return Err("DMA length mismatch".into());
            }
            completed.copy_to_slice_cpu(&mut buffer);
            let mut stats = stats.borrow_mut();
            stats.sample();
        }
        verify(&buffer, lba)?;
        let mut stats = stats.borrow_mut();
        stats.e2e.record(nanos(t2.duration_since(t0)));
        stats.admission.record(nanos(t1.duration_since(t0)));
        stats.completion.record(nanos(t2.duration_since(t1)));
    }
    Ok(())
}

//! S3 real-runtime bounded admission, delayed results, and multi-producer I/O.
use core::{
    future::{Future, poll_fn},
    pin::Pin,
    task::{Context, Poll, Waker},
};
use std::{
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    task::Wake,
};

use ax_block::{
    BlockError, BlockRegion, DeviceRef, VolumeAccess,
    async_io::{AsyncVolume, BatchIo, QuotaConfig},
    block::runtime::{BlockRuntime, release_block_irqs_for_passthrough},
};
use ax_std::os::arceos::task::{
    executor::{LocalExecutor, block_on},
    sync::WaitQueue,
    thread::current::current_thread_handle,
};

const START: u64 = 128 + 16 * 1024 * 1024 / 512;
const BYTES: usize = 4096;
const QUOTA: usize = 8 * BYTES;
const REQUESTS: usize = 16;
const SEED: u64 = 0x5333_444d_415f_494f;
type Job = Pin<Box<dyn Future<Output = Result<(), String>>>>;

pub fn run() -> Result<(), String> {
    let device = BlockRuntime::installed_devices()
        .ok_or("no runtime")?
        .iter()
        .find(|device| device.device_info().num_blocks * 512 == 128 * 1024 * 1024)
        .ok_or("no data disk")?;
    let descriptor = device
        .describe_volume(BlockRegion {
            start_lba: START,
            end_lba: START + 8192,
        })
        .map_err(msg)?;
    let owner = current_thread_handle().map_err(msg)?;
    let executor = LocalExecutor::new(owner.wake_handle()).map_err(msg)?;
    let wait = WaitQueue::new();
    let cases = [(4, 1, 96), (4, 2, 96), (4, 4, 96), (4, 8, 96), (8, 4, 32)];
    let mut total = 0;
    for (phase, (producers, window, iterations)) in cases.into_iter().enumerate() {
        let volume = device
            .open_async_volume_with_quota(
                &descriptor,
                VolumeAccess::ReadWrite,
                QuotaConfig {
                    dma_bytes: QUOTA,
                    requests: REQUESTS,
                    waiters: 64,
                },
            )
            .map_err(msg)?;
        volume.set_window(window).map_err(msg)?;
        let mut endpoints = vec![volume.clone()];
        for _ in 1..producers {
            endpoints.push(volume.producer(window).map_err(msg)?);
        }
        let counts: Arc<Vec<AtomicUsize>> =
            Arc::new((0..producers).map(|_| AtomicUsize::new(0)).collect());
        let before = device.io_stats();
        let mut jobs: Vec<Option<Job>> = Vec::new();
        for (producer, endpoint) in endpoints.into_iter().enumerate() {
            for lane in 0..window {
                let endpoint = endpoint.clone();
                let counts = counts.clone();
                jobs.push(Some(Box::pin(async move {
                    lane_io(endpoint, phase, producer, lane, iterations, counts).await
                })));
            }
        }
        executor.run(join(&mut jobs), |condition| {
            wait.wait_until(|| condition.should_abort());
        })?;
        block_on(volume.flush()).map_err(msg)?;
        let after = device.io_stats();
        let expected_calls = (producers * window * iterations) as u64;
        if after.reads - before.reads != expected_calls
            || after.writes - before.writes != expected_calls
            || after.sectors_read - before.sectors_read != expected_calls * 8
            || after.sectors_written - before.sectors_written != expected_calls * 8
            || after.failed_requests != before.failed_requests
            || after.inflight != 0
        {
            return Err("native counters do not cover the stress workload".into());
        }
        let usage = volume.quota_snapshot();
        if usage.dma_bytes != 0
            || usage.requests != 0
            || usage.batches != 0
            || usage.waiters != 0
            || usage.quarantined_bytes != 0
            || usage.peak_dma_bytes > QUOTA
            || usage.peak_requests > REQUESTS
        {
            return Err("quota did not recover to baseline".into());
        }
        let per_producer = window * iterations * 2;
        for count in counts.iter() {
            if count.load(Ordering::Relaxed) != per_producer {
                return Err("producer starved or lost work".into());
            }
        }
        let completed = producers * per_producer;
        total += completed;
        println!(
            "S3_STRESS phase={} producers={} window={} iterations={} requests={} per_producer={} \
             quota={} peak_bytes={} peak_requests={} peak_waiters={} final_bytes=0 \
             final_requests=0 final_batches=0 final_waiters=0 quarantined=0 errors=0 reads={} \
             writes={} failed=0 inflight=0",
            phase,
            producers,
            window,
            iterations,
            completed,
            per_producer,
            QUOTA,
            usage.peak_dma_bytes,
            usage.peak_requests,
            usage.peak_waiters,
            after.reads - before.reads,
            after.writes - before.writes
        );
    }
    if total < 10000 {
        return Err("insufficient pressure requests".into());
    }
    let before = device.io_stats();
    executor.run(probes(device, &descriptor), |condition| {
        wait.wait_until(|| condition.should_abort());
    })?;
    let after = device.io_stats();
    if after.failed_requests != before.failed_requests || after.inflight != 0 {
        return Err("probe I/O failed or remained inflight".into());
    }
    println!(
        "S3_TOTAL requests={} data_errors=0 unexpected_timeouts=0 axtest={}",
        total,
        u8::from(cfg!(axtest))
    );
    // This final task-context operation uses the native IRQ/controller shutdown,
    // after data verification. It is intentionally outside the local executor.
    shutdown_probe(device, &descriptor)?;
    Ok(())
}

async fn join(jobs: &mut [Option<Job>]) -> Result<(), String> {
    let mut cursor = 0;
    poll_fn(|context| {
        let mut remaining = 0;
        for delta in 0..jobs.len() {
            let index = (cursor + delta) % jobs.len();
            if let Some(job) = &mut jobs[index] {
                match job.as_mut().poll(context) {
                    Poll::Ready(result) => {
                        result?;
                        jobs[index] = None;
                    }
                    Poll::Pending => remaining += 1,
                }
            }
        }
        cursor = (cursor + 1) % jobs.len();
        if remaining == 0 {
            Poll::Ready(Ok::<(), String>(()))
        } else {
            Poll::Pending
        }
    })
    .await
}

async fn lane_io(
    volume: AsyncVolume,
    phase: usize,
    producer: usize,
    lane: usize,
    iterations: usize,
    counts: Arc<Vec<AtomicUsize>>,
) -> Result<(), String> {
    let global_lane = producer * 8 + lane;
    let base_lba = START + (phase * 64 + (global_lane * 13) % 64) as u64 * 16;
    let mut random = SEED ^ ((phase as u64) << 32) ^ global_lane as u64;
    let mut expected = vec![0u8; BYTES];
    let mut actual = vec![0u8; BYTES];
    for iteration in 0..iterations {
        random ^= random << 13;
        random ^= random >> 7;
        random ^= random << 17;
        let lba = base_lba + (random & 1) * 8;
        let tag = SEED
            ^ ((phase as u64) << 56)
            ^ ((global_lane as u64) << 40)
            ^ ((iteration as u64) << 16);
        for (word, bytes) in expected.as_chunks_mut::<8>().0.iter_mut().enumerate() {
            bytes.copy_from_slice(&(tag ^ word as u64).to_le_bytes());
        }
        let write = volume
            .submit_batch(&[BatchIo::Write {
                lba,
                data: &expected,
            }])
            .await
            .map_err(msg)?;
        let written = write.recv_async().await.map_err(msg)?;
        for result in &written {
            result.result.map_err(msg)?;
        }
        drop(written);
        counts[producer].fetch_add(1, Ordering::Relaxed);
        let read = volume
            .submit_batch(&[BatchIo::Read {
                lba,
                block_count: 8,
            }])
            .await
            .map_err(msg)?;
        let read = read.recv_async().await.map_err(msg)?;
        if read.len() != 1 {
            return Err("read membership changed".into());
        }
        read[0].result.map_err(msg)?;
        read[0]
            .data
            .as_ref()
            .ok_or("missing read backing")?
            .copy_to_slice_cpu(&mut actual);
        if actual != expected {
            return Err(format!(
                "data mismatch phase={phase} producer={producer} lane={lane}"
            ));
        }
        drop(read);
        counts[producer].fetch_add(1, Ordering::Relaxed);
        let snapshot = volume.quota_snapshot();
        if snapshot.dma_bytes > QUOTA || snapshot.requests > REQUESTS {
            return Err("live quota limit exceeded".into());
        }
    }
    Ok(())
}

async fn probes(
    device: &Arc<DeviceRef>,
    descriptor: &ax_block::VolumeDescriptor,
) -> Result<(), String> {
    let volume = device
        .open_async_volume_with_quota(
            descriptor,
            VolumeAccess::ReadWrite,
            QuotaConfig {
                dma_bytes: BYTES,
                requests: 2,
                waiters: 2,
            },
        )
        .map_err(msg)?;
    let plan = [BatchIo::Read {
        lba: START,
        block_count: 1,
    }];
    let delayed = volume.submit_batch(&plan).await.map_err(msg)?;
    // The native flush barrier confirms data retirement without receiving the
    // group's result: completed-but-unconsumed backing must remain charged.
    volume.flush().await.map_err(msg)?;
    if volume.quota_snapshot().dma_bytes != BYTES {
        return Err("completed but unreceived backing was released from quota".into());
    }
    let mut results = delayed.recv_async().await.map_err(msg)?;
    results[0].result.map_err(msg)?;
    let cpu = results[0]
        .data
        .take()
        .ok_or("missing delayed backing")?
        .into_cpu_buffer();
    drop(results);
    if volume.quota_snapshot().dma_bytes != BYTES {
        return Err("512B allocation was not charged as a page".into());
    }
    {
        let mut blocked = Box::pin(volume.submit_batch(&plan));
        poll_fn(|context| {
            if blocked.as_mut().poll(context).is_ready() {
                return Poll::Ready(Err("unconsumed result did not backpressure".into()));
            }
            Poll::Ready(Ok::<(), String>(()))
        })
        .await?;
        if volume.quota_snapshot().waiters != 1 {
            return Err("quota waiter was not registered".into());
        }
    }
    if volume.quota_snapshot().waiters != 0 {
        return Err("pre-admission cancellation leaked a waiter".into());
    }
    drop(cpu);
    if volume.quota_snapshot().dma_bytes != 0 {
        return Err("CPU buffer release did not return quota".into());
    }
    // Dropping an accepted receiver leaves retirement to the runtime. Flush
    // cannot complete until the native data barrier has retired that request.
    let canceled = volume.submit_batch(&plan).await.map_err(msg)?;
    drop(canceled);
    volume.flush().await.map_err(msg)?;
    if volume.quota_snapshot().dma_bytes != 0 {
        return Err("accepted cancellation did not retire".into());
    }
    let held = volume
        .submit_batch(&plan)
        .await
        .map_err(msg)?
        .recv_async()
        .await
        .map_err(msg)?;
    held[0].result.map_err(msg)?;
    let mut closing = Box::pin(volume.submit_batch(&plan));
    poll_fn(|context| {
        if closing.as_mut().poll(context).is_ready() {
            return Poll::Ready(Err("close probe did not wait".into()));
        }
        volume.close();
        match closing.as_mut().poll(context) {
            Poll::Ready(Err(BlockError::Io)) => Poll::Ready(Ok::<(), String>(())),
            _ => Poll::Ready(Err("closed quota waiter did not terminate".into())),
        }
    })
    .await?;
    drop(closing);
    drop(held);
    let usage = volume.quota_snapshot();
    if usage.dma_bytes != 0 || usage.requests != 0 || usage.waiters != 0 {
        return Err("closed endpoint leaked resources".into());
    }
    drop(volume);
    let rounded = device
        .open_async_volume_with_quota(
            descriptor,
            VolumeAccess::ReadWrite,
            QuotaConfig {
                dma_bytes: 16384,
                requests: 2,
                waiters: 2,
            },
        )
        .map_err(msg)?;
    let non_power = rounded
        .submit_batch(&[BatchIo::Read {
            lba: START,
            block_count: 24,
        }])
        .await
        .map_err(msg)?
        .recv_async()
        .await
        .map_err(msg)?;
    non_power[0].result.map_err(msg)?;
    if rounded.quota_snapshot().dma_bytes != 16384 {
        return Err("Buddy order rounding was undercharged".into());
    }
    drop(non_power);
    if rounded.quota_snapshot().dma_bytes != 0 {
        return Err("rounded reservation was not released".into());
    }
    println!(
        "S3_LIFECYCLE rounded_512_to=4096 delayed_result=1 cpu_escape_retained=1 \
         nonpow2_12288_to=16384 canceled_waiter=1 canceled_accepted=1 close_wakes=1 final_bytes=0 \
         final_requests=0 final_waiters=0"
    );
    Ok(())
}

#[derive(Default)]
struct WakeCount(AtomicUsize);
impl Wake for WakeCount {
    fn wake(self: Arc<Self>) {
        self.wake_by_ref();
    }
    fn wake_by_ref(self: &Arc<Self>) {
        self.0.fetch_add(1, Ordering::Relaxed);
    }
}
fn shutdown_probe(
    device: &Arc<DeviceRef>,
    descriptor: &ax_block::VolumeDescriptor,
) -> Result<(), String> {
    let volume = device
        .open_async_volume_with_quota(
            descriptor,
            VolumeAccess::ReadWrite,
            QuotaConfig {
                dma_bytes: BYTES,
                requests: 2,
                waiters: 2,
            },
        )
        .map_err(msg)?;
    let plan = [BatchIo::Read {
        lba: START,
        block_count: 1,
    }];
    let accepted = block_on(volume.submit_batch(&plan)).map_err(msg)?;
    let probe = Arc::new(WakeCount::default());
    let waker = Waker::from(probe.clone());
    let mut waiting = Box::pin(volume.submit_batch(&plan));
    if waiting
        .as_mut()
        .poll(&mut Context::from_waker(&waker))
        .is_ready()
    {
        return Err("shutdown quota probe did not wait".into());
    }
    let released = release_block_irqs_for_passthrough().map_err(msg)?;
    if released == 0 || probe.0.load(Ordering::Relaxed) == 0 {
        return Err("native shutdown did not release IRQs and wake quota waiter".into());
    }
    if !matches!(
        waiting.as_mut().poll(&mut Context::from_waker(&waker)),
        Poll::Ready(Err(BlockError::Io))
    ) {
        return Err("device shutdown did not terminate quota admission".into());
    }
    drop(waiting);
    let terminal = block_on(accepted.recv_async()).map_err(msg)?;
    if terminal.len() != 1 {
        return Err("shutdown lost accepted completion".into());
    }
    let successful = usize::from(terminal[0].result.is_ok());
    drop(terminal);
    let usage = volume.quota_snapshot();
    if !usage.closed
        || usage.dma_bytes != 0
        || usage.requests != 0
        || usage.waiters != 0
        || usage.quarantined_bytes != 0
    {
        return Err("confirmed shutdown failed to recover quota".into());
    }
    println!(
        "S3_SHUTDOWN irqs_released={} waiter_wakes={} accepted_terminal=1 successful={} closed=1 \
         final_bytes=0 final_requests=0 final_waiters=0 quarantined=0",
        released,
        probe.0.load(Ordering::Relaxed),
        successful
    );
    Ok(())
}

fn msg(error: impl core::fmt::Display) -> String {
    error.to_string()
}

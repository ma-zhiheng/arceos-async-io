//! S2 normal-application integration through capability-scoped async batches.

mod progress;
mod stress;

use core::sync::atomic::Ordering;
use std::{sync::Arc, time::Instant};

use ax_block::{
    BlockDevice, BlockError, BlockRegion, VolumeAccess,
    async_io::{AsyncVolume, BatchIo, CompletedRequest},
    block::runtime::{BlockRuntime, block_batch_stats},
};
#[cfg(feature = "arceos")]
use ax_std as _;
use ax_std::os::arceos::task::{
    executor::{LocalExecutor, block_on},
    sync::WaitQueue,
    thread::current::current_thread_handle,
};
use progress::{Compute, Progress, finish_compute, observe};

const HEADER: &[u8] = b"ARCEOS_S2_DATA_DISK_V1\n";
const DISK_BYTES: u64 = 128 * 1024 * 1024;
const IO_BYTES: usize = 64 * 1024;
const ACTIVE_BYTES: usize = 16 * 1024 * 1024;
const START_LBA: u64 = 128;
const SEED: u64 = 0x5332_494f_5f32_3032;
const BATCH: usize = 4;
const ORDER: [usize; BATCH] = [3, 0, 2, 1];

fn main() {
    if let Err(error) = run() {
        panic!("S2_FAIL {error}");
    }
    println!("S2_PASS");
    if let Err(error) = stress::run() {
        panic!("S3_FAIL {error}");
    }
    println!("S3_PASS");
}

fn run() -> Result<(), String> {
    let devices = BlockRuntime::installed_devices().ok_or("block runtime is not installed")?;
    if devices.len() != 2 {
        return Err("two isolated NVMe devices are required".into());
    }
    let mut candidates = devices.iter().filter(|device| {
        let info = device.device_info();
        info.num_blocks.checked_mul(info.logical_block_size as u64) == Some(DISK_BYTES)
    });
    let device = candidates.next().ok_or("128 MiB data device is absent")?;
    if candidates.next().is_some() {
        return Err("data device is not unique".into());
    }
    let info = device.device_info();
    if info.logical_block_size != 512 || info.read_only {
        return Err("unexpected data geometry".into());
    }
    let whole = device
        .describe_volume(BlockRegion::from_num_blocks(info.num_blocks))
        .map_err(message)?;
    let descriptor = whole
        .subregion(BlockRegion {
            start_lba: START_LBA,
            end_lba: START_LBA + (ACTIVE_BYTES / 512) as u64,
        })
        .map_err(message)?;
    let mut identity = device
        .open_volume(&whole, VolumeAccess::ReadOnly)
        .map_err(message)?;
    let mut header = [0u8; 512];
    identity.read_block(0, &mut header).map_err(message)?;
    if !header.starts_with(HEADER) {
        return Err("data identity mismatch before any writes".into());
    }
    if !matches!(
        device.open_async_volume(&descriptor, VolumeAccess::ReadWrite),
        Err(BlockError::ResourceBusy)
    ) {
        return Err("buffered owner was not excluded".into());
    }
    drop(identity);

    let readonly = device
        .open_async_volume(&descriptor, VolumeAccess::ReadOnly)
        .map_err(message)?;
    let before_rejection = device.io_stats();
    let protected = [0u8; 512];
    let result = block_on(readonly.submit_batch(&[BatchIo::Write {
        lba: START_LBA,
        data: &protected,
    }]));
    if !matches!(result, Err(BlockError::Unsupported)) {
        return Err("read-only authority was bypassed".into());
    }
    drop(readonly);
    let volume = device
        .open_async_volume(&descriptor, VolumeAccess::ReadWrite)
        .map_err(message)?;
    if !matches!(
        device.open_volume(&whole, VolumeAccess::ReadOnly),
        Err(BlockError::ResourceBusy)
    ) {
        return Err("asynchronous owner did not exclude cached consumers".into());
    }
    let invalid = [
        vec![],
        vec![BatchIo::Read {
            lba: 0,
            block_count: 1,
        }],
        vec![BatchIo::Read {
            lba: u64::MAX,
            block_count: 2,
        }],
        vec![BatchIo::Read {
            lba: START_LBA,
            block_count: 0,
        }],
        vec![BatchIo::Write {
            lba: START_LBA,
            data: &[0u8; 513],
        }],
        vec![
            BatchIo::Read {
                lba: START_LBA,
                block_count: 1
            };
            33
        ],
        vec![
            BatchIo::Read {
                lba: START_LBA,
                block_count: 1,
            },
            BatchIo::Read {
                lba: descriptor.region().end_lba,
                block_count: 1,
            },
        ],
    ];
    for plan in &invalid {
        if !matches!(
            block_on(volume.submit_batch(plan)),
            Err(BlockError::InvalidRequest)
        ) {
            return Err("invalid plan was not rejected before submission".into());
        }
    }
    let after_rejection = device.io_stats();
    if before_rejection.reads != after_rejection.reads
        || before_rejection.writes != after_rejection.writes
        || after_rejection.inflight != 0
    {
        return Err("rejected operations reached the device".into());
    }
    println!(
        "S2_AUTH readonly=1 invalid_plans={} cached_owner=1 direct_owner=1 rejected_device_io=0",
        invalid.len()
    );
    println!(
        "S2_CONFIG device={} role=isolated-data block_size=512 disk_bytes={} io_bytes={} \
         active_bytes={} start_lba={} batch={} mode=async-batch axtest={}",
        device.name(),
        DISK_BYTES,
        IO_BYTES,
        ACTIVE_BYTES,
        START_LBA,
        BATCH,
        u8::from(cfg!(axtest))
    );

    let progress = Arc::new(Progress::default());
    let owner = current_thread_handle().map_err(message)?;
    let executor = LocalExecutor::new(owner.wake_handle()).map_err(message)?;
    let owner_id = executor.owner_thread().as_u64();
    executor.spawn(Compute(progress.clone()));
    let wait = WaitQueue::new();
    let before = device.io_stats();
    let batch_before = block_batch_stats();
    let result = executor.run(
        async {
            let result = exercise(&volume, &progress).await;
            finish_compute(&progress).await;
            result
        },
        |condition| {
            wait.wait_until(|| condition.should_abort());
        },
    );
    result?;
    let after = device.io_stats();
    let batch_after = block_batch_stats();
    let reads = after.reads - before.reads;
    let writes = after.writes - before.writes;
    let read_sectors = after.sectors_read - before.sectors_read;
    let write_sectors = after.sectors_written - before.sectors_written;
    let submitted = batch_after.submitted_requests - batch_before.submitted_requests;
    let completed = batch_after.completed_requests - batch_before.completed_requests;
    let calls = ACTIVE_BYTES / IO_BYTES;
    if reads != calls as u64
        || writes != calls as u64
        || read_sectors != (ACTIVE_BYTES / 512) as u64
        || write_sectors != (ACTIVE_BYTES / 512) as u64
        || submitted != completed
        || completed < 2 * calls as u64
        || after.failed_requests != before.failed_requests
        || batch_after.failed_requests != batch_before.failed_requests
        || after.inflight != 0
    {
        return Err("runtime accounting does not cover complete successful I/O".into());
    }
    let compute_owner = progress.compute_owner.load(Ordering::Relaxed);
    let pending = progress.pending.load(Ordering::Relaxed);
    let pending_chunks = progress.chunks_while_pending.load(Ordering::Relaxed);
    let wakes = progress.wakes.load(Ordering::Relaxed);
    if compute_owner != owner_id
        || pending == 0
        || pending_chunks == 0
        || wakes == 0
        || !progress.compute_done.load(Ordering::Acquire)
    {
        return Err("same-executor progress during actual I/O Pending was not demonstrated".into());
    }
    println!(
        "S2_PROGRESS executor_owner={} compute_owner={} io_owner={} polls={} pending={} wakes={} \
         compute_chunks={} pending_chunks={} checksum={} compute_done=1",
        owner_id,
        compute_owner,
        owner.wake_handle().thread_id().as_u64(),
        progress.polls.load(Ordering::Relaxed),
        pending,
        wakes,
        progress.chunks.load(Ordering::Relaxed),
        pending_chunks,
        progress.checksum.load(Ordering::Relaxed)
    );
    println!(
        "S2_RUNTIME reads={} writes={} read_sectors={} write_sectors={} submitted={} completed={} \
         failed=0 inflight=0",
        reads, writes, read_sectors, write_sectors, submitted, completed
    );
    println!(
        "S2_DATA verified_bytes={} ordered_results={} errors=0",
        ACTIVE_BYTES,
        2 * calls
    );
    Ok(())
}

async fn exercise(volume: &AsyncVolume, progress: &Arc<Progress>) -> Result<(), String> {
    let batches = ACTIVE_BYTES / IO_BYTES / BATCH;
    let mut buffers: Vec<Vec<u8>> = (0..BATCH).map(|_| vec![0u8; IO_BYTES]).collect();
    let mut verification = vec![0u8; IO_BYTES];
    let write_started = Instant::now();
    for batch in 0..batches {
        for (index, buffer) in buffers.iter_mut().enumerate() {
            fill_pattern(buffer, lba(batch, index) * 512);
        }
        let plan: Vec<_> = buffers
            .iter()
            .enumerate()
            .map(|(index, buffer)| BatchIo::Write {
                lba: lba(batch, index),
                data: buffer,
            })
            .collect();
        let group = observe(volume.submit_batch(&plan), progress)
            .await
            .map_err(message)?;
        if group.len() != BATCH {
            return Err("software batch membership changed".into());
        }
        let results = observe(group.recv_async(), progress)
            .await
            .map_err(message)?;
        verify_results(results, batch, &mut verification)?;
    }
    observe(volume.flush(), progress).await.map_err(message)?;
    println!(
        "S2_IO phase=write batches={} calls={} bytes={} wall_ns={}",
        batches,
        batches * BATCH,
        ACTIVE_BYTES,
        write_started.elapsed().as_nanos()
    );
    let read_started = Instant::now();
    for batch in 0..batches {
        let plan: Vec<_> = (0..BATCH)
            .map(|index| BatchIo::Read {
                lba: lba(batch, index),
                block_count: (IO_BYTES / 512) as u32,
            })
            .collect();
        let group = observe(volume.submit_batch(&plan), progress)
            .await
            .map_err(message)?;
        if group.len() != BATCH {
            return Err("software batch membership changed".into());
        }
        let results = observe(group.recv_async(), progress)
            .await
            .map_err(message)?;
        verify_results(results, batch, &mut verification)?;
    }
    println!(
        "S2_IO phase=read batches={} calls={} bytes={} wall_ns={}",
        batches,
        batches * BATCH,
        ACTIVE_BYTES,
        read_started.elapsed().as_nanos()
    );
    Ok(())
}

fn lba(batch: usize, index: usize) -> u64 {
    START_LBA + ((batch * BATCH + ORDER[index]) * IO_BYTES / 512) as u64
}

fn verify_results(
    results: Vec<CompletedRequest>,
    batch: usize,
    actual: &mut [u8],
) -> Result<(), String> {
    if results.len() != BATCH {
        return Err("completion count differs from plan".into());
    }
    for (index, result) in results.into_iter().enumerate() {
        result.result.map_err(message)?;
        let buffer = result
            .data
            .ok_or("completed data request lost its DMA buffer")?;
        if buffer.len().get() != IO_BYTES {
            return Err("completed length differs from plan".into());
        }
        buffer.copy_to_slice_cpu(actual);
        let offset = lba(batch, index) * 512;
        for (word, bytes) in actual.as_chunks::<8>().0.iter().enumerate() {
            if *bytes != (SEED ^ (offset / 8 + word as u64)).to_le_bytes() {
                return Err(format!(
                    "completion index/LBA/content mismatch at {}",
                    offset + word as u64 * 8
                ));
            }
        }
    }
    Ok(())
}

fn fill_pattern(buffer: &mut [u8], offset: u64) {
    for (index, word) in buffer.as_chunks_mut::<8>().0.iter_mut().enumerate() {
        word.copy_from_slice(&(SEED ^ (offset / 8 + index as u64)).to_le_bytes());
    }
}

fn message(error: impl core::fmt::Display) -> String {
    error.to_string()
}

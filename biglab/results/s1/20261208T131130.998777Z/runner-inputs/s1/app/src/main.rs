//! S1 measurement application. The existing block runtime remains unchanged.

use std::time::Instant;

use ax_block::{
    BlockDevice, BlockRegion, VolumeAccess,
    block::runtime::{BlockRuntime, block_batch_stats},
};
#[cfg(feature = "arceos")]
use ax_std as _;

const DISK_BYTES: u64 = 128 * 1024 * 1024;
const IO_BYTES: usize = 64 * 1024;
const ACTIVE_BYTES: usize = 16 * 1024 * 1024;
const START_LBA: u64 = 128;
const SEED: u64 = 0x5331_494f_5f32_3032;
const HEADER: &[u8] = b"ARCEOS_S1_DATA_DISK_V1\n";

fn main() {
    if let Err(error) = run() {
        panic!("S1_FAIL {error}");
    }
    println!("S1_PASS");
}

fn run() -> Result<(), String> {
    let devices = BlockRuntime::installed_devices().ok_or("block runtime is not installed")?;
    if devices.len() != 2 {
        return Err(format!("expected two isolated NVMe disks, got {}", devices.len()));
    }
    // Driver names are "nvme" for both controllers; Linux-style root names
    // are assigned separately by filesystem discovery. Select the unique
    // data-disk geometry, then check its identity before issuing any writes.
    let mut data_devices = devices.iter().filter(|device| {
        let info = device.device_info();
        info.num_blocks.checked_mul(info.logical_block_size as u64) == Some(DISK_BYTES)
    });
    let device = data_devices.next().ok_or("dedicated 128 MiB data disk was not registered")?;
    if data_devices.next().is_some() {
        return Err("data-disk geometry is not unique".into());
    }
    let geometry = device.device_info();
    let block_size = geometry.logical_block_size;
    if block_size != 512
        || geometry.num_blocks.checked_mul(block_size as u64) != Some(DISK_BYTES)
        || geometry.read_only
    {
        return Err("unexpected data-disk geometry or write protection".into());
    }
    let descriptor = device
        .describe_volume(BlockRegion::from_num_blocks(geometry.num_blocks))
        .map_err(|error| format!("describe data volume: {error}"))?;
    let mut volume = device
        .open_volume(&descriptor, VolumeAccess::ReadWrite)
        .map_err(|error| format!("open data volume: {error}"))?;
    let mut header = vec![0; block_size];
    volume
        .read_block(0, &mut header)
        .map_err(|error| format!("read data-disk identity: {error}"))?;
    if !header.starts_with(HEADER) {
        return Err("data-disk identity mismatch; no writes attempted".into());
    }
    let last_lba = START_LBA + (ACTIVE_BYTES / block_size) as u64;
    if last_lba > geometry.num_blocks {
        return Err("test extent exceeds the data disk".into());
    }
    println!(
        "S1_CONFIG device={} role=isolated-data block_size={} disk_bytes={} io_bytes={} active_bytes={} start_lba={} window=2 mode=original-sync",
        device.name(), block_size, DISK_BYTES, IO_BYTES, ACTIVE_BYTES, START_LBA
    );
    println!("S1_PATH VolumeLease NativeHandleBlockDevice ax-block Hctx NVMe IRQ");

    let mut buffer = vec![0; IO_BYTES];
    let calls = ACTIVE_BYTES / IO_BYTES;
    let blocks_per_call = (IO_BYTES / block_size) as u64;
    let mut latencies = Vec::with_capacity(calls);
    let before = device.io_stats();
    let batch_before = block_batch_stats();
    let mut sampled_heap_max = ax_alloc::global_allocator().used_bytes();
    let mut sampled_pages_max = ax_alloc::global_allocator().used_pages();

    let write_wall = Instant::now();
    for index in 0..calls {
        let lba = START_LBA + index as u64 * blocks_per_call;
        fill_pattern(&mut buffer, lba * block_size as u64);
        let started = Instant::now();
        volume
            .write_block(lba, &buffer)
            .map_err(|error| format!("write LBA {lba}: {error}"))?;
        latencies.push(started.elapsed().as_nanos());
        sample_memory(&mut sampled_heap_max, &mut sampled_pages_max);
    }
    volume.flush().map_err(|error| format!("flush: {error}"))?;
    report_io("write", &mut latencies, write_wall.elapsed().as_nanos());

    // Multi-folio requests use the existing device-direct branch. Device
    // sector deltas below independently reject a cache-only measurement.
    latencies.clear();
    let read_wall = Instant::now();
    for index in 0..calls {
        let lba = START_LBA + index as u64 * blocks_per_call;
        buffer.fill(0);
        let started = Instant::now();
        volume
            .read_block(lba, &mut buffer)
            .map_err(|error| format!("read LBA {lba}: {error}"))?;
        latencies.push(started.elapsed().as_nanos());
        verify_pattern(&buffer, lba * block_size as u64)?;
        sample_memory(&mut sampled_heap_max, &mut sampled_pages_max);
    }
    report_io("read", &mut latencies, read_wall.elapsed().as_nanos());

    let after = device.io_stats();
    let batch_after = block_batch_stats();
    let reads = after.reads.checked_sub(before.reads).ok_or("read counter regressed")?;
    let writes = after.writes.checked_sub(before.writes).ok_or("write counter regressed")?;
    let read_sectors = after.sectors_read.checked_sub(before.sectors_read).ok_or("read sectors regressed")?;
    let write_sectors = after.sectors_written.checked_sub(before.sectors_written).ok_or("write sectors regressed")?;
    let submitted = batch_after.submitted_requests.checked_sub(batch_before.submitted_requests).ok_or("submission counter regressed")?;
    let completed = batch_after.completed_requests.checked_sub(batch_before.completed_requests).ok_or("completion counter regressed")?;
    if reads < calls as u64
        || writes < calls as u64
        || read_sectors < (ACTIVE_BYTES / 512) as u64
        || write_sectors < (ACTIVE_BYTES / 512) as u64
        || after.failed_requests != before.failed_requests
        || batch_after.failed_requests != batch_before.failed_requests
        || batch_after.commit_failures != batch_before.commit_failures
        || after.inflight != 0
        || submitted != completed
    {
        return Err("device/runtime accounting does not prove complete successful I/O".into());
    }
    println!(
        "S1_RUNTIME reads={} writes={} read_sectors={} write_sectors={} submitted={} completed={} failed=0 inflight=0",
        reads, writes, read_sectors, write_sectors, submitted, completed
    );
    println!(
        "S1_MEMORY sampled_heap_max={} sampled_used_pages_max={} heap_after={} used_pages_after={}",
        sampled_heap_max, sampled_pages_max,
        ax_alloc::global_allocator().used_bytes(),
        ax_alloc::global_allocator().used_pages()
    );
    println!("S1_DATA verified_bytes={} errors=0", ACTIVE_BYTES);
    Ok(())
}

fn fill_pattern(buffer: &mut [u8], byte_offset: u64) {
    for (index, word) in buffer.as_chunks_mut::<8>().0.iter_mut().enumerate() {
        let expected = SEED ^ (byte_offset / 8 + index as u64);
        word.copy_from_slice(&expected.to_le_bytes());
    }
}

fn verify_pattern(buffer: &[u8], byte_offset: u64) -> Result<(), String> {
    for (index, word) in buffer.as_chunks::<8>().0.iter().enumerate() {
        let expected = (SEED ^ (byte_offset / 8 + index as u64)).to_le_bytes();
        if *word != expected {
            return Err(format!("data mismatch at byte {}", byte_offset + index as u64 * 8));
        }
    }
    Ok(())
}

fn sample_memory(heap_max: &mut usize, pages_max: &mut usize) {
    *heap_max = (*heap_max).max(ax_alloc::global_allocator().used_bytes());
    *pages_max = (*pages_max).max(ax_alloc::global_allocator().used_pages());
}

fn report_io(phase: &str, latencies: &mut [u128], wall_ns: u128) {
    let io_sum_ns: u128 = latencies.iter().sum();
    latencies.sort_unstable();
    let count = latencies.len();
    let p50 = latencies[(count * 50).div_ceil(100) - 1];
    let p99 = latencies[(count * 99).div_ceil(100) - 1];
    println!(
        "S1_IO phase={} calls={} bytes={} io_sum_ns={} wall_ns={} p50_ns={} p99_ns={}",
        phase, count, ACTIVE_BYTES, io_sum_ns, wall_ns, p50, p99
    );
}

//! Feedback evaluation on the unchanged S3 owned-DMA endpoint.
mod progress;
mod workload;

use std::{
    fmt::Write,
    sync::Arc,
    time::{Duration, Instant},
};

use ax_block::{
    BlockDevice, BlockRegion, DeviceRef, VolumeAccess, VolumeDescriptor,
    async_io::{AsyncVolume, BatchIo, CompletedRequest, QuotaConfig},
    block::runtime::BlockRuntime,
};
#[cfg(feature = "arceos")]
use ax_std as _;
use ax_std::os::arceos::task::executor::block_on;
use s4_bench_metrics::Histogram;
use s5_window_control::Config;

const HEADER: &[u8] = b"ARCEOS_S5_DATA_DISK_V1\n";
const START_LBA: u64 = 128;
const DATA_SEED: u64 = 0x5334_494f_5f32_3032;
const QUOTA: usize = 32768;

#[derive(Clone)]
struct RunConfig {
    stage: usize,
    repetition: usize,
    seed: u64,
    config: Config,
    digest: String,
}

fn main() {
    if let Err(error) = run() {
        panic!("S5_FAIL {error}");
    }
    println!("S5_PASS");
}

fn run() -> Result<(), String> {
    let devices = BlockRuntime::installed_devices().ok_or("block runtime missing")?;
    if devices.len() != 2 {
        return Err("two isolated devices required".into());
    }
    let mut choices = devices
        .iter()
        .filter(|d| d.device_info().num_blocks * 512 == 128 * 1024 * 1024);
    let device = choices.next().ok_or("S5 data device missing")?;
    if choices.next().is_some() || device.device_info().logical_block_size != 512 {
        return Err("ambiguous device geometry".into());
    }
    let descriptor = device
        .describe_volume(BlockRegion::from_num_blocks(
            device.device_info().num_blocks,
        ))
        .map_err(message)?;
    let mut identity = device
        .open_volume(&descriptor, VolumeAccess::ReadOnly)
        .map_err(message)?;
    let mut bytes = [0u8; 512];
    identity.read_block(0, &mut bytes).map_err(message)?;
    drop(identity);
    if !bytes.starts_with(HEADER) {
        return Err("S5 identity mismatch".into());
    }
    let record = std::str::from_utf8(&bytes[HEADER.len()..])
        .map_err(message)?
        .trim_matches(char::from(0));
    let fields: Vec<&str> = record.split_whitespace().collect();
    if fields.len() != 9 {
        return Err("S5 runtime configuration shape".into());
    }
    let number = |i: usize| fields[i].parse::<u64>().map_err(message);
    let run = RunConfig {
        stage: number(0)? as usize,
        repetition: number(1)? as usize,
        seed: number(2)?,
        config: Config {
            period_ns: number(3)?,
            min_samples: number(4)?,
            latency_goal_ns: number(5)?,
            peer_gap_goal_ns: number(6)?,
            minimum_gain_permille: number(7)?,
        },
        digest: fields[8].into(),
    };
    if !run.config.valid()
        || run.stage > 2
        || !(1..=5).contains(&run.repetition)
        || run.digest.len() != 64
    {
        return Err("invalid S5 run configuration".into());
    }
    println!(
        "S5_CONFIG {{\"schema\":1,\"stage\":{},\"repetition\":{},\"seed\":{},\"period_ns\":{},\"\
         min_samples\":{},\"latency_goal_ns\":{},\"peer_gap_goal_ns\":{},\"minimum_gain_permille\"\
         :{},\"digest\":\"{}\",\"axtest\":{}}}",
        run.stage,
        run.repetition,
        run.seed,
        run.config.period_ns,
        run.config.min_samples,
        run.config.latency_goal_ns,
        run.config.peer_gap_goal_ns,
        run.config.minimum_gain_permille,
        run.digest,
        u8::from(cfg!(axtest))
    );
    if run.stage == 0 {
        shrink_probe(device, &descriptor)?;
    }
    let modes: Vec<usize> = if run.stage == 0 {
        vec![11]
    } else if run.stage == 1 {
        vec![1, 2, 4, 8]
    } else {
        vec![1, 2, 4, 8, 10, 11]
    };
    for offset in 0..modes.len() {
        let mode = modes[(offset + run.repetition) % modes.len()];
        workload::sequence(device, &descriptor, &run, mode)?;
    }
    Ok(())
}

fn open(
    device: &Arc<DeviceRef>,
    descriptor: &VolumeDescriptor,
    window: usize,
) -> Result<AsyncVolume, String> {
    let volume = device
        .open_async_volume_with_quota(
            descriptor,
            VolumeAccess::ReadOnly,
            QuotaConfig {
                dma_bytes: QUOTA,
                requests: 64,
                waiters: 64,
            },
        )
        .map_err(message)?;
    volume.set_window(window).map_err(message)?;
    Ok(volume)
}

fn retire(volume: &AsyncVolume, expected: usize) -> Result<(), String> {
    let start = Instant::now();
    loop {
        let q = volume.quota_snapshot();
        if q.closed || q.quarantined_bytes != 0 {
            return Err("unexpected isolation/closure".into());
        }
        if q.dma_bytes == expected
            && q.requests == expected / 4096
            && q.batches == expected / 4096
            && q.waiters == 0
        {
            return Ok(());
        }
        if start.elapsed() > Duration::from_secs(5) {
            return Err(format!("S5 resource retirement timeout: {q:?}"));
        }
        std::thread::yield_now();
    }
}

fn read_owned(volume: &AsyncVolume, lba: u64) -> Result<Vec<CompletedRequest>, String> {
    let result = block_on(volume.submit_batch(&[BatchIo::Read {
        lba,
        block_count: 8,
    }]))
    .map_err(message)?
    .recv()
    .map_err(message)?;
    if result.len() != 1 {
        return Err("S5 completion count".into());
    }
    let mut buffer = [0u8; 4096];
    for request in &result {
        if let Err(error) = &request.result {
            return Err(message(error));
        }
        let data = request.data.as_ref().ok_or("S5 missing DMA")?;
        data.copy_to_slice_cpu(&mut buffer);
        verify(&buffer, lba)?;
    }
    Ok(result)
}

fn pressure(volume: &AsyncVolume) -> Result<Vec<CompletedRequest>, String> {
    let actor = volume.producer(8).map_err(message)?;
    let mut held = Vec::new();
    for index in 0..6 {
        held.extend(read_owned(&actor, START_LBA + index * 8)?);
    }
    let q = volume.quota_snapshot();
    if q.dma_bytes != 24576 || q.requests != 6 {
        return Err("S5 retained pressure accounting".into());
    }
    Ok(held)
}

fn shrink_probe(device: &Arc<DeviceRef>, descriptor: &VolumeDescriptor) -> Result<(), String> {
    use std::{
        future::Future,
        pin::pin,
        task::{Context, Poll, Waker},
    };
    let volume = open(device, descriptor, 8)?;
    let mut held = Vec::new();
    for index in 0..4 {
        held.extend(read_owned(&volume, START_LBA + index * 8)?);
    }
    let before = volume.quota_snapshot();
    // S5_SHRINK_MUTATION_POINT
    volume.set_window(1).map_err(message)?;
    let after = volume.quota_snapshot();
    if before.dma_bytes != 16384
        || after.dma_bytes != before.dma_bytes
        || before.batches != 4
        || after.batches != 4
    {
        return Err("shrink released live backing".into());
    }
    let plan = [BatchIo::Read {
        lba: START_LBA + 32,
        block_count: 8,
    }];
    let mut future = pin!(volume.submit_batch(&plan));
    if !matches!(
        future
            .as_mut()
            .poll(&mut Context::from_waker(Waker::noop())),
        Poll::Pending
    ) {
        return Err("S5_SHRINK_MUTANT new admission bypassed shrunk window".into());
    }
    let blocked = volume.quota_snapshot();
    if blocked.dma_bytes != before.dma_bytes
        || blocked.admitted_batches != before.admitted_batches
        || blocked.waiters != 1
    {
        return Err("S5_SHRINK_MUTANT quota admission did not remain blocked".into());
    }
    drop(held);
    let results = block_on(future).map_err(message)?.recv().map_err(message)?;
    let mut buffer = [0u8; 4096];
    for result in results {
        result.result.map_err(message)?;
        result
            .data
            .ok_or("shrink DMA missing")?
            .copy_to_slice_cpu(&mut buffer);
    }
    verify(&buffer, START_LBA + 32)?;
    retire(&volume, 0)?;
    println!(
        "S5_SHRINK held_before=16384 held_after=16384 batches_before=4 batches_after=4 pending=1 \
         final_bytes=0 final_requests=0"
    );
    Ok(())
}

fn histogram_json(value: &Histogram) -> String {
    let (count, sum, max) = value.totals();
    let percentile = |p| {
        value
            .percentile(p)
            .map_or_else(|| "null".into(), |v| v.to_string())
    };
    let mut text = format!(
        "{{\"count\":{count},\"sum\":{sum},\"max\":{max},\"p50\":{},\"p95\":{},\"p99\":{},\"bins\"\
         :[",
        percentile(50),
        percentile(95),
        percentile(99)
    );
    for (n, (i, c)) in value.occupied().enumerate() {
        if n != 0 {
            text.push(',');
        }
        write!(text, "[{i},{c}]").expect("String writes cannot fail");
    }
    text.push_str("]}");
    text
}

fn lba(seed: u64, index: usize) -> u64 {
    let mut x = seed.wrapping_add(index as u64);
    x = (x ^ (x >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    START_LBA + ((x ^ (x >> 31)) % 4096) * 8
}
fn verify(buffer: &[u8], lba: u64) -> Result<(), String> {
    for (index, word) in buffer.as_chunks::<8>().0.iter().enumerate() {
        if *word != (DATA_SEED ^ (lba * 64 + index as u64)).to_le_bytes() {
            return Err(format!("S5 bad data LBA {lba}"));
        }
    }
    Ok(())
}
fn nanos(value: Duration) -> u64 {
    value.as_nanos().try_into().expect("bounded S5 duration")
}
fn message(error: impl core::fmt::Display) -> String {
    error.to_string()
}

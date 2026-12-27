//! Matched-work, read-only window measurements on the S4 isolated NVMe disk.

#[cfg(feature = "bounded")]
mod bounded;
#[cfg(feature = "bounded")]
mod progress;

use std::fmt::Write;
#[cfg(not(feature = "bounded"))]
use std::time::Instant;

use ax_block::{BlockDevice, BlockRegion, VolumeAccess, block::runtime::BlockRuntime};
#[cfg(feature = "arceos")]
use ax_std as _;
use s4_bench_metrics::Histogram;

const RUNNER_SCHEMA: &str = env!(
    "S4_RUNNER_SCHEMA",
    "S4 retirement measurements require the matching schema-2 runner"
);

const DISK_BYTES: u64 = 128 * 1024 * 1024;
const ACTIVE_BYTES: usize = 16 * 1024 * 1024;
const START_LBA: u64 = 128;
const SEED: u64 = 0x5334_494f_5f32_3032;
const HEADER: &[u8] = b"ARCEOS_S4_DATA_DISK_V1\n";

#[derive(Clone, Copy)]
struct Config {
    id: usize,
    bytes: usize,
    window: usize,
    blocking: bool,
    compute: bool,
    quota: usize,
    requests: usize,
}

impl Config {
    fn new(id: usize, requests: usize) -> Self {
        let scenario = id / 5;
        let variant = id % 5;
        Self {
            id,
            bytes: if scenario == 0 { 65_536 } else { 4096 },
            window: [1, 1, 2, 4, 8][variant],
            blocking: variant == 0,
            compute: scenario == 2,
            quota: if scenario == 3 { 8192 } else { 1_048_576 },
            requests,
        }
    }

    fn lba(self, index: usize) -> u64 {
        let slots = ACTIVE_BYTES / self.bytes;
        let slot = if self.id / 5 == 0 {
            index % slots
        } else {
            let mut mixed = (index as u64).wrapping_add(SEED);
            mixed = (mixed ^ (mixed >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
            mixed = (mixed ^ (mixed >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
            ((mixed ^ (mixed >> 31)) % slots as u64) as usize
        };
        START_LBA + (slot * self.bytes / 512) as u64
    }
}

#[derive(Default)]
struct Measurements {
    e2e: Histogram,
    admission: Histogram,
    completion: Histogram,
    heap: usize,
    pages: usize,
    #[cfg(feature = "bounded")]
    error: Option<String>,
}

impl Measurements {
    fn sample(&mut self) {
        self.heap = self.heap.max(ax_alloc::global_allocator().used_bytes());
        self.pages = self.pages.max(ax_alloc::global_allocator().used_pages());
    }
}

fn main() {
    if let Err(error) = run() {
        panic!("S4_FAIL {error}");
    }
    println!("S4_PASS");
}

fn run() -> Result<(), String> {
    if RUNNER_SCHEMA != "2" {
        return Err("unsupported S4 runner schema".into());
    }
    println!("S4_SCHEMA version=2 retirement=1");
    let devices = BlockRuntime::installed_devices().ok_or("block runtime missing")?;
    if devices.len() != 2 {
        return Err("two isolated disks required".into());
    }
    let mut candidates = devices.iter().filter(|d| {
        let g = d.device_info();
        g.num_blocks.checked_mul(g.logical_block_size as u64) == Some(DISK_BYTES)
    });
    let device = candidates.next().ok_or("data disk missing")?;
    if candidates.next().is_some() || device.device_info().logical_block_size != 512 {
        return Err("ambiguous geometry".into());
    }
    let whole = device
        .describe_volume(BlockRegion::from_num_blocks(
            device.device_info().num_blocks,
        ))
        .map_err(message)?;
    let mut identity = device
        .open_volume(&whole, VolumeAccess::ReadOnly)
        .map_err(message)?;
    let mut header = [0u8; 512];
    identity.read_block(0, &mut header).map_err(message)?;
    if !header.starts_with(HEADER) {
        return Err("S4 identity mismatch".into());
    }
    let fields = std::str::from_utf8(&header[HEADER.len()..HEADER.len() + 3]).map_err(message)?;
    let phase = fields.as_bytes()[0] - b'0';
    let repetition = fields.as_bytes()[1] - b'0';
    let backend = fields.as_bytes()[2] - b'0';
    if phase > 2 || !(1..=5).contains(&repetition) || backend != u8::from(cfg!(feature = "bounded"))
    {
        return Err("invalid phase, repetition or backend".into());
    }
    drop(identity);
    #[cfg(feature = "bounded")]
    if phase == 0 {
        bounded::retirement_probe(device, &whole)?;
    }
    let (warm, measured) = [(32, 128), (256, 1024), (1024, 10_240)][phase as usize];
    let ids: Vec<usize> = if !cfg!(feature = "bounded") {
        vec![0]
    } else if phase == 0 {
        vec![6]
    } else if phase == 1 {
        (0..20).collect()
    } else {
        [vec![0, 1], (5..20).collect()].concat()
    };
    println!(
        "S4_CONFIG phase={phase} repetition={repetition} backend={backend} axtest={} warm={warm} \
         measured={measured}",
        u8::from(cfg!(axtest))
    );
    for position in 0..20 {
        let id = (position * 7 + usize::from(repetition) * 3) % 20;
        if !ids.contains(&id) {
            continue;
        }
        for (count, report) in [(warm, false), (measured, true)] {
            let config = Config::new(id, count);
            #[cfg(feature = "bounded")]
            let result = bounded::measure(device, &whole, config)?;
            #[cfg(not(feature = "bounded"))]
            let result = measure_original(device, &whole, config)?;
            if report {
                let quota_limit = if cfg!(feature = "bounded") {
                    config.quota.to_string()
                } else {
                    "null".into()
                };
                println!(
                    "S4_CASE {{\"phase\":{phase},\"repetition\":{repetition},\"backend\":\
                     {backend},\"case\":{id},\"requests\":{count},\"bytes\":{},\"window\":{},\"\
                     quota_limit\":{},\"blocking\":{},\"compute\":{},{} }}",
                    config.bytes,
                    config.window,
                    quota_limit,
                    config.blocking,
                    config.compute,
                    result
                );
            }
        }
    }
    Ok(())
}

#[cfg(not(feature = "bounded"))]
fn measure_original(
    device: &std::sync::Arc<ax_block::DeviceRef>,
    whole: &ax_block::VolumeDescriptor,
    config: Config,
) -> Result<String, String> {
    let mut volume = device
        .open_volume(whole, VolumeAccess::ReadOnly)
        .map_err(message)?;
    let mut buffer = vec![0u8; config.bytes];
    let mut stats = Measurements::default();
    let before = device.io_stats();
    let started = Instant::now();
    for index in 0..config.requests {
        let lba = config.lba(index);
        let t0 = Instant::now();
        volume.read_block(lba, &mut buffer).map_err(message)?;
        stats.e2e.record(nanos(t0.elapsed()));
        verify(&buffer, lba)?;
        stats.sample();
    }
    let wall = nanos(started.elapsed());
    let after = device.io_stats();
    let accounting = validate_counts(config, before, after)?;
    Ok(format!(
        "\"wall_ns\":{wall},\"io_finish_ns\":{wall},\"retirement_ns\":null,\"retirement_yields\":\
         null,\"dma_peak\":null,\"requests_peak\":null,\"waiters_peak\":null,\"quota_end\":null,\"\
         polls\":null,\"wakes\":null,\"sync_waits\":{},\"peer_target\":0,\"peer_chunks\":0,\"\
         peer_during_io\":0,\"peer_checksum\":0,\"peer_max_gap_ns\":0,\"app_threads\":1,\
         {accounting},{}",
        config.requests,
        report_stats(&stats)
    ))
}

fn validate_counts(
    config: Config,
    before: ax_block::BlockIoStats,
    after: ax_block::BlockIoStats,
) -> Result<String, String> {
    if after.reads - before.reads != config.requests as u64
        || after.sectors_read - before.sectors_read != (config.requests * config.bytes / 512) as u64
        || after.writes != before.writes
        || after.failed_requests != before.failed_requests
        || after.inflight != 0
    {
        return Err(format!(
            "device counter mismatch for case {}: {before:?} -> {after:?}",
            config.id
        ));
    }
    Ok(format!(
        "\"device_reads\":{},\"device_read_sectors\":{},\"device_writes\":{},\"device_failures\":\
         {},\"device_inflight_end\":{}",
        after.reads - before.reads,
        after.sectors_read - before.sectors_read,
        after.writes - before.writes,
        after.failed_requests - before.failed_requests,
        after.inflight
    ))
}

fn report_stats(stats: &Measurements) -> String {
    format!(
        "\"e2e\":{},\"admission\":{},\"completion\":{},\"sampled_heap\":{},\"sampled_pages\":{},\"\
         errors\":0,\"failed\":0,\"inflight_end\":0",
        histogram_json(&stats.e2e),
        histogram_json(&stats.admission),
        histogram_json(&stats.completion),
        stats.heap,
        stats.pages
    )
}

fn histogram_json(histogram: &Histogram) -> String {
    let (count, sum, max) = histogram.totals();
    let quantile = |percent| {
        histogram
            .percentile(percent)
            .map_or_else(|| "null".to_string(), |value| value.to_string())
    };
    let mut result = format!(
        "{{\"count\":{count},\"sum\":{sum},\"max\":{max},\"p50\":{},\"p95\":{},\"p99\":{},\"bins\"\
         :[",
        quantile(50),
        quantile(95),
        quantile(99)
    );
    for (position, (index, samples)) in histogram.occupied().enumerate() {
        if position != 0 {
            result.push(',');
        }
        write!(result, "[{index},{samples}]").expect("String formatting cannot fail");
    }
    result.push_str("]}");
    result
}

fn verify(buffer: &[u8], lba: u64) -> Result<(), String> {
    for (index, word) in buffer.as_chunks::<8>().0.iter().enumerate() {
        if *word != (SEED ^ (lba * 64 + index as u64)).to_le_bytes() {
            return Err(format!("data mismatch at LBA {lba}, word {index}"));
        }
    }
    Ok(())
}

fn nanos(duration: std::time::Duration) -> u64 {
    duration
        .as_nanos()
        .try_into()
        .expect("bounded benchmark duration")
}
fn message(error: impl core::fmt::Display) -> String {
    error.to_string()
}

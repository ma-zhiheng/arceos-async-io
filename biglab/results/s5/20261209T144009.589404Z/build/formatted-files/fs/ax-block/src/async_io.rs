//! Capability-scoped asynchronous batches on an exclusively owned raw device.
//!
//! This endpoint deliberately excludes live buffered consumers on the same
//! physical device. It does not provide asynchronous cache coherency.

use alloc::sync::Arc;

pub use rdif_block::CompletedRequest;
use rdif_block::{OwnedRequest, OwnedRequestBatch, RequestFlags, RequestOp};

use crate::{
    BlockError, BlockRegion, BlockResult, DeviceRef, VolumeAccess, VolumeDescriptor,
    access::AccessOwner,
    async_budget::{Budget, Producer},
};
pub use crate::{
    async_budget::{QuotaConfig, QuotaSnapshot},
    block::runtime::CompletionGroup,
};

/// Maximum number of logical requests accepted by this endpoint in one batch.
pub const MAX_BATCH_REQUESTS: usize = 32;
/// Per-batch payload ceiling; this is not a device-wide shared DMA quota.
pub const MAX_BATCH_BYTES: usize = 512 * 1024;
/// Per-request ceiling; hardware limits may impose a smaller limit.
pub const MAX_REQUEST_BYTES: usize = 64 * 1024;

/// A lightweight operation using absolute device logical block addresses.
///
/// Writes borrow CPU bytes only until admission copies them into owned DMA.
/// Flush is a separate endpoint operation. Batch index orders returned results,
/// not device execution: dependent overlapping I/O must use separate batches.
#[derive(Clone, Copy)]
pub enum BatchIo<'a> {
    /// Reads a nonzero number of logical blocks into owned result storage.
    Read { lba: u64, block_count: u32 },
    /// Writes a nonempty, block-aligned CPU slice.
    Write { lba: u64, data: &'a [u8] },
}

/// Cloneable raw-volume authority sharing one whole-device exclusion token.
///
/// Requests remain constrained to the descriptor region and fixed access mode.
/// Accepted I/O retains authority through terminal completion even if all
/// endpoints and receivers are dropped. Poll and drop from task context only.
#[derive(Clone)]
pub struct AsyncVolume {
    device: Arc<DeviceRef>,
    owner: Arc<AccessOwner>,
    region: BlockRegion,
    access: VolumeAccess,
    producer: Arc<Producer>,
}

impl DeviceRef {
    /// Opens an asynchronous raw endpoint with exclusive physical-device use.
    ///
    /// This synchronous constructor performs no device I/O. It rejects stale
    /// or foreign descriptors, writable access to read-only hardware, existing
    /// owners and live cache trees, including failed-writeback retry owners.
    /// Once exclusion is acquired, a second descriptor check closes the race
    /// with partition-layout maintenance. No buffered consumer can be created
    /// until every endpoint and accepted request releases the same token.
    #[cfg(feature = "async-io")]
    pub fn open_async_volume(
        self: &Arc<Self>,
        descriptor: &VolumeDescriptor,
        access: VolumeAccess,
    ) -> BlockResult<AsyncVolume> {
        self.open_async_volume_with_quota(descriptor, access, QuotaConfig::default())
    }

    /// Opens a raw endpoint with a bounded shared page-rounded DMA budget.
    #[cfg(feature = "async-io")]
    pub fn open_async_volume_with_quota(
        self: &Arc<Self>,
        descriptor: &VolumeDescriptor,
        access: VolumeAccess,
        config: QuotaConfig,
    ) -> BlockResult<AsyncVolume> {
        let budget = Budget::new(config)?;
        let producer = budget.producer(4)?;
        let info = self.device_info();
        if info.logical_block_size == 0 {
            return Err(BlockError::InvalidState);
        }
        if info.read_only && access == VolumeAccess::ReadWrite {
            return Err(BlockError::Unsupported);
        }
        let owner = self
            .access_domain()
            .maintain(BlockRegion::from_num_blocks(info.num_blocks))?;
        self.validate_volume_descriptor(descriptor)?;
        #[cfg(feature = "cache")]
        crate::block::cache::ensure_no_live_cache(Arc::as_ptr(self) as usize)?;
        self.async_dma_charge(info.logical_block_size)?;
        self.attach_async_budget(&budget);
        Ok(AsyncVolume {
            device: self.clone(),
            owner,
            region: descriptor.region(),
            access,
            producer,
        })
    }
}

impl AsyncVolume {
    /// Creates a producer sharing the physical quota, up to eight identities.
    /// Cloning an endpoint shares its identity/window instead of multiplying it.
    pub fn producer(&self, window: usize) -> BlockResult<Self> {
        Ok(Self {
            device: self.device.clone(),
            owner: self.owner.clone(),
            region: self.region,
            access: self.access,
            producer: self.producer.budget().producer(window)?,
        })
    }

    /// Accepts W=1,2,4,8. Lowering W never revokes already owned backing.
    /// A slot spans reservation through the last DMA/result/cell release.
    pub fn set_window(&self, window: usize) -> BlockResult<()> {
        self.producer.set_window(window)
    }

    pub fn quota_snapshot(&self) -> QuotaSnapshot {
        self.producer.budget().snapshot()
    }

    /// Stops new reservations and wakes quota waiters. Already accepted I/O
    /// still retires through the native runtime. This does not stop hardware.
    pub fn close(&self) {
        self.producer.budget().close();
    }

    /// Returns the immutable absolute region granted by this endpoint.
    pub fn region(&self) -> BlockRegion {
        self.region
    }

    /// Validates and asynchronously admits a whole bounded software batch.
    ///
    /// Every plan entry is checked before DMA preparation or device enqueue.
    /// A permanent size/geometry violation returns `InvalidRequest` rather than
    /// waiting forever. Device admission and channel-space waits suspend the
    /// Future; they never call the synchronous block facade. Shared quota and
    /// producer window admission happen before any payload DMA is allocated.
    /// On an admission error no member was accepted. After success, use the
    /// returned group's `recv_async` and inspect each member's device result.
    pub async fn submit_batch(&self, plan: &[BatchIo<'_>]) -> BlockResult<CompletionGroup> {
        if plan.is_empty() || plan.len() > MAX_BATCH_REQUESTS {
            return Err(BlockError::InvalidRequest);
        }
        self.device.check_async_batch_shape(plan.len())?;
        let block_size = self.device.device_info().logical_block_size;
        let mut total_bytes = 0usize;
        let mut charged_bytes = 0usize;
        for operation in plan {
            let (op, lba, blocks, _) = operation.parts(block_size)?;
            let bytes = usize::try_from(blocks)
                .ok()
                .and_then(|count| count.checked_mul(block_size))
                .ok_or(BlockError::InvalidRequest)?;
            total_bytes = total_bytes
                .checked_add(bytes)
                .ok_or(BlockError::InvalidRequest)?;
            if bytes > MAX_REQUEST_BYTES || total_bytes > MAX_BATCH_BYTES {
                return Err(BlockError::InvalidRequest);
            }
            charged_bytes = charged_bytes
                .checked_add(self.device.async_dma_charge(bytes)?)
                .ok_or(BlockError::InvalidRequest)?;
            let end_lba = lba
                .checked_add(u64::from(blocks))
                .ok_or(BlockError::InvalidRequest)?;
            if lba < self.region.start_lba || end_lba > self.region.end_lba {
                return Err(BlockError::InvalidRequest);
            }
            if op == RequestOp::Write && self.access == VolumeAccess::ReadOnly {
                return Err(BlockError::Unsupported);
            }
        }

        let lease = self.producer.reserve(charged_bytes, plan.len()).await?;
        let mut requests = OwnedRequestBatch::with_capacity(plan.len());
        for operation in plan {
            let (op, lba, blocks, source) = operation.parts(block_size)?;
            let mut request = self.device.prepare_data_request(op, lba, blocks, source)?;
            request
                .data
                .as_mut()
                .ok_or(BlockError::InvalidState)?
                .retain(lease.clone());
            requests.push_back(request);
        }
        self.device
            .submit_batch_owned_async_budgeted(requests, Some(self.owner.clone()), Some(lease))
            .await
            .map_err(|error| BlockError::from(error.error))
    }

    /// Orders a standalone device flush after previously accepted data I/O.
    ///
    /// Waiting for the gate and completion is asynchronous. Cancellation before
    /// enqueue releases the gate; cancellation after enqueue leaves retirement
    /// to the runtime. This is not a physical-power-loss durability guarantee.
    pub async fn flush(&self) -> BlockResult<()> {
        let lease = self.producer.reserve(0, 1).await?;
        let request = OwnedRequest {
            op: RequestOp::Flush,
            lba: 0,
            block_count: 0,
            data: None,
            flags: RequestFlags::NONE,
        };
        let group = self
            .device
            .submit_batch_owned_async_budgeted(
                OwnedRequestBatch::from_iter([request]),
                Some(self.owner.clone()),
                Some(lease),
            )
            .await
            .map_err(|error| BlockError::from(error.error))?;
        let mut completed = group.recv_async().await.map_err(BlockError::from)?;
        let result = completed.pop().ok_or(BlockError::InvalidState)?;
        result.result.map_err(BlockError::from)
    }
}

impl<'a> BatchIo<'a> {
    fn parts(self, block_size: usize) -> BlockResult<(RequestOp, u64, u32, Option<&'a [u8]>)> {
        if block_size == 0 {
            return Err(BlockError::InvalidState);
        }
        match self {
            Self::Read { lba, block_count } if block_count != 0 => {
                Ok((RequestOp::Read, lba, block_count, None))
            }
            Self::Write { lba, data }
                if !data.is_empty() && data.len().is_multiple_of(block_size) =>
            {
                let blocks = u32::try_from(data.len() / block_size)
                    .map_err(|_| BlockError::InvalidRequest)?;
                Ok((RequestOp::Write, lba, blocks, Some(data)))
            }
            _ => Err(BlockError::InvalidRequest),
        }
    }
}

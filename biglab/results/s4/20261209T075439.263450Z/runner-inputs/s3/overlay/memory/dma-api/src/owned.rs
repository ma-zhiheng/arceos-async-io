use alloc::sync::Arc;
use core::{mem::ManuallyDrop, num::NonZeroUsize, ptr::NonNull};

/// Allocation-scoped resource accounting retained through every ownership phase.
///
/// Callbacks must be idempotent, nonblocking and allocation-free. They run from
/// the buffer owner's retirement context, never permit hardware memory reuse,
/// and must not panic. Quarantine keeps this object alive with the backing.
pub trait DmaRetention: Send + Sync {
    fn quarantined(&self);
}

use crate::{
    ContiguousArray, DeviceDma, DmaAddr, DmaCoherency, DmaDirection, DmaDomainId, DmaError,
};

/// One device-visible DMA segment owned by a prepared request.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DmaSegment {
    pub addr: DmaAddr,
    pub len: NonZeroUsize,
}

impl DmaSegment {
    pub const fn new(addr: DmaAddr, len: NonZeroUsize) -> Self {
        Self { addr, len }
    }
}

/// CPU-owned contiguous DMA buffer that can be prepared for one async request.
pub struct CpuDmaBuffer {
    backing: ContiguousArray<u8>,
    direction: DmaDirection,
    domain: DmaDomainId,
}

impl CpuDmaBuffer {
    /// Attaches one allocation-scoped lease before hardware ownership begins.
    /// The lease survives conversion back to CPU ownership as well.
    pub fn retain(&mut self, retention: Arc<dyn DmaRetention>) {
        self.backing.retain(retention);
    }

    pub fn new_zero(
        device: &DeviceDma,
        len: NonZeroUsize,
        align: usize,
        direction: DmaDirection,
    ) -> Result<Self, DmaError> {
        let backing =
            device.contiguous_array_zero_with_align(len.get(), align.max(1), direction)?;
        Ok(Self::from_contiguous(backing))
    }

    pub fn from_contiguous(backing: ContiguousArray<u8>) -> Self {
        assert!(
            !backing.is_empty(),
            "CpuDmaBuffer backing must be non-empty"
        );
        let direction = backing.direction();
        let domain = backing.domain_id();
        Self {
            backing,
            direction,
            domain,
        }
    }

    pub fn len(&self) -> NonZeroUsize {
        NonZeroUsize::new(self.backing.bytes_len())
            .expect("CpuDmaBuffer never owns zero-sized backing")
    }

    pub fn is_empty(&self) -> bool {
        false
    }

    pub const fn direction(&self) -> DmaDirection {
        self.direction
    }

    pub const fn domain_id(&self) -> DmaDomainId {
        self.domain
    }

    pub fn coherency(&self) -> DmaCoherency {
        self.backing.coherency()
    }

    pub fn cpu_ptr(&self) -> NonNull<u8> {
        self.backing.as_ptr()
    }

    pub fn dma_addr(&self) -> DmaAddr {
        self.backing.dma_addr()
    }

    pub fn segment(&self) -> DmaSegment {
        DmaSegment::new(self.dma_addr(), self.len())
    }

    pub fn as_slice_cpu(&self) -> &[u8] {
        self.backing.as_slice_cpu()
    }

    /// # Safety
    ///
    /// The caller must ensure no device can access this buffer while the
    /// returned mutable CPU slice is used.
    pub unsafe fn as_mut_slice_cpu(&mut self) -> &mut [u8] {
        unsafe { self.backing.as_mut_slice_cpu() }
    }

    pub fn copy_from_slice_cpu(&mut self, src: &[u8]) {
        self.backing.copy_from_slice_cpu(src);
    }

    pub fn prepare_for_device(self) -> PreparedDma {
        self.backing.prepare_for_device(0..self.backing.bytes_len());
        PreparedDma { buffer: self }
    }
}

/// DMA backing prepared for device access but not yet owned by hardware.
pub struct PreparedDma {
    buffer: CpuDmaBuffer,
}

impl PreparedDma {
    /// Attaches one lease before this backing is submitted to hardware.
    pub fn retain(&mut self, retention: Arc<dyn DmaRetention>) {
        self.buffer.retain(retention);
    }

    pub fn len(&self) -> NonZeroUsize {
        self.buffer.len()
    }

    pub const fn direction(&self) -> DmaDirection {
        self.buffer.direction()
    }

    pub const fn domain_id(&self) -> DmaDomainId {
        self.buffer.domain_id()
    }

    pub fn coherency(&self) -> DmaCoherency {
        self.buffer.coherency()
    }

    pub fn cpu_ptr(&self) -> NonNull<u8> {
        self.buffer.cpu_ptr()
    }

    pub fn dma_addr(&self) -> DmaAddr {
        self.buffer.dma_addr()
    }

    pub fn segment(&self) -> DmaSegment {
        self.buffer.segment()
    }

    pub fn segments(&self) -> [DmaSegment; 1] {
        [self.segment()]
    }

    pub fn into_cpu_buffer(self) -> CpuDmaBuffer {
        self.buffer
    }

    /// Returns backing for a request rejected before hardware submission.
    ///
    /// This is not request cancellation: callers may use it only while the
    /// prepared buffer has never been transferred to device ownership.
    pub fn complete_without_device(self) -> CompletedDma {
        if matches!(
            self.buffer.direction(),
            DmaDirection::FromDevice | DmaDirection::Bidirectional
        ) {
            self.buffer
                .backing
                .complete_for_cpu(0..self.buffer.backing.bytes_len());
        }
        CompletedDma {
            buffer: self.buffer,
        }
    }

    /// # Safety
    ///
    /// The caller must start hardware ownership using this prepared backing
    /// and later return it only after hardware is quiesced.
    pub unsafe fn into_in_flight(self) -> InFlightDma {
        InFlightDma {
            prepared: ManuallyDrop::new(self),
            retired: false,
        }
    }
}

/// DMA backing currently owned by a hardware request.
///
/// Dropping this object intentionally leaks the backing as a last-resort
/// quarantine: safe callers must not observe memory reuse while hardware could
/// still be accessing it.
pub struct InFlightDma {
    prepared: ManuallyDrop<PreparedDma>,
    retired: bool,
}

impl InFlightDma {
    pub fn len(&self) -> NonZeroUsize {
        self.prepared.len()
    }

    pub fn direction(&self) -> DmaDirection {
        self.prepared.direction()
    }

    pub fn domain_id(&self) -> DmaDomainId {
        self.prepared.domain_id()
    }

    pub fn coherency(&self) -> DmaCoherency {
        self.prepared.coherency()
    }

    pub fn cpu_ptr(&self) -> NonNull<u8> {
        self.prepared.cpu_ptr()
    }

    pub fn dma_addr(&self) -> DmaAddr {
        self.prepared.dma_addr()
    }

    pub fn segment(&self) -> DmaSegment {
        self.prepared.segment()
    }

    /// # Safety
    ///
    /// The caller must have stopped DMA bus-master access and any command/data
    /// engine that can touch this exact in-flight backing.
    pub unsafe fn complete_after_quiesce(mut self) -> CompletedDma {
        self.retired = true;
        // SAFETY: self still owns the initialized field; retirement disarms Drop.
        let prepared = unsafe { ManuallyDrop::take(&mut self.prepared) };
        if matches!(
            prepared.buffer.direction(),
            DmaDirection::FromDevice | DmaDirection::Bidirectional
        ) {
            prepared
                .buffer
                .backing
                .complete_for_cpu(0..prepared.buffer.backing.bytes_len());
        }
        CompletedDma {
            buffer: prepared.buffer,
        }
    }

    pub fn quarantine(mut self) -> QuarantinedDma {
        self.prepared.buffer.backing.mark_quarantined();
        self.retired = true;
        // SAFETY: transfer once into another intentionally retained owner.
        let prepared = unsafe { ManuallyDrop::take(&mut self.prepared) };
        QuarantinedDma {
            prepared: ManuallyDrop::new(prepared),
        }
    }
}

impl Drop for InFlightDma {
    fn drop(&mut self) {
        if !self.retired {
            // ManuallyDrop retains the initialized backing when quiescence is
            // unknown. Never inspect it after a retiring method has taken it.
            self.prepared.buffer.backing.mark_quarantined();
        }
    }
}

/// DMA backing completed by hardware and visible to CPU again.
pub struct CompletedDma {
    buffer: CpuDmaBuffer,
}

impl CompletedDma {
    pub fn len(&self) -> NonZeroUsize {
        self.buffer.len()
    }

    pub const fn direction(&self) -> DmaDirection {
        self.buffer.direction()
    }

    pub fn copy_to_slice_cpu(&self, dst: &mut [u8]) {
        self.buffer
            .backing
            .read_with_cpu(dst.len(), |src| dst.copy_from_slice(src));
    }

    pub fn into_cpu_buffer(self) -> CpuDmaBuffer {
        self.buffer
    }
}

/// DMA backing that cannot yet be safely recycled.
///
/// This type deliberately has no accessor to recover the CPU buffer. Dropping
/// it leaks the backing, preserving the safety invariant.
pub struct QuarantinedDma {
    prepared: ManuallyDrop<PreparedDma>,
}

impl QuarantinedDma {
    pub fn len(&self) -> NonZeroUsize {
        self.prepared.len()
    }

    pub fn domain_id(&self) -> DmaDomainId {
        self.prepared.domain_id()
    }
}

#[cfg(test)]
mod tests {
    use core::{
        alloc::Layout,
        sync::atomic::{AtomicBool, AtomicUsize, Ordering},
    };

    use super::*;
    use crate::{DmaAllocHandle, DmaConstraints, DmaDeviceInfo, DmaMapHandle, DmaOp};

    #[derive(Default)]
    struct Events {
        released: AtomicUsize,
        lease_drops: AtomicUsize,
        quarantines: AtomicUsize,
    }
    struct Backend {
        events: Arc<Events>,
        fail_release: bool,
    }
    impl DmaOp for Backend {
        fn page_size(&self) -> usize {
            4096
        }
        unsafe fn alloc_contiguous(
            &self,
            _: DmaConstraints,
            layout: Layout,
        ) -> Option<DmaAllocHandle> {
            // SAFETY: the test transfers the matching live allocation/layout
            // into a handle; only this backend's release path deallocates it.
            let ptr = NonNull::new(unsafe { std::alloc::alloc_zeroed(layout) })?;
            Some(unsafe { DmaAllocHandle::new(ptr, ptr, (ptr.as_ptr() as u64).into(), layout) })
        }
        unsafe fn dealloc_contiguous(&self, handle: DmaAllocHandle) {
            // SAFETY: paired with this backend's allocation, after quiescence.
            unsafe {
                std::alloc::dealloc(handle.as_ptr().as_ptr(), handle.layout());
            }
            self.events.released.fetch_add(1, Ordering::Relaxed);
        }
        unsafe fn try_dealloc_contiguous(&self, handle: DmaAllocHandle) -> Result<(), DmaError> {
            if self.fail_release {
                Err(DmaError::UnmapFailed)
            } else {
                unsafe { self.dealloc_contiguous(handle) };
                Ok(())
            }
        }
        unsafe fn alloc_coherent(&self, c: DmaConstraints, l: Layout) -> Option<DmaAllocHandle> {
            unsafe { self.alloc_contiguous(c, l) }
        }
        unsafe fn dealloc_coherent(&self, h: DmaAllocHandle) -> Result<(), DmaError> {
            unsafe { self.try_dealloc_contiguous(h) }
        }
        unsafe fn map_streaming(
            &self,
            _: DmaConstraints,
            _: NonNull<u8>,
            _: NonZeroUsize,
            _: DmaDirection,
        ) -> Result<DmaMapHandle, DmaError> {
            Err(DmaError::MappingFailed)
        }
        unsafe fn unmap_streaming(&self, _: DmaMapHandle) {
            unreachable!("test never maps streaming buffers");
        }
    }
    struct Lease {
        events: Arc<Events>,
        marked: AtomicBool,
    }
    impl DmaRetention for Lease {
        fn quarantined(&self) {
            if !self.marked.swap(true, Ordering::Relaxed) {
                self.events.quarantines.fetch_add(1, Ordering::Relaxed);
            }
        }
    }
    impl Drop for Lease {
        fn drop(&mut self) {
            assert!(
                self.events.released.load(Ordering::Relaxed) > 0,
                "free backing before quota"
            );
            self.events.lease_drops.fetch_add(1, Ordering::Relaxed);
        }
    }
    fn buffer(events: &Arc<Events>, fail_release: bool) -> CpuDmaBuffer {
        let device = DeviceDma::new_shared(
            DmaDeviceInfo::new(
                DmaDomainId::Direct,
                DmaCoherency::Coherent,
                DmaConstraints::new(u64::MAX),
            ),
            Arc::new(Backend {
                events: events.clone(),
                fail_release,
            }),
        )
        .unwrap();
        assert_eq!(
            device.contiguous_allocation_bytes(Layout::from_size_align(512, 4096).unwrap()),
            None,
            "unknown backends must not silently claim a physical charge"
        );
        let mut buffer = CpuDmaBuffer::new_zero(
            &device,
            NonZeroUsize::new(4096).unwrap(),
            4096,
            DmaDirection::FromDevice,
        )
        .unwrap();
        buffer.retain(Arc::new(Lease {
            events: events.clone(),
            marked: AtomicBool::new(false),
        }));
        buffer
    }

    #[test]
    fn retained_dma_follows_cpu_prepared_inflight_completed_and_failed_release() {
        let events = Arc::new(Events::default());
        let prepared = buffer(&events, false).prepare_for_device();
        // SAFETY: the mock has no DMA engine; ownership transfer and terminal
        // quiescence are controlled here without concurrent device access.
        let inflight = unsafe { prepared.into_in_flight() };
        let completed = unsafe { inflight.complete_after_quiesce() };
        let cpu = completed.into_cpu_buffer();
        assert_eq!(events.lease_drops.load(Ordering::Relaxed), 0);
        drop(cpu);
        assert_eq!(events.released.load(Ordering::Relaxed), 1);
        assert_eq!(events.lease_drops.load(Ordering::Relaxed), 1);
        assert_eq!(events.quarantines.load(Ordering::Relaxed), 0);
        // Rejection before submission also releases storage before accounting.
        drop(
            buffer(&events, false)
                .prepare_for_device()
                .complete_without_device(),
        );
        assert_eq!(events.lease_drops.load(Ordering::Relaxed), 2);
        // Unknown quiescence, explicit quarantine, and backend-release failure
        // must retain both memory and accounting. A few pages intentionally
        // remain isolated until this test process exits.
        for mode in 0..3 {
            let isolated = Arc::new(Events::default());
            let prepared = buffer(&isolated, mode == 2).prepare_for_device();
            if mode == 2 {
                drop(prepared);
            } else {
                let inflight = unsafe { prepared.into_in_flight() };
                if mode == 0 {
                    drop(inflight);
                } else {
                    let _quarantined = inflight.quarantine();
                }
            }
            assert_eq!(isolated.released.load(Ordering::Relaxed), 0);
            assert_eq!(isolated.lease_drops.load(Ordering::Relaxed), 0);
            assert_eq!(isolated.quarantines.load(Ordering::Relaxed), 1);
        }
    }
}

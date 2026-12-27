use alloc::{collections::VecDeque, sync::Arc};

use rdif_block::{
    BatchSubmitError, BlkError, OwnedRequestBatch, RequestOp, validate_owned_request,
};
#[cfg(any(test, axtest))]
use rdif_block::{OwnedRequest, SubmitError};

#[cfg(any(test, axtest))]
use super::super::completion::CompletionSubscription;
use super::{
    super::{channel::SendError, completion::CompletionGroup, hctx::request_is_nowait},
    DeviceInner, DevicePhase, DeviceRef, Submission,
};

enum PermitState {
    Uncommitted,
    Committed,
}

pub(super) struct AdmissionPermit {
    device: Arc<DeviceInner>,
    op: RequestOp,
    count: usize,
    state: PermitState,
}

impl AdmissionPermit {
    fn new(device: Arc<DeviceInner>, op: RequestOp, count: usize) -> Self {
        Self {
            device,
            op,
            count,
            state: PermitState::Uncommitted,
        }
    }

    fn commit_enqueued(mut self) {
        self.state = PermitState::Committed;
    }
}

impl Drop for AdmissionPermit {
    fn drop(&mut self) {
        if matches!(self.state, PermitState::Uncommitted) {
            self.device.undo_submission_admission(self.op, self.count);
        }
    }
}

impl DeviceInner {
    pub(super) async fn acquire_data_async(
        self: &Arc<Self>,
        op: RequestOp,
        count: usize,
        nowait: bool,
    ) -> Result<AdmissionPermit, BlkError> {
        debug_assert!(matches!(
            op,
            RequestOp::Read | RequestOp::Write | RequestOp::WriteZeroes
        ));
        loop {
            let listener = self.listen_for_admission();
            if self.lifecycle_gate.lock_irqsave().try_admit_data(count)? {
                return Ok(AdmissionPermit::new(Arc::clone(self), op, count));
            }
            if nowait {
                return Err(BlkError::Retry);
            }
            #[cfg(test)]
            self.run_admission_wait_hook();
            listener.await;
        }
    }

    pub(super) async fn acquire_flush_async(
        self: &Arc<Self>,
        nowait: bool,
    ) -> Result<AdmissionPermit, BlkError> {
        let drained = loop {
            let listener = self.listen_for_admission();
            let result = self.lifecycle_gate.lock_irqsave().try_admit_flush()?;
            match result {
                Some(drained) => break drained,
                None if nowait => return Err(BlkError::Retry),
                None => {
                    #[cfg(test)]
                    self.run_admission_wait_hook();
                    listener.await;
                }
            }
        };

        let permit = AdmissionPermit::new(Arc::clone(self), RequestOp::Flush, 1);
        if drained {
            return Ok(permit);
        }

        loop {
            let listener = self.listen_for_admission();
            let ready = {
                let gate = self.lifecycle_gate.lock_irqsave();
                if gate.phase != DevicePhase::Ready {
                    return Err(BlkError::Io);
                }
                gate.active_data == 0
            };
            if ready {
                return Ok(permit);
            }
            if nowait {
                return Err(BlkError::Retry);
            }
            #[cfg(test)]
            self.run_admission_wait_hook();
            listener.await;
        }
    }
}

impl DeviceRef {
    #[cfg(test)]
    pub(crate) async fn submit_owned_async(
        &self,
        request: OwnedRequest,
    ) -> Result<CompletionSubscription, SubmitError> {
        self.submit_owned_async_retained(request, None).await
    }

    /// Keeps the existing single-request test entry on the batch protocol.
    #[cfg(any(test, axtest))]
    pub(super) async fn submit_owned_async_retained(
        &self,
        request: OwnedRequest,
        owner: Option<Arc<crate::access::AccessOwner>>,
    ) -> Result<CompletionSubscription, SubmitError> {
        match self
            .submit_batch_owned_async_retained(OwnedRequestBatch::from_iter([request]), owner)
            .await
        {
            Ok(group) => Ok(group.into_single().expect("one request has one receiver")),
            Err(error) => {
                let reason = error.error;
                let request = error
                    .into_batch()
                    .into_iter()
                    .next()
                    .expect("one rejected request is returned");
                Err(SubmitError::new(reason, request))
            }
        }
    }

    /// Admits a whole software batch without blocking the executor thread.
    ///
    /// One channel/queue snapshot is retained across suspension and migration.
    /// Flush is legal only as a single-member batch. Hardware may accept parts
    /// later; this atomicity covers only the software channel append.
    /// Before enqueue, cancellation rolls back admission and drops the original
    /// requests. After enqueue, receiver cancellation leaves runtime ownership
    /// intact until terminal completion. No notification runs under a queue lock.
    #[cfg(any(test, axtest))]
    pub(crate) async fn submit_batch_owned_async_retained(
        &self,
        requests: OwnedRequestBatch,
        owner: Option<Arc<crate::access::AccessOwner>>,
    ) -> Result<CompletionGroup, BatchSubmitError> {
        self.submit_batch_owned_async_budgeted(requests, owner, None)
            .await
    }

    pub(crate) async fn submit_batch_owned_async_budgeted(
        &self,
        requests: OwnedRequestBatch,
        owner: Option<Arc<crate::access::AccessOwner>>,
        resources: Option<Arc<dyn dma_api::DmaRetention>>,
    ) -> Result<CompletionGroup, BatchSubmitError> {
        use core::sync::atomic::Ordering;

        if !self.inner.accepting.load(Ordering::Acquire) {
            return Err(BatchSubmitError::new(BlkError::Io, requests));
        }
        let count = requests.len();
        if count == 0 {
            return Err(BatchSubmitError::new(BlkError::InvalidRequest, requests));
        }
        let Some(cpu_channel) = self.inner.select_cpu_channel() else {
            return Err(BatchSubmitError::new(BlkError::Io, requests));
        };
        if count > cpu_channel.channel.capacity() {
            return Err(BatchSubmitError::new(BlkError::InvalidRequest, requests));
        }
        let info = self.inner.effective_queue_info(&cpu_channel);
        let validation_error = requests
            .iter()
            .find_map(|request| validate_owned_request(info, request).err());
        if let Some(error) = validation_error {
            return Err(BatchSubmitError::new(error, requests));
        }
        let flush_count = requests
            .iter()
            .filter(|request| request.op == RequestOp::Flush)
            .count();
        if flush_count != 0 && (flush_count != 1 || count != 1) {
            return Err(BatchSubmitError::new(BlkError::InvalidRequest, requests));
        }
        let op = if flush_count == 1 {
            RequestOp::Flush
        } else {
            RequestOp::Read
        };
        let nowait = requests.iter().any(request_is_nowait);
        let (group, mut senders) = match CompletionGroup::pairs(count) {
            Ok(pair) => pair,
            Err(error) => return Err(BatchSubmitError::new(error, requests)),
        };
        if let Some(resources) = resources {
            group.retain_resources(&resources);
        }
        if let Some(owner) = owner
            && let Err(error) = group.retain_owner(&owner, &requests)
        {
            return Err(BatchSubmitError::new(
                super::ownership_error(error),
                requests,
            ));
        }
        let mut submissions = VecDeque::new();
        if submissions.try_reserve_exact(count).is_err() {
            return Err(BatchSubmitError::new(BlkError::NoMemory, requests));
        }

        let permit = if op == RequestOp::Flush {
            self.inner.acquire_flush_async(nowait).await
        } else {
            self.inner.acquire_data_async(op, count, nowait).await
        };
        let permit = match permit {
            Ok(permit) => permit,
            Err(error) => return Err(BatchSubmitError::new(error, requests)),
        };
        for request in requests {
            let mut completion = senders.pop_front().expect("one sender per request");
            completion.account(super::super::io_stats::RequestAccounting::new(
                Arc::clone(&self.inner.io_metrics),
                request.op,
                super::sectors_for_blocks(info.device.logical_block_size, request.block_count),
            ));
            submissions.push_back(Submission {
                request,
                completion,
            });
        }
        if nowait {
            return match cpu_channel
                .channel
                .try_enqueue_many_no_notify(submissions, true)
            {
                Ok(available) => {
                    permit.commit_enqueued();
                    cpu_channel.channel.notify_enqueued(available);
                    Ok(group)
                }
                Err(SendError::Full(returned) | SendError::Closed(returned)) => {
                    let requests = returned
                        .into_iter()
                        .map(|submission| submission.request)
                        .collect();
                    Err(BatchSubmitError::new(
                        self.inner.closed_submission_error(),
                        requests,
                    ))
                }
            };
        }
        loop {
            // Register before inspecting space: a concurrent dequeue cannot
            // disappear between the failed attempt and the pending return.
            let listener = cpu_channel.channel.listen_for_space();
            match cpu_channel
                .channel
                .try_enqueue_many_no_notify(submissions, false)
            {
                Ok(available) => {
                    permit.commit_enqueued();
                    cpu_channel.channel.notify_enqueued(available);
                    return Ok(group);
                }
                Err(SendError::Full(returned)) => {
                    submissions = returned;
                    #[cfg(test)]
                    cpu_channel.channel.run_space_wait_hook();
                    listener.await;
                }
                Err(SendError::Closed(returned)) => {
                    let requests = returned
                        .into_iter()
                        .map(|submission| submission.request)
                        .collect();
                    return Err(BatchSubmitError::new(
                        self.inner.closed_submission_error(),
                        requests,
                    ));
                }
            }
        }
    }
}

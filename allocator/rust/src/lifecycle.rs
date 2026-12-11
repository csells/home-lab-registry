use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::Rejected;

const MAX_SECONDS: u64 = 365 * 86400;

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "kebab-case")]
pub enum LeasePhase {
    Cloning,
    Resizing,
    ResizingActive,
    Starting,
    Ready,
    Stopping,
    ExportStopping,
    AwaitingExport,
    Resetting,
    Deleting,
    Released,
}

impl LeasePhase {
    pub fn renewable(self) -> bool {
        matches!(
            self,
            Self::Cloning | Self::Resizing | Self::ResizingActive | Self::Starting | Self::Ready
        )
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ReclaimAction {
    Wait,
    Inspect,
    /// Stop the guest if needed and remove it: delete a dynamic or Apple
    /// guest, roll a fixed slot back to its clean snapshot. Leases are
    /// disposable staging guests, so nothing is captured first.
    Discard,
}

/// What a lease does when the provider reports its stop task failed.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum FailedStop {
    /// The guest is stopped anyway (a slow shutdown finished after the task
    /// gave up), so removal continues.
    Continue,
    /// A release whose guest still runs sends the stop again.
    StopAgain,
    /// Keep the guest and its disk for an operator.
    Preserve,
}

impl LeasePhase {
    pub fn after_failed_stop(self, guest_stopped: bool) -> FailedStop {
        match self {
            Self::Stopping | Self::ExportStopping if guest_stopped => FailedStop::Continue,
            Self::Stopping => FailedStop::StopAgain,
            _ => FailedStop::Preserve,
        }
    }
}

pub struct Lifecycle<'a> {
    pub phase: LeasePhase,
    pub reclaim_on_expiry: bool,
    pub deadline: f64,
    pub owner_hold: Option<&'a str>,
    pub reviewer_hold: Option<&'a str>,
}

impl Lifecycle<'_> {
    fn held(&self) -> bool {
        [self.owner_hold, self.reviewer_hold]
            .into_iter()
            .flatten()
            .any(|hold| !hold.is_empty())
    }

    pub fn renew(&self, seconds: u64, now: f64) -> Result<f64, Rejected> {
        duration(seconds)?;
        if !self.phase.renewable() {
            return Err(Rejected::new(
                "lease_not_renewable",
                "Only starting or ready leases can renew.",
                409,
            ));
        }
        Ok(self.deadline.max(now + seconds as f64))
    }

    pub fn advance(&self, now: f64, grace: f64) -> ReclaimAction {
        match self.phase {
            // Provider work in flight finishes whether or not anyone polls the
            // lease, so a release frees its guest without the owner watching.
            LeasePhase::Starting
            | LeasePhase::Cloning
            | LeasePhase::Resizing
            | LeasePhase::ResizingActive
            | LeasePhase::Resetting
            | LeasePhase::Stopping
            | LeasePhase::Deleting
            | LeasePhase::ExportStopping => ReclaimAction::Inspect,
            LeasePhase::Ready
                if self.reclaim_on_expiry
                    && now >= self.deadline + grace
                    && ![self.owner_hold, self.reviewer_hold].contains(&Some("running")) =>
            {
                ReclaimAction::Discard
            }
            // Leases released before captures were dropped finish their removal.
            LeasePhase::AwaitingExport if !self.held() => ReclaimAction::Discard,
            _ => ReclaimAction::Wait,
        }
    }

    pub fn release(&self, request: &Value) -> Result<ReclaimAction, Rejected> {
        match self.phase {
            LeasePhase::Released
            | LeasePhase::Stopping
            | LeasePhase::ExportStopping
            | LeasePhase::AwaitingExport
            | LeasePhase::Resetting
            | LeasePhase::Deleting => return Ok(ReclaimAction::Inspect),
            LeasePhase::Ready => {}
            LeasePhase::ResizingActive => {
                return Err(Rejected::new(
                    "resize_in_progress",
                    "Wait for the recorded disk expansion before releasing this lease.",
                    409,
                ));
            }
            _ => {
                return Err(Rejected::new(
                    "lease_not_releasable",
                    "Inspect the start operation before requesting release.",
                    409,
                ));
            }
        }
        // Older clients still send preserve_checkpoint or discard_disposable_data;
        // every release removes the guest without a capture.
        let _ = request;
        if self.held() {
            return Err(Rejected::new(
                "lease_held",
                "Clear the review hold before releasing the guest.",
                409,
            ));
        }
        Ok(ReclaimAction::Discard)
    }
}

pub(crate) fn duration(seconds: u64) -> Result<(), Rejected> {
    if (1..=MAX_SECONDS).contains(&seconds) {
        return Ok(());
    }
    Err(Rejected::new(
        "invalid_duration",
        "Provide a duration between one second and one year.",
        400,
    ))
}

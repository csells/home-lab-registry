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

/// A lease's own-VM console grant, recorded before each provider step so an
/// interrupted grant or revocation is finished rather than forgotten.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ConsoleState {
    None,
    Granting,
    Granted,
    Revoking,
    Revoked,
}

impl ConsoleState {
    pub fn open(value: Option<&str>) -> Result<Self, Rejected> {
        Ok(match value {
            None => Self::None,
            Some("granting") => Self::Granting,
            Some("granted") => Self::Granted,
            Some("revoking") => Self::Revoking,
            Some("revoked") => Self::Revoked,
            Some(_) => {
                return Err(Rejected::new(
                    "invalid_console_state",
                    "The lease records an unknown console state.",
                    409,
                ));
            }
        })
    }

    pub fn as_str(self) -> Option<&'static str> {
        match self {
            Self::None => None,
            Self::Granting => Some("granting"),
            Self::Granted => Some("granted"),
            Self::Revoking => Some("revoking"),
            Self::Revoked => Some("revoked"),
        }
    }

    /// The state to record before granting, when the lease asked for a
    /// console and the grant has not completed.
    pub fn before_ready(self, requested: bool) -> Option<Self> {
        (requested && matches!(self, Self::None | Self::Granting)).then_some(Self::Granting)
    }

    /// Whether a console user may exist and must be deleted before the guest
    /// is stopped or the lease is released.
    pub fn needs_revoke(self) -> bool {
        matches!(self, Self::Granting | Self::Granted | Self::Revoking)
    }

    pub fn token_available(self, phase: LeasePhase, deadline: f64, now: f64) -> Result<(), Rejected> {
        if self == Self::Granted && phase == LeasePhase::Ready && now < deadline {
            return Ok(());
        }
        Err(Rejected::new(
            "console_unavailable",
            "A console token needs a ready, unexpired lease acquired with a console.",
            409,
        ))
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

#[cfg(test)]
mod console_tests {
    use super::*;

    #[test]
    fn a_console_is_granted_once_before_ready_and_only_when_requested() {
        assert_eq!(ConsoleState::open(None).unwrap().before_ready(false), None);
        assert_eq!(ConsoleState::open(None).unwrap().before_ready(true), Some(ConsoleState::Granting));
        // A recorded grant whose provider call was interrupted is retried.
        assert_eq!(ConsoleState::open(Some("granting")).unwrap().before_ready(true), Some(ConsoleState::Granting));
        assert_eq!(ConsoleState::open(Some("granted")).unwrap().before_ready(true), None);
        assert_eq!(ConsoleState::open(Some("other")).unwrap_err().code(), "invalid_console_state");
    }

    #[test]
    fn every_recorded_grant_is_revoked_before_removal() {
        for (state, revoke) in [
            (None, false),
            (Some("granting"), true),
            (Some("granted"), true),
            (Some("revoking"), true),
            (Some("revoked"), false),
        ] {
            assert_eq!(ConsoleState::open(state).unwrap().needs_revoke(), revoke, "{state:?}");
        }
    }

    #[test]
    fn a_console_token_is_issued_only_for_a_granted_unexpired_ready_lease() {
        let granted = ConsoleState::Granted;
        assert!(granted.token_available(LeasePhase::Ready, 100.0, 50.0).is_ok());
        assert_eq!(granted.token_available(LeasePhase::Ready, 100.0, 100.0).unwrap_err().code(), "console_unavailable");
        assert_eq!(granted.token_available(LeasePhase::Stopping, 100.0, 50.0).unwrap_err().code(), "console_unavailable");
        for state in [ConsoleState::None, ConsoleState::Granting, ConsoleState::Revoking, ConsoleState::Revoked] {
            assert_eq!(state.token_available(LeasePhase::Ready, 100.0, 50.0).unwrap_err().code(), "console_unavailable");
        }
    }
}

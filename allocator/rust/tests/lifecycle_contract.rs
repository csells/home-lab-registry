use lab_allocator::{LeasePhase, Lifecycle, ReclaimAction};
use serde_json::json;

#[test]
fn expiry_discards_after_grace_unless_held_running_and_finishes_stranded_exports() {
    let mut lease = Lifecycle {
        phase: LeasePhase::Ready,
        reclaim_on_expiry: true,
        deadline: 100.0,
        owner_hold: None,
        reviewer_hold: None,
    };
    assert_eq!(lease.advance(110.0, 20.0), ReclaimAction::Wait);
    assert_eq!(lease.advance(120.0, 20.0), ReclaimAction::Discard);
    lease.reviewer_hold = Some("running");
    assert_eq!(lease.advance(121.0, 20.0), ReclaimAction::Wait);
    lease.reviewer_hold = Some("disk");
    assert_eq!(lease.advance(121.0, 20.0), ReclaimAction::Discard);
    // A lease released while captures were required is removed, not captured.
    lease.phase = LeasePhase::AwaitingExport;
    assert_eq!(lease.advance(121.0, 20.0), ReclaimAction::Wait);
    lease.reviewer_hold = None;
    assert_eq!(lease.advance(121.0, 20.0), ReclaimAction::Discard);
    // Finishing a release does not depend on the expiry policy.
    lease.reclaim_on_expiry = false;
    assert_eq!(lease.advance(121.0, 20.0), ReclaimAction::Discard);
    lease.phase = LeasePhase::Ready;
    assert_eq!(lease.advance(121.0, 20.0), ReclaimAction::Wait);
}

#[test]
fn a_released_lease_finishes_without_its_owner_polling() {
    for reclaim_on_expiry in [true, false] {
        for phase in [
            LeasePhase::Stopping,
            LeasePhase::Deleting,
            LeasePhase::Resetting,
        ] {
            let lease = Lifecycle {
                phase,
                reclaim_on_expiry,
                deadline: 1_000.0,
                owner_hold: None,
                reviewer_hold: None,
            };
            assert_eq!(lease.advance(10.0, 20.0), ReclaimAction::Inspect);
        }
    }
}

#[test]
fn every_release_discards_without_a_capture_and_renewal_never_shortens() {
    let mut lease = Lifecycle {
        phase: LeasePhase::Ready,
        reclaim_on_expiry: true,
        deadline: 100.0,
        owner_hold: None,
        reviewer_hold: None,
    };
    assert_eq!(lease.renew(10, 15.0).unwrap(), 100.0);
    assert_eq!(lease.renew(180, 15.0).unwrap(), 195.0);
    // Older clients' preservation and discard flags no longer change the outcome.
    for request in [
        json!({}),
        json!({"preserve_checkpoint":true}),
        json!({"preserve_checkpoint":false}),
        json!({"discard_disposable_data":true}),
        json!({"discard_disposable_data":"true"}),
    ] {
        assert_eq!(lease.release(&request).unwrap(), ReclaimAction::Discard);
    }
    lease.reclaim_on_expiry = false;
    assert_eq!(lease.release(&json!({})).unwrap(), ReclaimAction::Discard);
    lease.owner_hold = Some("disk");
    assert_eq!(lease.release(&json!({})).unwrap_err().code(), "lease_held");
    lease.phase = LeasePhase::Deleting;
    assert_eq!(lease.release(&json!({})).unwrap(), ReclaimAction::Inspect);
    assert_eq!(
        lease.renew(180, 15.0).unwrap_err().code(),
        "lease_not_renewable"
    );
}

#[test]
fn a_release_before_ready_is_recorded_and_the_expiry_sweep_finishes_it() {
    let mut lease = Lifecycle {
        phase: LeasePhase::Starting,
        reclaim_on_expiry: true,
        deadline: 1_000.0,
        owner_hold: None,
        reviewer_hold: None,
    };
    for phase in [
        LeasePhase::Cloning,
        LeasePhase::Resizing,
        LeasePhase::ResizingActive,
        LeasePhase::Starting,
    ] {
        lease.phase = phase;
        assert_eq!(lease.release(&json!({})).unwrap(), ReclaimAction::WhenReady);
    }
    // The controller ends the deadline and grace; the start still finishes first.
    lease.deadline = 100.0 - 20.0;
    assert_eq!(lease.advance(100.0, 20.0), ReclaimAction::Inspect);
    lease.phase = LeasePhase::Ready;
    assert_eq!(lease.advance(100.0, 20.0), ReclaimAction::Discard);
    lease.phase = LeasePhase::ResizingActive;
    lease.reviewer_hold = Some("disk");
    assert_eq!(lease.release(&json!({})).unwrap_err().code(), "lease_held");
}

#[test]
fn a_failed_stop_continues_when_the_guest_stopped_and_retries_only_a_release() {
    use lab_allocator::FailedStop;
    // Proxmox fails a shutdown that outlives its timeout even if the guest
    // powers off moments later; that guest is removed as usual.
    assert_eq!(
        LeasePhase::Stopping.after_failed_stop(true),
        FailedStop::Continue
    );
    assert_eq!(
        LeasePhase::ExportStopping.after_failed_stop(true),
        FailedStop::Continue
    );
    // A release discards the guest, so a still-running one is stopped again.
    assert_eq!(
        LeasePhase::Stopping.after_failed_stop(false),
        FailedStop::StopAgain
    );
    // A stop that keeps the disk never escalates.
    assert_eq!(
        LeasePhase::ExportStopping.after_failed_stop(false),
        FailedStop::Preserve
    );
    for phase in [
        LeasePhase::Starting,
        LeasePhase::Deleting,
        LeasePhase::Resetting,
    ] {
        assert_eq!(phase.after_failed_stop(true), FailedStop::Preserve);
    }
}

#[test]
fn a_lease_held_for_the_owners_review_outlives_its_deadline_until_the_hold_ends() {
    let mut lease = Lifecycle {
        phase: LeasePhase::Ready,
        reclaim_on_expiry: true,
        deadline: 100.0,
        owner_hold: Some("running"),
        reviewer_hold: None,
    };
    // Days past its deadline, a lease awaiting review keeps running.
    assert_eq!(
        lease.advance(100.0 + 7.0 * 86400.0, 20.0),
        ReclaimAction::Wait
    );
    // Clearing the hold when the review ends lets expiry reclaim it.
    lease.owner_hold = None;
    assert_eq!(
        lease.advance(100.0 + 7.0 * 86400.0, 20.0),
        ReclaimAction::Discard
    );
}

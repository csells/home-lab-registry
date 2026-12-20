use lab_allocator::task_client::{TaskSession, endpoint_from_record, verified_origin};
use serde_json::json;

#[test]
fn task_discovery_accepts_only_active_registry_lease_origins() {
    let mut entry = json!({"spec":{"lifecycle":"active","capabilities":["lease-pilot"],
        "endpoints":{"lease_api":"https://allocator.example.invalid:8093/"}}});
    assert_eq!(
        endpoint_from_record(&entry).unwrap(),
        "https://allocator.example.invalid:8093"
    );
    entry["spec"]["lifecycle"] = json!("retired");
    assert!(endpoint_from_record(&entry).is_err());
    for denied in [
        "http://example.invalid",
        "https://user@example.invalid",
        "https://example.invalid/path",
        "https://example.invalid/?query",
        "https://example.invalid/#hash",
    ] {
        assert!(verified_origin(denied).is_err(), "{denied}");
    }
}

#[test]
fn a_session_uses_only_its_enrolled_endpoint_and_local_files() {
    let fixture = tempfile::tempdir().unwrap();
    let path = fixture.path().join("session.json");
    std::fs::write(
        &path,
        r#"{"version":1,"endpoint":"https://allocator.example.invalid","expires_at":200}"#,
    )
    .unwrap();
    let session = TaskSession::load(&path, 100.0).unwrap();
    assert_eq!(session.endpoint, "https://allocator.example.invalid");
    assert_eq!(session.ca, fixture.path().join("ca.pem"));
    assert_eq!(session.token, fixture.path().join("task.token"));
    assert!(TaskSession::load(&path, 205.0).is_err());
    std::fs::write(&path, r#"{"version":1,"endpoint":"https://allocator.example.invalid","expires_at":200,"token_file":"/tmp/unowned"}"#).unwrap();
    assert!(TaskSession::load(&path, 100.0).is_err());
}

#[test]
fn task_cli_exposes_existing_routes_and_rejects_enrollment_bypass_before_connecting() {
    use std::process::Command;
    let cli = env!("CARGO_BIN_EXE_lab-lease");
    let help = Command::new(cli).arg("--help").output().unwrap();
    assert!(help.status.success());
    let help = String::from_utf8(help.stdout).unwrap();
    for command in [
        "acquire",
        "release",
        "delegated-renew",
        "reserve-capacity",
        "override-reviewer",
        "issue-task-credential",
    ] {
        assert!(help.contains(command), "{command}");
    }
    // Leases are disposable, so the client offers no checkpoint or export commands.
    for retired in [
        "resume",
        "checkpoint",
        "recover",
        "unpin",
        "retain-failed-export",
        "discard-failed-export",
        "retry-export",
    ] {
        assert!(!help.contains(retired), "{retired}");
    }
    let invalid = Command::new(cli)
        .args([
            "--endpoint",
            "http://127.0.0.1:1",
            "--ca",
            "unused",
            "--token-file",
            "unused",
            "capabilities",
        ])
        .output()
        .unwrap();
    assert!(!invalid.status.success());
    let error: serde_json::Value = serde_json::from_slice(&invalid.stderr).unwrap();
    assert_eq!(error["code"], "client_error");
    assert!(error["reason"].as_str().unwrap().contains("HTTPS"));
}

#[test]
fn an_expired_session_is_refreshed_through_the_installed_launcher() {
    use std::os::unix::fs::PermissionsExt;
    let fixture = tempfile::tempdir().unwrap();
    let root = fixture.path().canonicalize().unwrap().join("sessions");
    let directory = root.join("task-7");
    std::fs::create_dir_all(&directory).unwrap();
    let path = directory.join("session.json");
    std::fs::write(
        &path,
        r#"{"version":1,"endpoint":"https://allocator.example.invalid","expires_at":200}"#,
    )
    .unwrap();
    let launcher = fixture.path().join("launcher.json");
    std::fs::write(&launcher, json!({"task_sessions":root}).to_string()).unwrap();
    // A stand-in for the installed launcher records its arguments and renews
    // the manifest the way `lab-prepare-task --reuse` does.
    let calls = fixture.path().join("calls");
    let prepare = fixture.path().join("lab-prepare-task");
    std::fs::write(
        &prepare,
        format!(
            "#!/bin/sh\necho \"$@\" >> {calls}\nprintf '%s' '{{\"version\":1,\"endpoint\":\"https://allocator.example.invalid\",\"expires_at\":900}}' > {session}\n",
            calls = calls.display(),
            session = path.display()
        ),
    )
    .unwrap();
    std::fs::set_permissions(&prepare, std::fs::Permissions::from_mode(0o700)).unwrap();

    // A live session is used as it is.
    TaskSession::refreshed(&path, 100.0, &launcher, &prepare).unwrap();
    assert!(!calls.exists());
    // An expired one is renewed for the same task, then loaded.
    let session = TaskSession::refreshed(&path, 205.0, &launcher, &prepare).unwrap();
    assert_eq!(session.token, directory.join("task.token"));
    assert_eq!(
        std::fs::read_to_string(&calls).unwrap().trim(),
        format!("{} task-7 --reuse", launcher.display())
    );
    // A launcher that manages a different session root is never asked.
    std::fs::write(
        &launcher,
        json!({"task_sessions":fixture.path().join("other")}).to_string(),
    )
    .unwrap();
    let error = TaskSession::refreshed(&path, 1000.0, &launcher, &prepare)
        .err()
        .unwrap();
    assert!(
        error.to_string().contains("Reconnect through the launcher"),
        "{error}"
    );
    // Without an installed launcher the expiry is reported as before.
    let missing = fixture.path().join("absent.json");
    assert!(TaskSession::refreshed(&path, 1000.0, &missing, &prepare).is_err());
    assert_eq!(std::fs::read_to_string(&calls).unwrap().lines().count(), 1);
}

#[test]
fn a_grant_that_expires_while_the_launcher_runs_is_refused() {
    use std::os::unix::fs::PermissionsExt;
    let fixture = tempfile::tempdir().unwrap();
    let root = fixture.path().canonicalize().unwrap().join("sessions");
    let directory = root.join("short-task");
    std::fs::create_dir_all(&directory).unwrap();
    let path = directory.join("session.json");
    let grant =
        json!({"version":1,"endpoint":"https://allocator.example.invalid","expires_at":100.05});
    std::fs::write(&path, grant.to_string()).unwrap();
    let launcher = fixture.path().join("launcher.json");
    std::fs::write(&launcher, json!({"task_sessions":root}).to_string()).unwrap();
    let prepare = fixture.path().join("prepare");
    std::fs::write(&prepare, "#!/bin/sh\nsleep 0.1\n").unwrap();
    std::fs::set_permissions(&prepare, std::fs::Permissions::from_mode(0o700)).unwrap();
    assert!(TaskSession::refreshed(&path, 100.0, &launcher, &prepare).is_err());
}

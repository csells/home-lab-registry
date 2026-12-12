use axum::{
    body::Body,
    http::{Request, StatusCode},
};
use lab_allocator::http::{Credentials, RouteRole, router, task_contract};
use serde_json::json;
use tower::ServiceExt;

#[test]
fn task_api_schema_matches_the_python_client_contract_without_checkpoints() {
    let mut expected: serde_json::Value =
        serde_json::from_str(include_str!("fixtures/task-contract-0230fe1.json")).unwrap();
    // Leases no longer resume from checkpoints or preserve one on release.
    let acquire = &mut expected["schemas"]["acquire"];
    acquire.as_object_mut().unwrap().remove("dependentRequired");
    for field in ["resume_from", "checkpoint_id"] {
        acquire["properties"].as_object_mut().unwrap().remove(field);
    }
    expected["schemas"]["release"] = json!({"type":"object"});
    let mut current = task_contract();
    assert!(current.get("checkpoint_limits").is_none());
    let grant = current["operations"]
        .as_object_mut()
        .unwrap()
        .remove("authorize_dependency");
    assert_eq!(
        grant,
        Some(json!({"method":"GET","path":"/v1/leases/{id}/dependencies/{name}"}))
    );
    let operation = current["operations"]
        .as_object_mut()
        .unwrap()
        .remove("grow_disk");
    assert_eq!(
        operation,
        Some(json!({"method":"POST","path":"/v1/leases/{id}/resize","body_schema":"grow_disk"}))
    );
    let schema = current["schemas"]
        .as_object_mut()
        .unwrap()
        .remove("grow_disk");
    assert_eq!(
        schema,
        Some(
            json!({"type":"object","required":["disk_mib"],"additionalProperties":false,
        "properties":{"disk_mib":{"type":"integer","minimum":1024,"multipleOf":1024}}})
        )
    );
    // A lease may ask for a console on its own guest and fetch its token.
    let console = current["operations"]
        .as_object_mut()
        .unwrap()
        .remove("console");
    assert_eq!(
        console,
        Some(json!({"method":"POST","path":"/v1/leases/{id}/console"}))
    );
    let requirement = current["schemas"]["acquire"]["properties"]["requirements"]["properties"]
        .as_object_mut()
        .unwrap()
        .remove("console");
    assert_eq!(requirement, Some(json!({"const":true})));
    assert_eq!(current, expected);
}

#[tokio::test]
async fn only_task_credentials_can_read_the_task_contract() {
    let directory = tempfile::tempdir().unwrap();
    let task = directory.path().join("task");
    let review = directory.path().join("review");
    let verifier = directory.path().join("verifier");
    std::fs::write(&task, "a".repeat(43)).unwrap();
    std::fs::write(&review, "b".repeat(43)).unwrap();
    std::fs::write(&verifier, "c".repeat(43)).unwrap();
    // Export, alert and recovery worker credentials are retired and ignored,
    // even when a configured file is missing.
    let config = json!({"client_tokens":{"task":task}, "review_token_file":review,
        "reclamation":{"verifier_token_file":verifier,
            "alert_token_file":directory.path().join("missing-alert")},
        "recovery":{"worker_token_file":directory.path().join("missing-recovery")}});
    let credentials = Credentials::read(&config).unwrap();
    let app = router(credentials, None);
    for (key, status) in [
        ('a', StatusCode::OK),
        ('b', StatusCode::UNAUTHORIZED),
        ('c', StatusCode::UNAUTHORIZED),
        ('d', StatusCode::UNAUTHORIZED),
    ] {
        let response = app
            .clone()
            .oneshot(
                Request::get("/v1/contract")
                    .header(
                        "Authorization",
                        format!("Bearer {}", key.to_string().repeat(43)),
                    )
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), status);
        assert_eq!(response.headers()["cache-control"], "no-store");
    }
    std::fs::write(&review, "a".repeat(43)).unwrap();
    assert!(Credentials::read(&config).is_err());
}

#[test]
fn bare_and_child_endpoint_paths_require_their_specific_roles() {
    for (path, role) in [
        (&["v1", "lease-review"][..], RouteRole::Review),
        (
            &["v1", "capacity-reservations", "id", "release"],
            RouteRole::Reservation,
        ),
        (&["v1", "task-credentials"], RouteRole::Issuer),
        (&["v1", "delegated-renewal", "id"], RouteRole::Delegation),
        (&["v1", "leases", "id"], RouteRole::Task),
        // Retired export and recovery routes are ordinary unknown task routes.
        (&["v1", "final-export", "id"], RouteRole::Task),
        (&["v1", "checkpoint-expiry"], RouteRole::Task),
        (&["v1", "export-alerts"], RouteRole::Task),
        (&["v1", "complete-upload"], RouteRole::Task),
        (
            &["v1", "leases", "id", "dependencies", "models"],
            RouteRole::Task,
        ),
    ] {
        assert_eq!(RouteRole::for_path(path), role);
    }
}

use magicmtn_sdk::plugin::{Operation, Outcome, Request, Response};
use std::{
    io::Write,
    process::{Command, Stdio},
};
#[test]
fn structured_local_errors_and_legacy_dispatch_remain_compatible() {
    for protocol in [1, 5] {
        let mut child = Command::new(env!("CARGO_BIN_EXE_magicmtn-provider-firecracker"))
            .env_remove("MAGICMTN_FIRECRACKER_CONFIG")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let mut input = child.stdin.take().unwrap();
        for (i, operation) in [
            Operation::Describe,
            Operation::SandboxCreate {
                egress: magicmtn_sdk::computer::EgressPolicy::Unrestricted,
                template: "private-template".into(),
                ttl_seconds: None,
            },
            Operation::Describe,
            Operation::Shutdown,
        ]
        .into_iter()
        .enumerate()
        {
            serde_json::to_writer(
                &mut input,
                &Request {
                    id: i as u64 + 1,
                    protocol_version: protocol,
                    provider: "firecracker".into(),
                    operation,
                },
            )
            .unwrap();
            writeln!(input).unwrap();
        }
        drop(input);
        let output = child.wait_with_output().unwrap();
        assert!(output.status.success());
        let text = String::from_utf8(output.stdout).unwrap();
        assert!(!text.contains("private-template"));
        let replies: Vec<Response> = text
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        assert_eq!(replies.len(), 4);
        if protocol == 5 {
            let Outcome::Failure(failure) = &replies[1].outcome else {
                panic!("missing structured failure")
            };
            failure.validate().unwrap();
            assert!(failure.diagnostics.action.is_some());
            assert!(!failure.error.retryable);
        } else {
            assert!(matches!(replies[1].outcome, Outcome::Error(_)));
            assert!(!text.contains("diagnostics"));
        }
        assert!(matches!(replies[2].outcome, Outcome::Ok(_)));
    }
}

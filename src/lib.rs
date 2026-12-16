//! Local Firecracker lifecycle. Host prerequisites are never installed automatically.
use anyhow::{Result, ensure};
use magicmtn_sdk::plugin::{ErrorCode, ProviderDiagnostics, ProviderError, ProviderFailure};
use magicmtn_sdk::{
    BoxFuture, ExecResult, ProviderSandbox, SandboxBackend, SandboxState, ScpDirection,
    image_registry::{Image, PreparedImage},
};
use serde_json::{Value, json};
use std::{path::Path, process::Stdio};
use tokio::{io::AsyncWriteExt, process::Command};
pub struct Firecracker;
fn failure(reason: &str, message: &str, action: &str, operation: &str) -> anyhow::Error {
    ProviderFailure {
        error: ProviderError {
            code: ErrorCode::UpstreamUnavailable,
            retryable: false,
            message: message.into(),
        },
        diagnostics: ProviderDiagnostics {
            reason: reason.into(),
            action: Some(action.into()),
            upstream_status: None,
            retry_after_ms: None,
            context: [("operation".into(), operation.into())].into(),
        },
    }
    .into()
}
async fn invoke(operation: Value) -> Result<Value> {
    let op = operation["op"]
        .as_str()
        .filter(|op| {
            matches!(
                *op,
                "prepare_image" | "create" | "status" | "terminate" | "exec"
            )
        })
        .unwrap_or("adapter")
        .to_owned();
    invoke_inner(operation).await.map_err(|error|if error.is::<ProviderFailure>() {error} else {failure("adapter_failed","Firecracker adapter communication failed","Check Python, configuration and host prerequisites; inspect VM state before retrying.",&op)})
}
async fn invoke_inner(operation: Value) -> Result<Value> {
    let op = operation["op"]
        .as_str()
        .filter(|op| {
            matches!(
                *op,
                "prepare_image" | "create" | "status" | "terminate" | "exec"
            )
        })
        .unwrap_or("adapter");
    ensure!(
        cfg!(target_os = "linux"),
        failure(
            "host_unsupported",
            "Firecracker requires Linux with KVM",
            "Run the provider on a prepared Linux host with /dev/kvm access.",
            op
        )
    );
    let mut child = Command::new("python3")
        .args(["-c", include_str!("runtime.py")])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| {
            failure(
                "python_unavailable",
                "Could not start the Firecracker adapter",
                "Install Python 3 on the provider host and check its executable path.",
                op,
            )
        })?;
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(&operation)?)
        .await?;
    let output = child.wait_with_output().await?;
    ensure!(
        output.status.success(),
        failure(
            "adapter_failed",
            "Firecracker adapter process failed",
            "Check Python and host prerequisites; inspect VM state before retrying.",
            op
        )
    );
    let value: Value = serde_json::from_slice(&output.stdout).map_err(|_| {
        failure(
            "invalid_response",
            "Invalid Firecracker adapter response",
            "Check the provider package and Python runtime.",
            op,
        )
    })?;
    if let Some(raw) = value.get("failure") {
        let diagnostic: ProviderFailure = serde_json::from_value(raw.clone())?;
        diagnostic.validate()?;
        return Err(diagnostic.into());
    }
    value.get("ok").cloned().ok_or_else(|| {
        failure(
            "invalid_response",
            "Invalid Firecracker adapter envelope",
            "Check the provider package and Python runtime.",
            op,
        )
    })
}
/// Shapes supported by the local machine-config and ext4 provisioning path.
pub fn computer_offerings() -> Vec<magicmtn_sdk::computer::ComputerOffering> {
    use magicmtn_sdk::computer::{ComputerOffering, OperatingSystem};
    [(1, 1), (2, 4), (2, 8), (4, 8)]
        .into_iter()
        .map(|(vcpu, ram_gib)| ComputerOffering {
            id: format!("linux-{vcpu}cpu-{ram_gib}gib"),
            os: OperatingSystem::Linux,
            vcpu,
            ram_mib: ram_gib * 1024,
            min_disk_gib: 5,
            max_disk_gib: 100,
        })
        .collect()
}

impl SandboxBackend for Firecracker {
    fn prepare_image<'a>(
        &'a self,
        images: &'a std::collections::BTreeMap<String, Image>,
    ) -> BoxFuture<'a, PreparedImage> {
        Box::pin(async move {
            Ok(serde_json::from_value(
                invoke(json!({"op":"prepare_image", "images":images})).await?,
            )?)
        })
    }

    fn create_computer<'a>(
        &'a self,
        template: &'a str,
        _ttl_seconds: u32,
        allocation: &'a magicmtn_sdk::computer::ComputerAllocation,
        egress: &'a magicmtn_sdk::computer::EgressPolicy,
    ) -> BoxFuture<'a, ProviderSandbox> {
        if !matches!(egress, magicmtn_sdk::computer::EgressPolicy::Unrestricted) {
            return Box::pin(async {
                anyhow::bail!("this provider cannot enforce restricted egress")
            });
        }
        Box::pin(async move {
            let shape = computer_offerings()
                .into_iter()
                .find(|s| s.supports(allocation))
                .ok_or_else(|| anyhow::anyhow!("unsupported Firecracker computer allocation"))?;
            Ok(serde_json::from_value(
                invoke(json!({"op":"create","template":template,"vcpu":shape.vcpu,
                 "ram_mib":shape.ram_mib,"disk_gib":allocation.disk_gib}))
                .await?,
            )?)
        })
    }

    fn create<'a>(
        &'a self,
        template: &'a str,
        egress: &'a magicmtn_sdk::computer::EgressPolicy,
    ) -> BoxFuture<'a, ProviderSandbox> {
        if !matches!(egress, magicmtn_sdk::computer::EgressPolicy::Unrestricted) {
            return Box::pin(async {
                anyhow::bail!("this provider cannot enforce restricted egress")
            });
        }
        Box::pin(async move {
            Ok(serde_json::from_value(
                invoke(json!({"op":"create", "template":template})).await?,
            )?)
        })
    }
    fn status<'a>(&'a self, sandbox: &'a ProviderSandbox) -> BoxFuture<'a, SandboxState> {
        Box::pin(async move {
            Ok(serde_json::from_value(
                invoke(json!({"op":"status", "id":sandbox.provider_id})).await?,
            )?)
        })
    }
    fn terminate<'a>(&'a self, sandbox: &'a ProviderSandbox) -> BoxFuture<'a, ()> {
        Box::pin(async move {
            invoke(json!({"op":"terminate", "id":sandbox.provider_id})).await?;
            Ok(())
        })
    }
    fn exec<'a>(
        &'a self,
        sandbox: &'a ProviderSandbox,
        command: &'a str,
        args: &'a [String],
    ) -> BoxFuture<'a, String> {
        Box::pin(async move {
            let result = self
                .exec_bounded(sandbox, command, args, 30000, 16384)
                .await?;
            ensure!(
                !result.timed_out && result.exit_code == Some(0),
                failure(
                    if result.timed_out {
                        "command_timeout"
                    } else {
                        "command_failed"
                    },
                    "Firecracker guest command did not complete successfully",
                    "Use bounded execution to inspect exit status; check completion before retrying.",
                    "exec"
                )
            );
            Ok(result.stdout)
        })
    }
    fn exec_bounded<'a>(
        &'a self,
        sandbox: &'a ProviderSandbox,
        command: &'a str,
        args: &'a [String],
        timeout_ms: u64,
        max_output_bytes: usize,
    ) -> BoxFuture<'a, ExecResult> {
        Box::pin(async move {
            Ok(serde_json::from_value(invoke(json!({"op":"exec", "id":sandbox.provider_id, "command":command, "args":args, "timeout_ms":timeout_ms, "max_output_bytes":max_output_bytes})).await?)?)
        })
    }
    fn ssh<'a>(&'a self, _: &'a ProviderSandbox) -> BoxFuture<'a, ()> {
        Box::pin(async { anyhow::bail!("use bounded execution or the workspace terminal relay") })
    }
    fn scp<'a>(
        &'a self,
        _: &'a ProviderSandbox,
        _: &'a Path,
        _: &'a Path,
        _: ScpDirection,
    ) -> BoxFuture<'a, ()> {
        Box::pin(async { anyhow::bail!("use sandbox file tools") })
    }
}

use magicmtn_provider_firecracker::Firecracker;
use magicmtn_sdk::plugin::{Capabilities, SandboxOperation::*};
#[tokio::main(flavor = "current_thread")]
async fn main() -> anyhow::Result<()> {
    let mut capabilities = Capabilities::sandbox(vec![
        PrepareImage,
        Create,
        Status,
        Terminate,
        Exec,
        ExecBounded,
    ])
    .with_egress();
    capabilities.computer_offerings = magicmtn_provider_firecracker::computer_offerings();
    magicmtn_provider_framework::run_sandbox(
        "firecracker",
        env!("CARGO_PKG_VERSION"),
        capabilities,
        Firecracker,
    )
    .await
}

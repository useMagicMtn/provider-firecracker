<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/logo-dark.svg">
    <img src=".github/assets/logo-light.svg" alt="MagicMtn logo" width="180" height="180">
  </picture>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/github/license/useMagicMtn/provider-firecracker" alt="Apache 2.0 license"></a>
  <a href="https://app.codecov.io/gh/useMagicMtn/provider-firecracker"><img src="https://codecov.io/gh/useMagicMtn/provider-firecracker/branch/main/graph/badge.svg" alt="Code coverage"></a>
</p>

<p align="center"><a href="https://magicmtn.ai/registry/firecracker">View in the Provider Registry</a> &nbsp;•&nbsp; <a href="CONTRIBUTING.md">Contributing</a></p>

# Firecracker provider for MagicMtn

Run MagicMtn sandboxes in local Linux microVMs with [Firecracker](https://github.com/firecracker-microvm/firecracker).

## Prerequisites

Use a Linux host with a user-installed Firecracker binary, read/write access to `/dev/kvm`, Python 3.9+ with `os.pidfd_open` and `signal.pidfd_send_signal`, an OpenSSH client, and `resize2fs` from e2fsprogs.

Prepare a compatible Linux kernel, an ext4 root filesystem with SSH and GNU Coreutils `timeout`, and one TAP network slot per concurrent VM. For MagicMtn Pi sessions, the guest also needs the MagicMtn sandbox agent and its dependencies. The provider does not install Firecracker, download or convert images, or configure host networking.

## Installation and configuration

Install from the MagicMtn Registry.

```sh
magic provider install firecracker
```

Set these variables in the environment of the process running the provider:

- `MAGICMTN_FIRECRACKER_CONFIG`: absolute path to a private JSON file describing Firecracker, prepared images, and network slots.
- `MAGICMTN_FIRECRACKER_IMAGES`: optional JSON map from exact OCI image references with digests to prepared image labels in that file. You can instead record the image reference in the configuration entry.

See [the configuration example](USAGE.md#host-and-guest-configuration) for the file format and guest requirements. Set up the host and images before creating a sandbox. Prepare Canonical for the configured host, then start a sandbox using the default image.

```sh
magic images prepare canonical --provider firecracker
magic computer new --provider firecracker
magic computer exec SANDBOX_ID -- /bin/echo hello
magic computer terminate SANDBOX_ID --yes
```

Substitute the returned sandbox ID.

## Computer offerings

The provider advertises these Linux configurations.

| vCPU | RAM   | Disk      |
| ---- | ----- | --------- |
| 1    | 1 GiB | 5–100 GiB |
| 2    | 4 GiB | 5–100 GiB |
| 2    | 8 GiB | 5–100 GiB |
| 4    | 8 GiB | 5–100 GiB |

The selected disk must be at least as large as the prepared ext4 image. The provider grows each private copy to the selected capacity before boot. Choose a larger disk if the default 10 GiB cannot hold your prepared image.

To select 2 vCPUs, 4 GiB of RAM, and a 20 GiB disk, run:

```sh
magic computer new --provider firecracker --vcpu 2 --ram 4 --disk 20
```

## Runtime behavior

The provider supports prepared-image validation, creation, status, termination, and bounded command execution. Each VM receives its selected CPU and RAM resources and a private copy of its root disk. Interactive SSH and SCP operations are not advertised by the provider; command execution uses SSH internally.

Firecracker runs directly as the host user without a jailer. This configuration is intended for personal local workloads on a trusted host. Host routing, NAT, DNS, and isolation are operator responsibilities. Review Firecracker's [production host guidance](https://github.com/firecracker-microvm/firecracker/blob/main/docs/prod-host-setup.md) before choosing a deployment environment.

Execution time and output are bounded, and guest SSH host keys are verified. A timeout does not prove every remote descendant stopped; inspect the guest before retrying work. VM state survives provider restarts, and sandboxes require explicit termination to release their disk and network slot.

See [CONTRIBUTING.md](CONTRIBUTING.md) for development, testing, and packaging.

## License

[Apache License 2.0](LICENSE).

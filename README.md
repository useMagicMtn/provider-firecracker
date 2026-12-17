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

## Installation

Install from the MagicMtn Registry.

```sh
magic provider install firecracker
```

On a cloud VM or CI runner, choose a host that exposes `/dev/kvm` through nested virtualization or use a remote sandbox provider such as Modal or E2B.

## Set up Linux

Use a Linux host with Firecracker, Python 3.9+ with pidfd support, OpenSSH, and `resize2fs` from e2fsprogs. The server user needs read/write access to `/dev/kvm` and `/dev/net/tun`.

Choose one setup and save it in `~/.config/magicmtn/firecracker.json`.

- [Prepare Canonical from a local Docker image](USAGE.md#prepare-canonical-from-a-local-docker-image) for one VM at a time. Supply a Firecracker kernel and the image digest. The provider creates the ext4 disk, sets up SSH, and finds the TAP interface. Use the optional [network helper](setup-tap.sh) to create a host-only link.
- [Use your own disks and network slots](USAGE.md#host-and-guest-configuration) for custom images, guest users, or concurrent VMs.

Start MagicMtn on the configured host.

```sh
magic server start
```

## Run a sandbox

In another terminal, prepare Canonical and create a computer.

```sh
magic images prepare canonical --provider firecracker
sandbox_id=$(magic computer new --provider firecracker)
magic computer exec "$sandbox_id" -- /bin/echo hello
magic computer terminate "$sandbox_id" --yes
```

The command prints `hello` from inside the VM. Terminating the computer deletes its private disk and releases the network slot.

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

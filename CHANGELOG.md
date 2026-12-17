# Changelog

## [0.5.0](https://github.com/useMagicMtn/provider-firecracker/releases/tag/v0.5.0) – 2026-12-17

- Check KVM access, host tools, network interfaces, SSH files, memory, and disk space before starting a microVM.
- Prepare a reusable ext4 disk and SSH keys from a local Canonical Docker image and a compatible Linux kernel.
- Discover the TAP interface by address and provide an optional setup script for host-only networking.

## [0.4.1](https://github.com/useMagicMtn/provider-firecracker/releases/tag/v0.4.1) – 2026-12-16

- Build from a standalone checkout using the published MagicMtn SDK and provider framework 0.1.0.
- Select CPU, RAM, and disk resources for Firecracker microVMs.
- Reject unsupported network restrictions before launching a microVM.

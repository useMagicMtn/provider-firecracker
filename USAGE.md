# Firecracker provider usage

## Prepare Canonical from a local Docker image

Use this setup for one Linux microVM at a time. Install the [host prerequisites](README.md#set-up-linux), iproute2, and Docker. Use a trusted Docker daemon that the server user can access. Allow access to Alpine package repositories during preparation. Reserve at least 8 GiB for the template and a VM copy, plus Docker working space.

### Connect the host and guest

Use an unused TAP interface with address `172.16.0.1/30` on the host. The provider finds it by address and checks the interface type, link state, and permissions. The guest uses `172.16.0.2`.

To create the link, download and review [setup-tap.sh](setup-tap.sh). Run it as the user who starts MagicMtn, using sudo for the script only.

```sh
sudo sh setup-tap.sh "$(id -un)"
```

The script creates `magic-tap0` and assigns it to that user. It leaves forwarding, NAT, and firewall rules unchanged. For outbound access, configure routing and a reachable DNS resolver for the guest. After a host reboot, recreate the link. To remove a link you created with the script, terminate the VM first, then run `sudo ip tuntap del dev magic-tap0 mode tap`.

### Select the kernel and image

Use a [Firecracker-compatible Linux kernel](https://github.com/firecracker-microvm/firecracker/blob/main/docs/rootfs-and-kernel-setup.md) for your host architecture. Choose an uncompressed ELF `vmlinux` on x86_64 or `Image` on arm64. The kernel needs built-in ext4, virtio block and network drivers, and devtmpfs.

```sh
magic --local images list --format json
```

Find Canonical's `linux/amd64` or `linux/arm64` manifest for this host. Replace `YOUR_DIGEST` with the 64 hexadecimal characters after `sha256:`. Pull that exact image into the server user's Docker daemon.

```sh
docker pull ghcr.io/usemagicmtn/canonical@sha256:YOUR_DIGEST
```

Save the same reference and the absolute kernel path in `~/.config/magicmtn/firecracker.json`. Set `dns` to a resolver accessible from the guest. It defaults to the host at `172.16.0.1`.

```json
{
  "canonical": {
    "kernel": "/home/alice/vms/vmlinux",
    "reference": "ghcr.io/usemagicmtn/canonical@sha256:YOUR_DIGEST",
    "dns": "172.16.0.1"
  }
}
```

MagicMtn looks for `firecracker` on the provider's executable path and stores VM files under `~/.local/share/magicmtn/firecracker`. You can override these locations with the top-level `firecracker` and `state_dir` fields.

### Prepare and run

Run `magic server start` on the host. In a second terminal, [prepare Canonical and run a sandbox](README.md#run-a-sandbox). On first preparation, the provider runs the local image in a temporary Docker container, adds OpenSSH and GNU Coreutils, and creates a 4 GiB ext4 template. It generates a client key and pins the guest host key for root access over SSH. Keep the state directory private and preserve it across restarts.

Each VM boots a writable copy. Keep the kernel, DNS setting, and image reference stable while the preparation is in use. To choose your own network, guest user, or SSH keys, use the explicit configuration below.

## Host and guest configuration

For prebuilt disks, save a private JSON file at `~/.config/magicmtn/firecracker.json`. Use `images` and `slots` together in place of the top-level `canonical` setting.

```json
{
  "firecracker": "/usr/local/bin/firecracker",
  "state_dir": "/home/alice/.local/share/magicmtn/firecracker",
  "images": {"canonical": {
    "kernel": "/home/alice/vms/vmlinux",
    "rootfs": "/home/alice/vms/canonical.ext4",
    "reference": "ghcr.io/usemagicmtn/canonical@sha256:YOUR_CANONICAL_MANIFEST_DIGEST",
    "platform": "linux/amd64"
  }},
  "slots": [{
    "tap": "magic-tap0", "mac": "06:00:00:00:00:01", "guest_ip": "172.16.0.2",
    "ssh_key": "/home/alice/vms/id_ed25519", "known_hosts": "/home/alice/vms/known_hosts",
    "user": "root",
    "boot_args": "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda rw ip=172.16.0.2::172.16.0.1:255.255.255.0::eth0:off"
  }]
}
```

Replace these paths and addresses with your prepared host configuration. Keep `state_dir` absolute and short enough for the VM's Unix API socket path. Use a separate state directory per host user and provider configuration; preserve it across runner restarts. Keep configuration, private keys, and VM state out of source control.

Prepare each TAP interface and any outbound routing/NAT on the host before use. Give each slot a distinct TAP interface, MAC address, and guest IP. Configure the guest's network, DNS, SSH authorized keys, and the corresponding trusted host key in `known_hosts`. The provider uses strict host key checking and does not enroll keys automatically. `user` defaults to `root` when omitted.

Install `resize2fs` from e2fsprogs on the host for resource-selected computers. Request a disk at least as large as the prepared ext4 image. Each computer gets a private copy resized to its elected disk capacity.

## Prepare Canonical

For a prebuilt disk, match the configured image to the local catalog.

Read the Canonical manifests for your installation:

```sh
magic --local images list --format json
```

Set `images.canonical.reference` to the Canonical repository and digest for your Linux host's architecture, joined as `REPOSITORY@DIGEST`. Set `platform` to the corresponding `linux/amd64` or `linux/arm64` value. Use the kernel and ext4 root filesystem you prepared from that Canonical image. Include Python 3, Pi, `/opt/magicmtn/runtime`, and a writable `/computer` directory in the guest, along with SSH and GNU Coreutils `timeout`.

Start MagicMtn as the user who owns the configuration.

```sh
magic server start
```

In another terminal, prepare the default image:

```sh
magic images prepare canonical --provider firecracker
```

Preparation selects the host platform, validates the configured image reference, readable kernel, and ext4 filesystem, and returns the mapping MagicMtn saves for new sandboxes. Preparation reads the existing host configuration; prepare the kernel, root filesystem, SSH keys, and network slots before running it. Keep each prepared kernel and root filesystem unchanged while its image mapping is in use.

## Explicit image mappings

If you run the provider through an SDK host, you can set a custom configuration path and map exact OCI image references to image labels in the provider environment.

```sh
export MAGICMTN_FIRECRACKER_CONFIG=/home/alice/.config/magicmtn/firecracker.json
export MAGICMTN_FIRECRACKER_IMAGES='{"registry.example/sandbox@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef":"canonical"}'
```

MagicMtn sends templates as `image:<OCI reference>|<session UUID>`. The provider looks up the image reference and starts the prepared kernel/rootfs; it does not pull that OCI image or verify the rootfs against its digest. The operator must ensure the prepared filesystem contains the matching workload. Preserve image mappings for sessions and releases still in use.

The guest needs a working SSH server, a shell, and GNU Coreutils `timeout` with support for `-k`. Include the MagicMtn sandbox agent and all of its dependencies for Pi sessions. Creation waits up to 60 seconds for successful SSH execution of `true`; it does not verify agent readiness or workspace permissions. Validate those separately in a real session.

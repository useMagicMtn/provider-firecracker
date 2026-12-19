"""One invocation per RPC; durable state and an allocation lock span runner restarts."""
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import platform
import re
from pathlib import Path
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid


class ProviderFailure(RuntimeError):
    def __init__(self, message, reason='runtime_failed', action='Inspect the VM state and host prerequisites before retrying; the operation may have taken effect.', status=None):
        super().__init__(message)
        self.reason, self.action, self.status = reason, action, status


class ConfigurationFailure(ProviderFailure, ValueError):
    def __init__(self, message):
        super().__init__(message, 'configuration_invalid', 'Correct the prepared image, host configuration, or request described by this diagnostic before retrying.')


def failure(error, operation):
    reason, message, action, status, code = 'runtime_failed', 'Firecracker runtime operation failed', 'Inspect VM state, host prerequisites, and provider configuration before retrying.', None, 'upstream_unavailable'
    if isinstance(error, ProviderFailure):
        reason, message, action, status = error.reason, str(error), error.action, error.status
        if reason == "configuration_invalid": code = "invalid_request"
    elif isinstance(error, PermissionError):
        reason, message, action = 'permission_denied', 'Firecracker host access was denied', 'Check KVM, TAP, kernel/rootfs, SSH key, and state-directory permissions for the provider user.'
    elif isinstance(error, FileNotFoundError):
        reason, message, action = 'prerequisite_missing', 'A Firecracker host prerequisite was not found', 'Check Python, Firecracker, OpenSSH, configured files, and the private state directory.'
    elif isinstance(error, (ValueError, KeyError, TypeError)):
        reason, message, action, code = 'configuration_invalid', 'Firecracker configuration or request is invalid', 'Validate the configuration JSON, prepared image mapping, canonical sandbox ID, and execution limits.', 'invalid_request'
    elif isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        reason, message, action = 'runtime_timeout', 'Firecracker runtime deadline expired', 'Inspect the VM process and guest connectivity; do not automatically replay commands.'
    context = {'operation': operation} if operation in ('prepare_image','create','status','terminate','exec') else {}
    diagnostics = dict(reason=reason, action=action, context=context)
    if status is not None: diagnostics['upstream_status'] = status
    return {'failure': {'error': dict(code=code, retryable=False, message=message), 'diagnostics': diagnostics}}


def identity(pid):
    try:
        # comm may contain spaces and parentheses.
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return None if fields[0] == 'Z' else fields[19]
    except FileNotFoundError:
        return None


def alive(record):
    return identity(record['pid']) == record['start']


def stop(record):
    # pidfd avoids signalling a recycled PID between inspection and signalling.
    try:
        fd = os.pidfd_open(record['pid'])
    except ProcessLookupError:
        return
    try:
        if alive(record):
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            if not select.select([fd], [], [], 5)[0]:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
                if not select.select([fd], [], [], 5)[0]:
                    raise ProviderFailure('VM did not stop; retain state for cleanup')
    finally:
        os.close(fd)


class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(5)
        self.sock.connect(self.host)


def api(path, route, body):
    conn = UnixHTTP(str(path))
    try:
        conn.request('PUT', route, json.dumps(body), {'Content-Type': 'application/json'})
        response = conn.getresponse()
        data = response.read()
        if response.status != 204:
            raise ProviderFailure('Firecracker API rejected the VM configuration', 'api_rejected', 'Check the kernel, rootfs, machine configuration, and prepared TAP interface.', response.status)
    finally:
        conn.close()


def ssh(record, argv, timeout, limit):
    slot = record['slot']
    command = ['ssh', '-F', '/dev/null', '-i', slot['ssh_key'], '-o', 'IdentitiesOnly=yes',
               '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
               '-o', 'ConnectTimeout=5', '-o', 'UserKnownHostsFile=' + slot['known_hosts'],
               '--', slot.get('user', 'root') + '@' + slot['guest_ip'], 'cd /computer && exec ' + shlex.join(argv)]
    start = time.monotonic()
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = bytearray(), bytearray()
    streams = {child.stdout: bytearray(), child.stderr: bytearray()}
    truncated = False
    timed_out = False
    try:
        while (streams or child.poll() is None) and time.monotonic() - start < timeout:
            ready, _, _ = select.select(list(streams), [], [], min(.1, timeout))
            for stream in ready:
                chunk = os.read(stream.fileno(), 4096)
                if not chunk:
                    streams.pop(stream)
                    continue
                target = out if stream == child.stdout else err
                keep = max(0, limit - len(out) - len(err))
                target.extend(chunk[:keep])
                truncated |= len(chunk) > keep
        timed_out = bool(streams) or child.poll() is None
    finally:
        if timed_out:
            child.kill()
        child.wait(timeout=5)
        child.stdout.close()
        child.stderr.close()
    return {'stdout': out.decode(errors='replace'), 'stderr': err.decode(errors='replace'),
            'exit_code': None if timed_out else child.returncode, 'timed_out': timed_out or child.returncode in (124, 137),
            'truncated': truncated, 'elapsed_ms': int((time.monotonic() - start) * 1000)}


def resize_rootfs(path, disk_gib):
    size = disk_gib * (1 << 30)
    if not 5 <= disk_gib <= 100 or path.stat().st_size > size:
        raise ConfigurationFailure('requested disk cannot hold the prepared root filesystem')
    # Only grow the private copy. The prepared template remains immutable.
    with path.open('r+b') as disk:
        disk.truncate(size)
    subprocess.run(['resize2fs', str(path)], check=True, capture_output=True, timeout=120)


def require_tool(command, package):
    if not command or not shutil.which(command):
        raise ProviderFailure(
            f'{package} executable is unavailable', 'prerequisite_missing',
            f'Install {package} and check the executable path for the provider user.')


def check_resources(root, ram_mib, disk_bytes):
    if shutil.disk_usage(root).free < disk_bytes:
        raise ProviderFailure('Insufficient space for the VM disk', 'capacity_exhausted',
                              'Free space on the state directory filesystem or select a smaller image.')
    for line in Path('/proc/meminfo').read_text().splitlines():
        if line.startswith('MemAvailable:') and int(line.split()[1]) < ram_mib * 1024:
            raise ProviderFailure('Insufficient available memory for the VM', 'capacity_exhausted',
                                  'Free host memory or select a smaller computer.')


def check_tap(name):
    if not isinstance(name, str) or name not in (interface for _, interface in socket.if_nameindex()):
        raise ConfigurationFailure('Configured TAP interface is missing. Create it on the provider host.')
    interface = Path('/sys/class/net') / name
    try:
        flags = int((interface / 'tun_flags').read_text(), 0)
        up = int((interface / 'flags').read_text(), 0) & 1
        owner = int((interface / 'owner').read_text())
        group = int((interface / 'group').read_text())
    except (ValueError, OSError) as error:
        raise ConfigurationFailure('Cannot inspect TAP settings. Check the interface type and sysfs access.') from error
    if not (flags & 0x0002) or not up:  # IFF_TAP
        raise ConfigurationFailure('The network slot needs a TAP interface in the UP state.')
    if os.geteuid() != 0 and (owner not in (-1, os.geteuid()) or
                              group not in (-1, os.getegid(), *os.getgroups())):
        raise ConfigurationFailure('Grant the provider user access to the configured TAP owner and group.')


def check_host(config, root):
    require_tool(config.get('firecracker'), 'Firecracker')
    require_tool('ssh', 'OpenSSH client')
    require_tool('resize2fs', 'resize2fs (e2fsprogs)')
    if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
        raise ConfigurationFailure('Use Linux with Python 3.9+ supporting pidfd_open and pidfd_send_signal.')
    if len(os.fsencode(root / ('x' * 36) / 'api.sock')) >= 108:
        raise ConfigurationFailure('Use a shorter state_dir to fit the Firecracker Unix socket path.')
    if not os.access('/dev/net/tun', os.R_OK | os.W_OK):
        raise ConfigurationFailure('Grant the provider user read/write access to /dev/net/tun.')


def check_slots(config):
    if not isinstance(config.get('slots'), list) or not config['slots']:
        raise ConfigurationFailure('Configure at least one TAP network slot.')
    for key in ('tap', 'mac', 'guest_ip'):
        values = [slot.get(key) for slot in config['slots']]
        if not all(values) or len(set(values)) != len(values):
            raise ConfigurationFailure(f'Give each network slot a distinct {key}.')
    for slot in config['slots']:
        check_tap(slot['tap'])
        if not slot.get('boot_args'):
            raise ConfigurationFailure('Set boot_args for each TAP network slot.')


def check_keys(slots):
    for slot in slots:
        for key in ('ssh_key', 'known_hosts'):
            path = Path(slot.get(key, ''))
            if not path.is_file() or not os.access(path, os.R_OK) or not path.stat().st_size:
                raise ConfigurationFailure(f'Configure a readable, nonempty {key} file for each network slot.')
            if key == 'ssh_key' and path.stat().st_uid == os.geteuid() and path.stat().st_mode & 0o077:
                raise ConfigurationFailure('Restrict the SSH private key to its owner so OpenSSH can use it.')


# Run only in the pinned local Canonical container. The only stdout is the disk.
BUILD_DISK = r"""
set -eu
exec 3>&1 1>&2
cd /
mkdir -p /root/.ssh
chmod 700 /root/.ssh
read -r key
printf '%s\n' "$key" > /root/.ssh/authorized_keys
cat > /guest_key
chmod 600 /guest_key
apk add --no-cache openssh-server coreutils e2fsprogs
printf 'root:%s\n' "$(cat /proc/sys/kernel/random/uuid)" | chpasswd
cat > /init <<'INIT'
#!/bin/sh
set -eu
export PATH=/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# Kernels with CONFIG_DEVTMPFS_MOUNT populate /dev before starting init.
[ -c /dev/null ] || mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mkdir -p /dev/pts /run/sshd
mount -t devpts devpts /dev/pts
ip link set lo up
ip addr add 172.16.0.2/30 dev eth0
ip link set eth0 up
ip route add default via 172.16.0.1
exec /usr/sbin/sshd -D -e -f /dev/null -h /guest_key \
    -o AuthenticationMethods=publickey -o PermitRootLogin=prohibit-password
INIT
chmod 755 /init
mkdir /stage
for entry in /*; do
    case "$entry" in
        /stage) ;;
        /dev|/proc|/sys|/run) mkdir "/stage$entry" ;;
        *) cp -a "$entry" /stage/ ;;
    esac
done
printf 'nameserver %s\n' "$1" > /stage/etc/resolv.conf
mkfs.ext4 -q -F -d /stage /disk.ext4 4096M
cat /disk.ext4 >&3
"""


def discover_tap():
    require_tool('ip', 'iproute2')
    try:
        result = subprocess.run(['ip', '-j', '-4', 'addr', 'show'], capture_output=True,
                                timeout=5, check=True)
        matches = [item['ifname'] for item in json.loads(result.stdout)
                   if any(address.get('local') == '172.16.0.1' and address.get('prefixlen') == 30
                          for address in item.get('addr_info', []))]
    except (ValueError, KeyError, subprocess.SubprocessError) as error:
        raise ConfigurationFailure('Cannot inspect TAP addresses. Check iproute2 on the host.') from error
    if len(matches) != 1:
        raise ConfigurationFailure('Provide one TAP with 172.16.0.1/30. Run setup-tap.sh for a new network.')
    return matches[0]


def canonical_config(config, root):
    source = config['canonical']
    if not isinstance(source, dict):
        raise ConfigurationFailure('Set canonical to an object containing kernel and reference.')
    reference = source.get('reference', '')
    if not re.fullmatch(r'ghcr\.io/usemagicmtn/canonical@sha256:[0-9a-f]{64}', reference):
        raise ConfigurationFailure('Set canonical.reference to the exact Canonical repository and manifest digest.')
    if 'images' in config or 'slots' in config:
        raise ConfigurationFailure('Use either canonical or explicit images and slots in this configuration.')
    kernel = Path(source.get('kernel', ''))
    if not kernel.is_absolute() or not kernel.is_file() or not os.access(kernel, os.R_OK):
        raise ConfigurationFailure('Set canonical.kernel to a readable, absolute Firecracker kernel path.')
    try:
        dns = str(ipaddress.IPv4Address(source.get('dns', '172.16.0.1')))
    except ipaddress.AddressValueError as error:
        raise ConfigurationFailure('Set canonical.dns to a reachable IPv4 resolver address.') from error
    identity = hashlib.sha256(f'{reference} {dns} '.encode())
    identity.update(BUILD_DISK.encode())
    with kernel.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            identity.update(chunk)
    label = 'canonical-' + identity.hexdigest()
    directory = root / 'canonical' / label
    image = dict(reference=reference, kernel=str(directory / 'kernel'), rootfs=str(directory / 'rootfs.ext4'))
    slot = dict(tap=discover_tap(), guest_ip='172.16.0.2', mac='06:00:00:00:00:01',
                ssh_key=str(directory / 'id_ed25519'), known_hosts=str(directory / 'known_hosts'),
                user='root', boot_args='reboot=k panic=1 pci=off root=/dev/vda rw init=/init')
    return dict(config, canonical=dict(source, dns=dns), images={label: image}, slots=[slot])


def validate_disk(path):
    with path.open('rb') as rootfs:
        rootfs.seek(1024 + 56)
        if rootfs.read(2) != b'\x53\xef':
            raise ConfigurationFailure('prepared rootfs must contain an ext4 filesystem')


def build_canonical(source, directory, host_platform):
    if directory.exists():
        return
    kernel = Path(source.get('kernel', ''))
    with kernel.open('rb') as stream:
        header = stream.read(64)
    if host_platform == 'linux/amd64':
        compatible = header.startswith(b'\x7fELF\x02\x01') and header[18:20] == b'\x3e\x00'
    else:
        compatible = header[56:60] == b'ARM\x64'
    if not compatible:
        raise ConfigurationFailure('Use a Firecracker x86_64 ELF vmlinux or arm64 Image matching this host.')
    check_resources(directory.parent.parent, 1024, 8 << 30)
    require_tool('docker', 'Docker')
    require_tool('ssh-keygen', 'OpenSSH ssh-keygen')
    directory.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as temporary:
        stage = Path(temporary)
        shutil.copyfile(kernel, stage / 'kernel')
        try:
            for name in ('id_ed25519', 'guest_key'):
                subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(stage / name)],
                               check=True, capture_output=True, timeout=15)
        except subprocess.SubprocessError as error:
            raise ProviderFailure('Could not generate guest SSH keys', 'prerequisite_missing',
                                  'Check ssh-keygen and available disk space.') from error
        (stage / 'known_hosts').write_text('172.16.0.2 ' + (stage / 'guest_key.pub').read_text())
        keys = (stage / 'id_ed25519.pub').read_bytes() + (stage / 'guest_key').read_bytes()
        (stage / 'guest_key').unlink()
        disk = stage / 'rootfs.ext4'
        command = ['docker', 'run', '--pull=never', '--rm', '-i', '--platform', host_platform,
                   '--user', '0', '--entrypoint', '/bin/sh', source['reference'], '-c', BUILD_DISK, 'build', source['dns']]
        try:
            with disk.open('xb') as output:
                subprocess.run(command, input=keys, stdout=output, stderr=subprocess.DEVNULL,
                               timeout=300, check=True)
        except subprocess.SubprocessError as error:
            raise ProviderFailure('Canonical disk creation failed', 'image_build_failed',
                                  'Check Docker access, the local image digest, Alpine package access and disk space.') from error
        if disk.stat().st_size != 4 << 30:
            raise ConfigurationFailure('Incomplete Canonical disk. Check available storage.')
        validate_disk(disk)
        stage.rename(directory)


def prepare_image(images, config):
    architectures = {'x86_64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}
    architecture = architectures.get(platform.machine())
    if architecture is None:
        raise ConfigurationFailure('unsupported Firecracker host architecture')
    host_platform = 'linux/' + architecture
    image = images.get(host_platform)
    if not isinstance(image, dict):
        raise ConfigurationFailure('image has no manifest for ' + host_platform)
    repository, digest = image.get('repository'), image.get('digest')
    if not isinstance(repository, str) or not repository or not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise ConfigurationFailure('an immutable OCI image reference is required')
    reference = repository + '@' + digest
    mapping = json.loads(os.environ.get('MAGICMTN_FIRECRACKER_IMAGES', '{}'))
    if not isinstance(mapping, dict):
        raise ConfigurationFailure('image mappings must be a JSON object')
    definitions = config.get('images', {})
    label = mapping.get(reference)
    if label is None:
        matches = [name for name, definition in definitions.items()
                   if definition.get('reference') == reference]
        if len(matches) != 1:
            raise ConfigurationFailure('configure one prepared kernel/rootfs with the requested image reference')
        label = matches[0]
    if not isinstance(label, str) or not label or len(label) > 512 or label not in definitions:
        raise ConfigurationFailure('image mapping must name a configured prepared image')
    definition = definitions[label]
    if definition.get('reference', reference) != reference:
        raise ConfigurationFailure('prepared image reference differs from the requested digest')
    if definition.get('platform', host_platform) != host_platform:
        raise ConfigurationFailure('prepared image platform differs from the host')
    if 'canonical' in config:
        build_canonical(config['canonical'], Path(definition['rootfs']).parent, host_platform)
    for name in ('kernel', 'rootfs'):
        path = Path(definition[name])
        if not path.is_absolute() or not path.is_file() or not os.access(path, os.R_OK):
            raise ConfigurationFailure('prepared ' + name + ' must be an absolute, readable file')
    validate_disk(Path(definition['rootfs']))
    mapping[reference] = label
    return {'image': image, 'platform': host_platform, 'artifact': label,
            'configuration': {'MAGICMTN_FIRECRACKER_IMAGES': json.dumps(mapping)}}


def check_kvm():
    # Linux KVM_GET_API_VERSION queries the device without creating a VM.
    kvm_get_api_version = 0xAE00
    try:
        with open('/dev/kvm', 'r+b', buffering=0) as device:
            version = fcntl.ioctl(device.fileno(), kvm_get_api_version)
    except FileNotFoundError as error:
        raise ProviderFailure(
            'Firecracker requires /dev/kvm, which is missing on this host',
            'kvm_unavailable',
            'Enable KVM on the Linux host. On a cloud VM or CI runner, choose a host with nested virtualization or use a remote sandbox provider.',
        ) from error
    except PermissionError as error:
        raise ProviderFailure(
            'Access to /dev/kvm was denied',
            'kvm_unavailable',
            'Grant the provider user read/write access to /dev/kvm and allow KVM device access in the runner.',
        ) from error
    except OSError as error:
        raise ProviderFailure(
            'Firecracker could not query /dev/kvm',
            'kvm_unavailable',
            'Check the Linux KVM modules and verify that the host exposes a working KVM device.',
        ) from error
    if version != 12:
        raise ProviderFailure(
            'Incompatible KVM API version',
            'kvm_unavailable',
            'Use a Linux host with KVM API version 12.',
        )


def dispatch(request, config, root):
    op = request['op']
    if op in ('prepare_image', 'create'):
        check_host(config, root)
        if 'canonical' in config:
            config = canonical_config(config, root)
        check_slots(config)
    if op == 'prepare_image':
        result = prepare_image(request['images'], config)
        check_keys(config['slots'])
        disk = Path(config['images'][result['artifact']]['rootfs'])
        check_resources(root, 1024, disk.stat().st_size)
        return result
    if op == 'create':
        template = request['template'].removeprefix('image:').split('|', 1)[0]
        mapping = json.loads(os.environ.get('MAGICMTN_FIRECRACKER_IMAGES', '{}'))
        image = config['images'].get(mapping.get(template))
        if not image or image.get('reference', template) != template:
            raise ConfigurationFailure('Prepare the requested image for this Firecracker configuration before creating a VM.')
        used = {json.loads(p.read_text())['slot']['tap'] for p in root.glob('*/record.json')}
        slot = next((s for s in config['slots'] if s['tap'] not in used), None)
        if slot is None:
            raise ProviderFailure('No free prepared network slots', 'capacity_exhausted', 'Terminate unused sandboxes and confirm process cleanup before reusing a slot.')
        check_keys([slot])
        size = Path(image['rootfs']).stat().st_size
        if 'disk_gib' in request and size > request['disk_gib'] << 30:
            raise ConfigurationFailure('requested disk cannot hold the prepared root filesystem')
        check_resources(root, request.get('ram_mib', 2048), size)
        directory = root / str(uuid.uuid4())
        directory.mkdir(mode=0o700)
        record = None
        try:
            shutil.copyfile(image['rootfs'], directory / 'rootfs.ext4')
            if 'disk_gib' in request:
                resize_rootfs(directory / 'rootfs.ext4', request['disk_gib'])
            sock = directory / 'api.sock'
            with (directory / 'console.log').open('wb') as log:
                child = subprocess.Popen([config['firecracker'], '--api-sock', str(sock)],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
            record = {'pid': child.pid, 'start': identity(child.pid), 'slot': slot}
            if record['start'] is None:
                raise ProviderFailure('Firecracker exited during launch')
            (directory / 'record.json').write_text(json.dumps(record))
            for _ in range(100):
                if sock.exists():
                    break
                if not alive(record):
                    raise ProviderFailure('Firecracker exited during launch')
                time.sleep(.05)
            api(sock, '/machine-config', {'vcpu_count': request.get('vcpu', 2), 'mem_size_mib': request.get('ram_mib', 2048)})
            api(sock, '/boot-source', {'kernel_image_path': image['kernel'], 'boot_args': slot['boot_args']})
            api(sock, '/drives/rootfs', {'drive_id': 'rootfs', 'path_on_host': str(directory / 'rootfs.ext4'), 'is_root_device': True, 'is_read_only': False})
            api(sock, '/network-interfaces/eth0', {'iface_id': 'eth0', 'host_dev_name': slot['tap'], 'guest_mac': slot['mac']})
            api(sock, '/actions', {'action_type': 'InstanceStart'})
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if not alive(record):
                    raise ProviderFailure('VM exited before SSH became ready')
                if ssh(record, ['true'], 5, 1024)['exit_code'] == 0:
                    break
                time.sleep(.5)
            else:
                raise ProviderFailure('guest SSH did not become ready; check network and known_hosts')
            return {'provider_id': directory.name, 'status': 'running', 'create_time_ms': int(time.time()*1000), 'metadata': {'image': template}}
        except BaseException:
            if record is not None:
                stop(record)
            shutil.rmtree(directory)
            raise
    directory = root / str(uuid.UUID(request['id']))
    path = directory / 'record.json'
    if not path.exists():
        if op == 'status':
            return 'missing'
        if op == 'terminate':
            return None
        raise ProviderFailure('sandbox missing')
    record = json.loads(path.read_text())
    if op == 'status':
        return 'running' if alive(record) else 'stopped'
    if op == 'terminate':
        stop(record)
        shutil.rmtree(directory)
        return None
    if op == 'exec':
        if not alive(record):
            raise ProviderFailure('sandbox is stopped')
        timeout = request['timeout_ms']
        limit = request['max_output_bytes']
        if not 1 <= timeout <= 30000 or not 1 <= limit <= 1048576:
            raise ConfigurationFailure('invalid execution limits')
        # Guest timeout also bounds the remote process after an SSH disconnect.
        return ssh(record, ['timeout', '-k', '1', str(timeout/1000), request['command'], *request['args']], timeout/1000 + 1, limit)
    raise ConfigurationFailure('unknown operation')


def main():
    os.umask(0o077)
    request = {}
    try:
        request = json.load(sys.stdin)
        if request.get('op') in ('create', 'prepare_image'):
            check_kvm()
        path = Path(os.environ.get('MAGICMTN_FIRECRACKER_CONFIG', '~/.config/magicmtn/firecracker.json')).expanduser()
        if not path.is_absolute() or not path.is_file():
            raise ConfigurationFailure('Create ~/.config/magicmtn/firecracker.json or set MAGICMTN_FIRECRACKER_CONFIG to its absolute path.')
        config = json.loads(path.read_text())
        if 'canonical' in config:
            config.setdefault('firecracker', 'firecracker')
            config.setdefault('state_dir', str(Path.home() / '.local/share/magicmtn/firecracker'))
        root = Path(config['state_dir'])
        if not root.is_absolute():
            raise ConfigurationFailure('state_dir must be absolute')
        try:
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as error:
            raise ConfigurationFailure('Use a private state_dir writable by the provider user.') from error
        with (root / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            print(json.dumps({'ok': dispatch(request, config, root)}))
    except Exception as error:
        print(json.dumps(failure(error, request.get('op') if isinstance(request, dict) else None)))


if __name__ == '__main__':
    main()

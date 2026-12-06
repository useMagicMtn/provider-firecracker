"""One invocation per RPC; durable state and an allocation lock span runner restarts."""
import fcntl
import http.client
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
               '--', slot.get('user', 'root') + '@' + slot['guest_ip'], shlex.join(argv)]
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
    for name in ('kernel', 'rootfs'):
        path = Path(definition[name])
        if not path.is_absolute() or not path.is_file() or not os.access(path, os.R_OK):
            raise ConfigurationFailure('prepared ' + name + ' must be an absolute, readable file')
    with Path(definition['rootfs']).open('rb') as rootfs:
        rootfs.seek(1024 + 56)
        if rootfs.read(2) != b'\x53\xef':
            raise ConfigurationFailure('prepared rootfs must contain an ext4 filesystem')
    mapping[reference] = label
    return {'image': image, 'platform': host_platform, 'artifact': label,
            'configuration': {'MAGICMTN_FIRECRACKER_IMAGES': json.dumps(mapping)}}


def dispatch(request, config, root):
    op = request['op']
    if op == 'prepare_image':
        return prepare_image(request['images'], config)
    if op == 'create':
        if not os.access('/dev/kvm', os.R_OK | os.W_OK):
            raise ProviderFailure('KVM access is unavailable', 'kvm_unavailable', 'Use a Linux KVM host and grant the provider user read/write access to /dev/kvm.')
        template = request['template'].removeprefix('image:').split('|', 1)[0]
        mapping = json.loads(os.environ.get('MAGICMTN_FIRECRACKER_IMAGES', '{}'))
        image = config['images'][mapping[template]]
        used = {json.loads(p.read_text())['slot']['tap'] for p in root.glob('*/record.json')}
        slot = next((s for s in config['slots'] if s['tap'] not in used), None)
        if slot is None:
            raise ProviderFailure('No free prepared network slots', 'capacity_exhausted', 'Terminate unused sandboxes and confirm process cleanup before reusing a slot.')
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
        config = json.loads(Path(os.environ['MAGICMTN_FIRECRACKER_CONFIG']).read_text())
        root = Path(config['state_dir'])
        if not root.is_absolute():
            raise ConfigurationFailure('state_dir must be absolute')
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (root / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            print(json.dumps({'ok': dispatch(request, config, root)}))
    except Exception as error:
        print(json.dumps(failure(error, request.get('op') if isinstance(request, dict) else None)))


if __name__ == '__main__':
    main()

import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_runtime import runtime


class HostTests(unittest.TestCase):
    def test_missing_tool(self):
        with patch.object(runtime.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(runtime.ProviderFailure, 'Firecracker'):
                runtime.check_host({'firecracker': '/missing'}, Path('/state'))

    def test_permissions_and_capacity(self):
        with self.assertRaisesRegex(runtime.ConfigurationFailure, 'ssh_key'):
            runtime.check_keys([{}])
        with patch.object(runtime.shutil, 'disk_usage', return_value=Mock(free=100)):
            with self.assertRaisesRegex(runtime.ProviderFailure, 'space'):
                runtime.check_resources('/state', 1024, 101)
            with patch.object(Path, 'read_text', return_value='MemAvailable: 128 kB'):
                with self.assertRaisesRegex(runtime.ProviderFailure, 'memory'):
                    runtime.check_resources('/state', 1024, 99)

    def test_discover_only_one_address_match(self):
        link = {'ifname': 'chosen', 'addr_info': [{'local': '172.16.0.1', 'prefixlen': 30}]}
        with patch.object(runtime, 'require_tool'), patch.object(runtime.subprocess, 'run') as run:
            run.return_value.stdout = json.dumps([{'ifname': 'other'}, link])
            self.assertEqual(runtime.discover_tap(), 'chosen')
            for links in ([], [link, link]):
                run.return_value.stdout = json.dumps(links)
                with self.assertRaisesRegex(runtime.ConfigurationFailure, 'setup-tap'):
                    runtime.discover_tap()

    def test_tap_type_state_and_ownership(self):
        fields = dict(tun_flags='0x1002', flags='0x1', owner='1000', group='-1')
        with (
            patch.object(runtime.socket, 'if_nameindex', return_value=[(2, 'tap0')]),
            patch.object(runtime.os, 'geteuid', return_value=1000),
            patch.object(Path, 'read_text', lambda path: fields[path.name]),
        ):
            runtime.check_tap('tap0')
            with self.assertRaisesRegex(runtime.ConfigurationFailure, 'missing'):
                runtime.check_tap('../tap0')
            for field, value in [('tun_flags', '1'), ('flags', '0'), ('owner', '42')]:
                with patch.dict(fields, {field: value}), self.assertRaises(runtime.ConfigurationFailure):
                    runtime.check_tap('tap0')

    def test_kvm_failure_precedes_preparation(self):
        with (
            patch.object(runtime.os, 'umask'),
            patch.object(runtime, 'check_kvm', side_effect=runtime.ProviderFailure('missing', 'kvm_unavailable')),
            patch.object(runtime, 'prepare_image') as prepare,
            patch.object(runtime.sys, 'stdin', io.StringIO('{"op":"prepare_image"}')),
            patch.object(runtime.sys, 'stdout', io.StringIO()) as output,
        ):
            runtime.main()
            self.assertEqual(json.loads(output.getvalue())['failure']['diagnostics']['reason'], 'kvm_unavailable')
            prepare.assert_not_called()


class CanonicalTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.kernel = self.root / 'vmlinux'
        self.kernel.write_bytes(b'\x7fELF\x02\x01' + bytes(12) + b'\x3e\x00' + bytes(44))
        self.image = dict(repository='ghcr.io/usemagicmtn/canonical', digest='sha256:' + 'a' * 64)
        self.reference = self.image['repository'] + '@' + self.image['digest']
        self.config = {'canonical': {'reference': self.reference, 'kernel': str(self.kernel)}}
        self.request = {'op': 'prepare_image', 'images': {'linux/amd64': self.image}}
        for context in (
            patch.object(runtime, 'check_resources'),
            patch.object(runtime, 'check_tap'),
            patch.object(runtime, 'check_host'),
            patch.object(runtime, 'require_tool'),
            patch.object(runtime, 'discover_tap', return_value='tap1'),
            patch.object(runtime.platform, 'machine', return_value='x86_64'),
            patch.dict(runtime.os.environ, MAGICMTN_FIRECRACKER_IMAGES='{}'),
        ):
            context.start()
            self.addCleanup(context.stop)

    def fake_run(self, argv, **options):
        if argv[0] == 'ssh-keygen':
            Path(argv[-1]).write_text('private ' + Path(argv[-1]).name)
            Path(argv[-1]).chmod(0o600)
            Path(argv[-1] + '.pub').write_text('public key\n')
            return
        self.assertEqual(argv[:2], ['docker', 'run'])
        self.assertIn('--pull=never', argv)
        self.assertIn(self.reference, argv)
        self.assertEqual(options['input'], b'public key\nprivate guest_key')
        output = options['stdout']
        output.seek(1080)
        output.write(b'\x53\xef')
        output.truncate(4 << 30)

    def prepare(self):
        return runtime.dispatch(self.request, self.config, self.root)

    def test_build_once_and_pin_guest_identity(self):
        with patch.object(runtime.subprocess, 'run', side_effect=self.fake_run) as run:
            result = self.prepare()
            self.assertEqual(self.prepare(), result)
            self.assertEqual(run.call_count, 3)
            folder = self.root / 'canonical' / result['artifact']
            self.assertEqual((folder / 'known_hosts').read_text(), '172.16.0.2 public key\n')
            self.assertEqual((folder / 'kernel').read_bytes(), self.kernel.read_bytes())
            self.assertFalse((folder / 'guest_key').exists())
            with patch.dict(runtime.os.environ, result['configuration']):
                self.config['canonical']['dns'] = '192.0.2.1'
                with self.assertRaisesRegex(runtime.ConfigurationFailure, 'Prepare'):
                    runtime.dispatch({'op': 'create', 'template': 'image:' + self.reference}, self.config, self.root)

    def test_prepared_configuration_reaches_firecracker_and_reserves_slot(self):
        with patch.object(runtime.subprocess, 'run', side_effect=self.fake_run):
            result = self.prepare()
        config = dict(self.config, firecracker='firecracker')
        request = {'op': 'create', 'template': 'image:' + self.reference + '|session'}
        def launch(argv, **kwargs):
            Path(argv[-1]).touch()
            return Mock(pid=42)
        with (
            patch.dict(runtime.os.environ, result['configuration']),
            patch.object(runtime.shutil, 'copyfile') as copy,
            patch.object(runtime.subprocess, 'Popen', side_effect=launch),
            patch.object(runtime, 'identity', return_value='123'),
            patch.object(runtime, 'api') as api,
            patch.object(runtime, 'ssh', return_value={'exit_code': 0}),
        ):
            sandbox = runtime.dispatch(request, config, self.root)
            record = json.loads((self.root / sandbox['provider_id'] / 'record.json').read_text())
            self.assertEqual(record['slot']['tap'], 'tap1')
            self.assertEqual(record['slot']['user'], 'root')
            folder = self.root / 'canonical' / result['artifact']
            self.assertEqual(copy.call_args.args[0], str(folder / 'rootfs.ext4'))
            boot = api.call_args_list[1].args[2]
            self.assertEqual(boot['kernel_image_path'], str(folder / 'kernel'))
            self.assertIn('init=/init', boot['boot_args'])
            with self.assertRaisesRegex(runtime.ProviderFailure, 'No free'):
                runtime.dispatch(request, config, self.root)
            copy.assert_called_once()

    def test_failure_leaves_no_partial_artifact_or_secrets(self):
        def fail(argv, **options):
            if argv[0] == 'docker':
                raise subprocess.CalledProcessError(1, argv, stderr=b'private message')
            self.fake_run(argv, **options)
        with patch.object(runtime.subprocess, 'run', side_effect=fail):
            with self.assertRaises(runtime.ProviderFailure) as failure:
                self.prepare()
            self.assertEqual(failure.exception.reason, 'image_build_failed')
            self.assertNotIn('private', str(failure.exception))
            self.assertEqual(list((self.root / 'canonical').iterdir()), [])

    def test_wrong_kernel_or_digest_never_runs_container(self):
        with patch.object(runtime.subprocess, 'run') as run:
            self.kernel.write_bytes(b'wrong')
            with self.assertRaisesRegex(runtime.ConfigurationFailure, 'ELF'):
                self.prepare()
            self.image['digest'] = 'sha256:' + 'b' * 64
            with self.assertRaisesRegex(runtime.ConfigurationFailure, 'requested image'):
                self.prepare()
            run.assert_not_called()

    def test_guest_init_skips_an_already_mounted_devtmpfs(self):
        init = runtime.BUILD_DISK.split("<<'INIT'\n")[1].split('mount -t proc')[0]
        # A duplicate mount fails on kernels that already populated /dev.
        script = 'mount() { exit 1; }\n' + init
        subprocess.run(['sh'], input=script, text=True, check=True)

    def test_build_script_syntax(self):
        subprocess.run(['sh', '-n'], input=runtime.BUILD_DISK, text=True, check=True)
        init = runtime.BUILD_DISK.split("<<'INIT'\n")[1].split('\nINIT\n')[0]
        subprocess.run(['sh', '-n'], input=init, text=True, check=True)


class NetworkHelperTests(unittest.TestCase):
    def test_conflicts_and_rollback(self):
        helper = Path(runtime.__file__).parents[1] / 'setup-tap.sh'
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            for tool, script in {
                'id': 'echo 0',
                'ip': """echo "$*" >> calls
case "$*" in
    "link show"*) [ "$MODE" = exists ] ;;
    *"route show"*"root"*) if [ "$MODE" = route ]; then echo occupied; fi ;;
    *"route show"*"match"*) echo 'default via 192.0.2.1'; if [ "$MODE" = overlap ]; then echo 172.16.0.0/16; fi ;;
    "link set"*) [ "$MODE" != fail ] ;;
esac""",
            }.items():
                path = directory / tool
                path.write_text('#!/bin/sh\n' + script + '\n')
                path.chmod(0o700)
            for mode in ('exists', 'route', 'overlap', 'fail', 'success'):
                calls = directory / 'calls'
                calls.write_text('')
                result = subprocess.run(['/bin/sh', str(helper), 'alice'], cwd=folder,
                                        env={'PATH': folder, 'MODE': mode}, capture_output=True)
                self.assertEqual(result.returncode == 0, mode == 'success')
                self.assertEqual('tuntap add' in calls.read_text(), mode in ('fail', 'success'))
                self.assertEqual('tuntap del' in calls.read_text(), mode == 'fail')

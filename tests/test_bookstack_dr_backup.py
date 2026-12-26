"""Local-only regression tests: python3 tests/test_bookstack_dr_backup.py -v"""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import unittest


RUNTIME = Path(__file__).resolve().parents[1] / 'lib/bookstack-dr-backup'
DATA = ['database.sql.gz.age', 'bookstack-files.tar.gz.age', 'metadata.json', 'checksums.sha256']
MARKER = 'COMPLETE.json'
SECRET = 'MOCK-PLAINTEXT-DO-NOT-RETAIN'

# All endpoint, credential, application and database interaction is stubbed.
# Store local object bytes under their exact key; journal every operation.
AWS = r'''
[[ $AWS_MAX_ATTEMPTS == 1 && $2 == https://storage.invalid ]]
if [[ $* == *'s3api head-bucket'* ]]; then
    echo BUCKET >> "$ROOT/log"
    case $CASE in
        bucket404) echo 'An error occurred (404) when calling the HeadBucket operation' >&2; exit 254 ;;
        hang) exec "$REAL_SLEEP" 15 ;;
    esac
    exit 0
elif [[ $* == *'s3api head-object'* ]]; then
    until [[ $1 == --key ]]; do shift; done
    action=HEAD
    key=$2
else
    [[ $* == *'s3 cp '* && ${!#} == s3://bucket/* ]]
    action=PUT
    key=${!#}
    key=${key#s3://bucket/}
    src=${@: -2:1}
fi
name=${key##*/}
obj=$ROOT/remote/$key
echo "$action $name" >> "$ROOT/log"
fail() { echo "$*" >&2; exit 254; }
if [[ $(grep -c "^$action $name$" "$ROOT/log") == 1 ]]; then
    case $CASE:$action:$name in
        late:HEAD:database.sql.gz.age) echo 'partial (403)'; fail 'An error occurred (404) when calling the HeadObject operation: Not Found' ;;
        transport:PUT:database.sql.gz.age)
            echo "$key" > "$ROOT/retry.key"
            cp "$src" "$ROOT/retry.payload"
            fail 'upload failed: Connection reset by peer' ;;
        transport:HEAD:metadata.json) fail 'An error occurred (503) when calling the HeadObject operation' ;;
        transport:PUT:checksums.sha256) fail 'Read timeout on endpoint URL: https://storage.invalid' ;;
    esac
fi
case $CASE:$action:$name in
    transport:PUT:database.sql.gz.age) [[ $(cat "$ROOT/retry.key") == "$key" ]]; cmp "$src" "$ROOT/retry.payload" ;;
    outage:HEAD:checksums.sha256) fail 'An error occurred (503) when calling the HeadObject operation' ;;
    missing:HEAD:database.sql.gz.age) fail 'An error occurred (404) when calling the HeadObject operation' ;;
    auth:HEAD:metadata.json|rotate_*:HEAD:metadata.json|lowered:HEAD:metadata.json) fail 'An error occurred (403) when calling the HeadObject operation: Forbidden' ;;
    mismatch:HEAD:metadata.json) echo 0; exit 0 ;;
    unknown:PUT:metadata.json) fail 'SSL validation failed' ;;
    lost:PUT:COMPLETE.json) fail 'Connection reset by peer' ;;
esac
if [[ $action == PUT ]]; then
    mkdir -p "${obj%/*}"
    cp "$src" "$obj"
    if [[ $CASE:$name == ack:COMPLETE.json ]]; then fail 'Connection reset by peer'; fi
else
    [[ -f $obj ]] || fail 'An error occurred (404) when calling the HeadObject operation'
    if [[ $CASE == late ]]; then echo 'CLI diagnostic' >&2; fi
    stat -c %s "$obj"
fi
'''


class Backup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.stage = self.root / 'staging'
        self.stage.mkdir(mode=0o700)
        self.failed = self.stage / '.bookstack-failed-v1'
        self.rollback = self.stage / '.bookstack-rollback-v1'
        self.app = self.root / 'app'
        for tree in ('public/uploads', 'storage/uploads', 'themes'):
            (self.app / tree).mkdir(parents=True)
            (self.app / tree / 'test.txt').write_text(SECRET)
        (self.app / '.env').write_text(SECRET)
        (self.app / 'version').write_text('mock-version')
        for name in ('recipient', 'profile', 'credentials'):
            file = self.root / name
            file.touch(mode=0o600)
        self.config = self.root / 'config'
        self.config.touch(mode=0o600)
        self.config.write_text('''
BOOKSTACK_ROOT="$ROOT/app"
STAGING_ROOT="$ROOT/staging"
LOCK_FILE="$ROOT/run/backup.lock"
AGE_RECIPIENT_FILE="$ROOT/recipient"
AWS_CONFIG_FILE="$ROOT/profile"
AWS_SHARED_CREDENTIALS_FILE="$ROOT/credentials"
SOURCE_APP_URL=https://example.invalid
S3_ENDPOINT_URL=https://storage.invalid
S3_BUCKET=bucket
S3_PREFIX=test
MIN_FREE_MIB=1
MAX_STAGING_MIB=80
''')
        self.env = dict(ROOT=str(self.root), BOOKSTACK_BACKUP_CONFIG=str(self.config),
                        PATH=f"{self.bin}:{os.environ['PATH']}", REAL_SLEEP=shutil.which('sleep'))
        self.mock('mysql', '''
case $* in
    *VERSION*) echo test ;;
    *collation*) echo utf8mb4 ;;
    *engine*) echo 0 ;;
    *) echo 1 ;;
esac''')
        self.mock('mysqldump', f'''
case $1 in
    --version|--help) echo mock ;;
    *) echo {SECRET} ;;
esac''')
        self.mock('rsync', '''
path=${@: -2:1}
mkdir -p "${!#}/${path#*/./}"
cp -R "$path/." "${!#}/${path#*/./}"''')
        self.mock('age', '''
if [[ $* != *--output* ]]; then exit 0; fi
if [[ ${!#} == *bookstack-files* ]]; then
    case $CASE in
        archive_fail) exit 1 ;;
        pause)
            touch "$ROOT/paused"
            while [[ ! -e $ROOT/release ]]; do "$REAL_SLEEP" 0.02; done ;;
    esac
fi
sha256sum > "${!#}"''')
        self.mock('aws', AWS)
        self.mock('hostname', 'echo local.invalid')
        self.mock('sleep', 'echo "SLEEP $1" >> "$ROOT/log"')
        self.mock('mv', f'''
{shlex.quote(shutil.which('mv'))} "$@"
case $CASE:$3:$4 in
    rotate_before:*failed-v1:*rollback-v1|rotate_after:*work-v1.*:*failed-v1|rotate_discard:*rollback-v1:*work-v1.*)
        kill -KILL "$PPID" ;;
esac''')
        self.mock('df', '''
echo 'Filesystem 1024-blocks Used Available Capacity Mounted'
if [[ $CASE == full ]]; then echo 'mock 80000 79999 1 99% /'; else echo 'mock 500000 0 500000 0% /'; fi''')
        self.mock('du', f'''
if [[ $CASE == overcap && $* == *work-v1* || $CASE == lowered && ( $* == *failed-v1* || $* == *rollback-v1* ) ]]; then
    echo 81921
else
    exec {shlex.quote(shutil.which('du'))} "$@"
fi''')
        self.log = self.root / 'log'

    def mock(self, name, code):
        path = self.bin / name
        path.write_text('#!/usr/bin/env bash\nset -euo pipefail\n' + code + '\n')
        path.chmod(0o700)

    def invoke(self, case='ok', success=True, args=()):
        self.log.write_text('')
        result = subprocess.run([RUNTIME, *args], env=dict(self.env, CASE=case),
                                capture_output=True, text=True, timeout=12)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        self.calls = self.log.read_text().splitlines()
        return result

    def scratch(self):
        return list(self.stage.glob('.bookstack-work-v1.*'))

    def retained_id(self):
        self.assertFalse(self.rollback.exists())
        self.assertEqual(self.scratch(), [])
        self.assertEqual(self.failed.stat().st_mode & 0o777, 0o700)
        self.assertEqual({p.name for p in self.failed.iterdir()}, {*DATA, '.owned'})
        for p in self.failed.iterdir():
            self.assertNotIn(SECRET.encode(), p.read_bytes())
        for line in (self.failed / 'checksums.sha256').read_text().splitlines():
            digest, name = line.split()
            self.assertEqual(digest, hashlib.sha256((self.failed / name).read_bytes()).hexdigest())
        return json.loads((self.failed / 'metadata.json').read_text())['backup_id']

    def test_success_order_and_marker(self):
        self.invoke(args=['--preflight'])
        self.assertEqual(self.calls, ['BUCKET'])
        self.invoke()
        self.assertEqual(self.calls, ['BUCKET'] + [f'{op} {name}' for name in DATA + [MARKER]
                                                   for op in ('PUT', 'HEAD')])
        marker, = (self.root / 'remote').rglob(MARKER)
        payload = json.loads(marker.read_text())
        self.assertEqual(payload['objects'], DATA)
        self.assertEqual(payload['backup_id'], marker.parent.name)
        self.assertEqual(payload['checksums_sha256'], hashlib.sha256((marker.parent / DATA[-1]).read_bytes()).hexdigest())
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_late_head_only(self):
        self.invoke('late')
        self.assertEqual(self.calls[1:5], ['PUT ' + DATA[0], 'HEAD ' + DATA[0], 'SLEEP 1', 'HEAD ' + DATA[0]])
        self.assertEqual(self.calls.count('PUT ' + DATA[0]), 1)

    def test_transient_http_reset_and_read_timeout(self):
        self.invoke('transport')
        self.assertEqual(self.calls.count('PUT ' + DATA[0]), 2)
        self.assertEqual(self.calls.count('HEAD metadata.json'), 2)
        self.assertEqual(self.calls.count('PUT checksums.sha256'), 2)

    def test_outage_rotates_one_package_then_next_run_succeeds(self):
        self.invoke('outage', False)
        self.assertEqual(self.calls.count('HEAD checksums.sha256'), 3)
        self.assertEqual([s for s in self.calls if s.startswith('SLEEP')], ['SLEEP 1', 'SLEEP 2'])
        self.assertNotIn('PUT ' + MARKER, self.calls)
        first = self.retained_id()
        self.invoke('missing', False)
        self.assertEqual(self.calls.count('PUT ' + DATA[0]), 1)
        self.assertEqual(self.calls.count('HEAD ' + DATA[0]), 3)
        self.assertFalse(list((self.root / 'remote').rglob(MARKER)))
        second = self.retained_id()
        self.assertNotEqual(first, second)
        self.invoke()
        self.assertEqual(second, self.retained_id())
        self.assertEqual(list(self.stage.iterdir()), [self.failed])

    def test_permanent_failures_do_not_retry_or_publish(self):
        for case in ('bucket404', 'auth', 'unknown', 'mismatch'):
            with self.subTest(case=case):
                self.invoke(case, False)
                self.assertFalse(any(s.startswith('SLEEP') for s in self.calls))
                self.assertNotIn('PUT ' + MARKER, self.calls)
                self.assertEqual(len(self.calls), len(set(self.calls)))
        self.env['VERIFY_REMOTE_SIZE'] = 'false'
        self.assertIn('VERIFY_REMOTE_SIZE must stay enabled', self.invoke(success=False).stderr)
        self.assertEqual(self.calls, [])

    def test_marker_lost_ack_vs_absent(self):
        self.invoke('ack')
        self.assertEqual(self.calls[-2:], ['PUT ' + MARKER, 'HEAD ' + MARKER])
        self.assertEqual(self.calls.count('PUT ' + MARKER), 1)
        result = self.invoke('lost', False)
        self.assertIn('inspect the remote prefix', result.stderr)
        self.assertEqual(self.calls.count('PUT ' + MARKER), 1)
        self.assertEqual(self.calls.count('HEAD ' + MARKER), 3)
        self.retained_id()
        self.invoke()

    def test_single_operation_deadline(self):
        self.env['S3_TIMEOUT_SECONDS'] = '1'
        self.invoke('missing', False)
        self.assertEqual(self.calls.count('HEAD ' + DATA[0]), 1)
        self.invoke('hang', False)
        self.assertEqual(self.calls, ['BUCKET'])

    def test_elapsed_run_deadline(self):
        # Advance Bash's elapsed clock at config load (after the cutoff is set).
        with self.config.open('a') as config:
            config.write('SECONDS=1681\n')
        self.assertIn('time budget exhausted', self.invoke(success=False).stderr)
        self.assertEqual(self.calls, [])

    def test_capacity_and_retention_opt_out(self):
        for case in ('full', 'overcap', 'archive_fail'):
            self.invoke(case, False)
            self.assertEqual(list(self.stage.iterdir()), [])
            self.assertFalse(any(s.startswith('PUT') for s in self.calls))
        self.invoke('auth', False)
        previous = self.retained_id()
        self.assertIn('new retention disabled', self.invoke('lowered', False).stderr)
        self.env['KEEP_FAILED_STAGING'] = 'false'
        self.invoke('auth', False)
        self.assertEqual(previous, self.retained_id())

    def test_legacy_unknown_and_symlinks_untouched(self):
        legacy = self.stage / '20251129T030000Z-0123456789abcdef.XYZZYX'
        legacy.mkdir()
        (legacy / 'evidence').write_text(SECRET)
        unknown = self.stage / '.bookstack-work-v1.abcdefghij'
        unknown.mkdir(mode=0o700)
        (unknown / '.owned').touch()
        (unknown / 'other').mkdir()
        (self.stage / '.bookstack-work-v1.0123456789').symlink_to(legacy)
        self.failed.symlink_to(legacy)
        self.invoke('auth', False)
        self.invoke()
        self.assertEqual((legacy / 'evidence').read_text(), SECRET)
        self.assertTrue(self.failed.is_symlink())
        self.assertTrue((unknown / 'other').is_dir())
        self.assertEqual(len(self.scratch()), 2)

    def test_signals_during_packaging_lock_and_recovery(self):
        self.log.touch()
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with subprocess.Popen([RUNTIME], env=dict(self.env, CASE='pause'),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    deadline = time.monotonic() + 6
                    while not (self.root / 'paused').exists():
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.02)
                    work, = self.scratch()
                    self.assertEqual((work / 'files/.env').read_text(), SECRET)
                    proc.send_signal(sig)
                    if sig == signal.SIGKILL:
                        self.assertEqual(proc.wait(timeout=3), -signal.SIGKILL)
                    # Even an orphaned archive child must keep FD 9 locked.
                    self.assertIn('holds', self.invoke(success=False).stderr)
                    self.assertTrue(work.exists())
                finally:
                    (self.root / 'release').touch()
                    proc.communicate(timeout=6)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(work.exists(), sig == signal.SIGKILL)
            (self.root / 'release').unlink()
            (self.root / 'paused').unlink()
        self.assertIn('Removing abandoned managed scratch', self.invoke().stderr)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_sigkill_mid_rotation(self):
        self.invoke('auth', False)
        for case in ('rotate_before', 'rotate_after', 'rotate_discard'):
            with self.subTest(case=case):
                before = self.retained_id()
                result = self.invoke(case, False)
                self.assertEqual(result.returncode, -signal.SIGKILL)
                survivor = self.rollback if case == 'rotate_before' else self.failed
                expected = json.loads((survivor / 'metadata.json').read_text())['backup_id']
                self.assertEqual(before == expected, case == 'rotate_before')
                inode = (survivor / DATA[0]).stat().st_ino
                self.invoke()
                self.assertEqual(self.retained_id(), expected)
                self.assertEqual((self.failed / DATA[0]).stat().st_ino, inode)
                self.assertEqual(list(self.stage.iterdir()), [self.failed])

    def test_unrecognized_or_overcap_rollback_not_adopted(self):
        self.invoke('auth', False)
        original = self.retained_id()
        self.failed.rename(self.rollback)
        self.assertIn('new retention disabled', self.invoke('lowered', False).stderr)
        self.assertEqual(list(self.stage.iterdir()), [self.rollback])
        (self.rollback / 'other').touch()
        self.assertIn('new retention disabled', self.invoke().stderr)
        self.assertEqual(list(self.stage.iterdir()), [self.rollback])
        (self.rollback / 'other').unlink()
        self.invoke(args=['--preflight'])
        self.assertEqual(self.retained_id(), original)

    def test_invalid_replacement_does_not_discard_rollback(self):
        self.invoke('auth', False)
        previous = self.retained_id()
        self.assertEqual(self.invoke('rotate_after', False).returncode, -signal.SIGKILL)
        (self.failed / DATA[0]).write_bytes(b'damaged')
        self.assertIn('new retention disabled', self.invoke('auth', False).stderr)
        self.assertEqual((self.failed / DATA[0]).read_bytes(), b'damaged')
        self.assertEqual(json.loads((self.rollback / 'metadata.json').read_text())['backup_id'], previous)
        self.invoke()
        self.assertEqual(set(self.stage.iterdir()), {self.failed, self.rollback})


if __name__ == '__main__':
    unittest.main()

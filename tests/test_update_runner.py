"""真实临时目录和数据库，仅替换进程/握手，不启动任何发行二进制文件。"""

from contextlib import closing, nullcontext
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from monitor import __version__
from monitor import update_helper as helper
from monitor import update_runner as runner
from monitor.store import Store
from monitor.update_feed import DownloadedUpdate
from monitor.update_handoff import HandoffError, candidate_probe, is_retired_folder, job_folder, mark
from monitor.update_install import UpdateInstallError, journal_path


def bundle_files(label):
    return {runner.APP_NAME: b'MZ' + label, '_internal/MT5Update.exe': b'MZ helper ' + label,
            '_internal/PySide6/plugins/platforms/qwindows.dll': b'platform', 'docs/首次使用.md': b'guide'}


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.root / 'local data'
        self.install = self.root / '程序目录'
        self.data.mkdir()
        for name, body in bundle_files(b'old').items():
            target = self.install / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        self.cache = self.data / 'updates' / 'cache'
        self.cache.mkdir(parents=True)
        self.token = 'a' * 32
        self.job = job_folder(self.data, self.token)
        self.bundled = self.install / '_internal' / runner.HELPER_NAME
        self.live = self.data / 'live.sqlite3'
        self.no_network = self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('不允许外部请求')))

    def runner_mocks(self):
        self.enterContext(patch('monitor.update_runner.bundled_helper', return_value=self.bundled))
        self.enterContext(patch('monitor.update_runner.public_key_bytes', return_value=bytes(32)))
        self.enterContext(patch('monitor.preferences.data_folder', return_value=self.data))
        self.verify = self.enterContext(patch('monitor.update_feed.verify_cached'))
        self.launch = self.enterContext(patch('monitor.update_runner.launch'))
        self.wait = self.enterContext(patch('monitor.update_runner.wait_for'))

    def test_start_install_copies_helper_outside_install_and_only_goes_after_ready(self):
        self.runner_mocks()
        def ready(job, name, timeout, process):
            self.assertEqual(name, 'ready')
            self.assertGreater(timeout, 0)
            self.assertIs(process, self.launch.return_value)
            self.assertFalse((job / 'go').exists())
            mark(job, 'ready')
        self.wait.side_effect = ready
        runner.start_install(self.data, '9.0.0')
        self.verify.assert_called_once_with(self.cache, __version__, '9.0.0')
        args, working = self.launch.call_args.args
        repair = self.data / 'updates' / 'repair'
        self.assertEqual(working, repair)
        self.assertEqual(args, [repair / runner.HELPER_NAME, '--apply', args[2], self.install, '9.0.0', str(os.getpid())])
        job = job_folder(self.data, args[2])
        self.assertTrue((job / 'go').is_file() and (job / 'ready').is_file())
        self.assertFalse((job / 'abort').exists())
        self.assertEqual((repair / runner.HELPER_NAME).read_bytes(), self.bundled.read_bytes())
        self.assertEqual((self.install / runner.APP_NAME).read_bytes(), b'MZold')

    def test_rejected_handshake_aborts_without_switch_or_go(self):
        self.runner_mocks()
        self.wait.side_effect = HandoffError('模拟超时')
        with self.assertRaises(HandoffError):
            runner.start_install(self.data, '9.0.0')
        job = job_folder(self.data, self.launch.call_args.args[0][2])
        self.assertTrue((job / 'abort').is_file())
        self.assertFalse((job / 'go').exists())
        self.assertFalse(self.live.exists())
        self.assertEqual((self.install / runner.APP_NAME).read_bytes(), b'MZold')

    def test_mismatched_or_overlapping_data_never_verifies_or_starts_helper(self):
        self.runner_mocks()
        for data in (self.root, self.install, self.bundled.parent):
            with self.subTest(data=data), patch('monitor.preferences.data_folder', return_value=data):
                with self.assertRaises(HandoffError):
                    runner.start_install(data, '9.0.0')
        with self.assertRaises(HandoffError):
            runner.start_install(self.install, '9.0.0')
        self.verify.assert_not_called()
        self.launch.assert_not_called()

    def test_modified_cache_or_missing_public_key_never_runs_installer(self):
        self.runner_mocks()
        self.verify.side_effect = ValueError('校验失败')
        with self.assertRaises(ValueError):
            runner.start_install(self.data, '9.0.0')
        with patch('monitor.update_runner.public_key_bytes', side_effect=ValueError('未配置公钥')):
            self.assertFalse(runner.available())
            with self.assertRaises(ValueError):
                runner.start_install(self.data, '9.0.0')
        self.launch.assert_not_called()
        self.assertFalse((self.data / 'updates' / 'repair').exists())

    def test_record_and_read_last_result(self):
        self.assertEqual(runner.last_result(self.data), '')
        helper._record(self.data, '模拟结果：恢复旧版。')
        self.assertEqual(runner.last_result(self.data), '模拟结果：恢复旧版。')
        result = self.data / 'updates' / 'last-result.txt'
        result.write_bytes(b'\xff')
        self.assertEqual(runner.last_result(self.data), '')

    def test_snapshot_backs_up_committed_wal_and_only_encrypted_vault(self):
        self.job.mkdir(parents=True)
        vault = self.data / 'credentials'
        vault.mkdir()
        (vault / 'target.dpapi').write_bytes(b'synthetic encrypted blob')
        (vault / 'unrelated.txt').write_bytes(b'ignore')
        with closing(sqlite3.connect(self.live)) as writer:
            self.assertEqual(writer.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
            writer.execute('PRAGMA wal_autocheckpoint=0')
            writer.execute('CREATE TABLE sentinel(value TEXT)')
            writer.execute("INSERT INTO sentinel VALUES('sample')")
            writer.commit()
            self.assertGreater(Path(str(self.live) + '-wal').stat().st_size, 0)
            helper._snapshot(self.data, self.job)
        backup = self.data / 'updates' / 'backups' / self.token
        self.assertEqual(list((backup / 'credentials').iterdir()), [backup / 'credentials' / 'target.dpapi'])
        self.assertEqual((backup / 'credentials' / 'target.dpapi').read_bytes(), (vault / 'target.dpapi').read_bytes())
        for file in (backup / 'live.sqlite3', self.job / 'probe.sqlite3'):
            with closing(sqlite3.connect(file.as_uri() + '?mode=ro', uri=True)) as restored:
                self.assertEqual(restored.execute('SELECT value FROM sentinel').fetchall(), [('sample',)])

    def test_probe_migrates_only_snapshot_without_upgrading_old_database_or_backup(self):
        self.job.mkdir(parents=True)
        Store(self.live).close()
        with closing(sqlite3.connect(self.live)) as old:
            latest = old.execute('PRAGMA user_version').fetchone()[0]
            old.executescript('''DROP TRIGGER finish_manual_batch; DROP INDEX open_manual_batch; DROP TABLE manual_test_dispatches;
                ALTER TABLE deliveries DROP COLUMN retry_anchor; DROP TABLE delivery_cooldowns;
                CREATE TABLE delivery_cooldowns(route_key TEXT NOT NULL,family TEXT NOT NULL,account_key TEXT NOT NULL,
                category TEXT NOT NULL,until REAL NOT NULL,owner INTEGER NOT NULL,
                PRIMARY KEY(route_key,family,account_key,category)) WITHOUT ROWID; PRAGMA user_version=10;''')
        helper._snapshot(self.data, self.job)
        with self.assertRaises(HandoffError):
            candidate_probe(self.data, '0.0.0', self.token)
        with self.assertRaises(HandoffError):
            candidate_probe(self.data, __version__, '../no-session')
        candidate_probe(self.data, __version__, self.token)
        for file, expected in ((self.live, 10), (self.data / 'updates' / 'backups' / self.token / 'live.sqlite3', 10),
                               (self.job / 'probe.sqlite3', latest)):
            with closing(sqlite3.connect(file.as_uri() + '?mode=ro', uri=True)) as db:
                self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], expected)

    def run_install(self, failure=''):
        self.job.mkdir(parents=True)
        mark(self.job, 'go')
        Store(self.live).close()
        before = self.live.read_bytes()
        archive = self.cache / 'example.zip'
        with ZipFile(archive, 'x') as bundle:
            for name, body in bundle_files(b'new').items():
                bundle.writestr('MT5TradesMonitor/' + name, body)
        release = DownloadedUpdate('9.0.0', archive, archive.stat().st_size, sha256(archive.read_bytes()).hexdigest())
        wait_parent = Mock()
        self.enterContext(patch('monitor.update_helper._parent_exited', return_value=nullcontext(wait_parent)))
        self.enterContext(patch('monitor.update_helper.verify_cached', return_value=release))
        starts = []
        def launch(args, cwd):
            wait_parent.assert_called_once()
            self.assertEqual(cwd, self.data)
            entry, mode, *details = args
            if mode == '--update-probe':
                self.assertTrue((self.job / 'probe.sqlite3').is_file())
            image = entry.read_bytes()
            starts.append((mode, image))
            process = Mock()
            process.poll.return_value = None
            process.wait.return_value = int(failure == 'smoke' and mode == '--self-test')
            if mode == '--update-resume':
                self.assertEqual(entry, self.install / runner.APP_NAME)
                if details == [self.token]:
                    self.assertFalse((self.job / 'commit').exists())
                    if failure == 'boot':
                        process.poll.return_value = 1
                    else:
                        mark(self.job, 'started')
                else:
                    self.assertEqual(image, b'MZold')
                    self.assertTrue((job_folder(self.data, details[0]) / 'commit').is_file())
            return process
        self.enterContext(patch('monitor.update_helper.launch', side_effect=launch))
        if failure:
            with self.assertRaises(UpdateInstallError):
                helper.apply(self.data, self.install, self.token, '9.0.0', 1300)
            self.assertFalse((self.job / 'commit').exists())
            self.assertEqual((self.install / runner.APP_NAME).read_bytes(), b'MZold')
        else:
            helper.apply(self.data, self.install, self.token, '9.0.0', 1300)
            self.assertTrue((self.job / 'commit').is_file())
            self.assertIn('9.0.0', runner.last_result(self.data))
            self.assertEqual((self.install / runner.APP_NAME).read_bytes(), b'MZnew')
        self.assertTrue((self.job / 'ready').is_file())
        self.assertFalse((self.job / 'probe.sqlite3').exists())
        self.assertFalse(journal_path(self.install, self.data).exists())
        self.assertEqual(self.live.read_bytes(), before)
        return starts

    def test_smoke_failure_keeps_old_program_and_restarts_original_path(self):
        starts = self.run_install('smoke')
        self.assertEqual(starts, [('--self-test', b'MZnew'), ('--update-resume', b'MZold')])

    def test_failed_disk_preflight_does_not_authorize_parent_exit(self):
        self.job.mkdir(parents=True)
        archive = self.cache / 'package.zip'
        with ZipFile(archive, 'x') as bundle:
            for name, body in bundle_files(b'new').items():
                bundle.writestr('MT5TradesMonitor/' + name, body)
        release = DownloadedUpdate('9.0.0', archive, archive.stat().st_size, sha256(archive.read_bytes()).hexdigest())
        with patch('monitor.update_helper.verify_cached', return_value=release), \
                patch('monitor.update_install.shutil.disk_usage', return_value=Mock(free=0)), \
                patch('monitor.update_helper._parent_exited') as parent:
            with self.assertRaisesRegex(UpdateInstallError, '空间不足'):
                helper.apply(self.data, self.install, self.token, '9.0.0', 1300)
        parent.assert_not_called()
        self.assertFalse((self.job / 'ready').exists())

    def test_retained_and_staging_directories_cannot_open_the_live_database(self):
        for suffix in ('new', 'previous'):
            self.assertTrue(is_retired_folder('.mt5-update-' + 'a' * 32 + '.' + suffix))
        self.assertFalse(is_retired_folder(self.install))

    @unittest.skipUnless(os.name == 'nt', 'Windows 长路径')
    def test_vault_backup_handles_paths_beyond_win32_max_path(self):
        data = self.root / ('d' * 75) / ('e' * 40)
        data.mkdir(parents=True)
        credentials = data / 'credentials'
        credentials.mkdir()
        name = 'a' * 64 + '.dpapi'
        helper._file_io(credentials / name).write_bytes(b'synthetic')
        job = job_folder(data, self.token)
        job.mkdir(parents=True)
        helper._snapshot(data, job)
        archived = data / 'updates' / 'backups' / self.token / 'credentials' / name
        self.assertGreaterEqual(len(str(archived)), 260)
        self.assertEqual(helper._file_io(archived).read_bytes(), b'synthetic')
        helper._file_io(archived).unlink()

    def test_staged_start_failure_restores_old_program_before_restarting_it(self):
        starts = self.run_install('boot')
        self.assertEqual(starts[-2:], [('--update-resume', b'MZnew'), ('--update-resume', b'MZold')])

    def test_commit_is_not_sent_until_candidate_start_and_isolated_probes_succeed(self):
        starts = self.run_install()
        self.assertEqual(starts, [('--self-test', b'MZnew'), ('--update-probe', b'MZnew'), ('--update-resume', b'MZnew')])

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import UUID
import zipfile

from monitor import update_install as update


EXE = 'MT5TradesMonitor.exe'
PLATFORM = '_internal/PySide6/plugins/platforms/qwindows.dll'
PACKAGE = 'MT5TradesMonitor/'


def contents(tag):
    return {EXE: b'MZ' + tag, PLATFORM: b'plugin-' + tag, 'docs/首次使用.md': b'guide',
            '_internal/MT5Update.exe': b'MZhelper-' + tag, 'LICENSE': b'license'}


def make_old(root):
    for name, body in contents(b'old').items():
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(body)


def make_zip(archive, *, extra=(), skip=(), windows=False):
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as bundle:
        for name, body in contents(b'new').items():
            if name not in skip:
                saved = PACKAGE + name
                bundle.writestr(saved.replace('/', '\\') if windows else saved, body)
        for name, body in extra:
            bundle.writestr(name, body)
    return hashlib.sha256(archive.read_bytes()).hexdigest()


class InterruptedPower(BaseException):
    pass


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.install = self.root / '应用程序'
        self.data = self.root / '用户数据'
        self.data.mkdir()
        make_old(self.install)
        self.archive = self.data / 'download.zip'
        self.hash = make_zip(self.archive)
        self.db = self.data / 'live.sqlite3'
        self.secret = self.data / 'credentials' / 'fixture.dpapi'
        self.secret.parent.mkdir()
        self.secret.write_bytes(b'protected-fixture')
        self.db.write_bytes(b'untouched-data-fixture')
        self.journal = update.journal_path(self.install, self.data)

    def apply(self, **kwargs):
        check = kwargs.pop('verify_candidate', lambda candidate: None)
        expected = kwargs.pop('expected_sha256', self.hash)
        return update.install_update(self.install, self.data, self.archive, '2.9.0', verify_candidate=check,
                                     expected_sha256=expected, **kwargs)

    def unchanged(self):
        self.assertEqual((self.install / EXE).read_bytes(), b'MZold')
        self.assertEqual(self.db.read_bytes(), b'untouched-data-fixture')
        self.assertEqual(self.secret.read_bytes(), b'protected-fixture')

    def test_replaces_whole_bundle_after_offline_check_and_retains_original(self):
        local = self.install / '_internal' / 'local-note.txt'
        local.write_bytes(b'manual')
        self.hash = make_zip(self.archive, windows=True)
        events = []

        def check(candidate):
            self.assertIsInstance(candidate, Path)
            self.assertEqual(candidate.parent, self.install.parent)
            self.assertNotEqual(candidate, self.install)
            self.assertEqual((candidate / EXE).read_bytes(), b'MZnew')
            self.unchanged()
            self.assertFalse(self.journal.exists())
            events.append('verified')

        def launch(fixed):
            self.assertEqual(fixed, self.install)
            self.assertTrue(self.journal.is_file())
            self.assertEqual((fixed / EXE).read_bytes(), b'MZnew')
            self.assertFalse(local.exists())
            events.append('started')

        self.apply(verify_candidate=check, after_switch=launch)
        self.assertEqual(events, ['verified', 'started'])
        old, = self.root.glob('.mt5-update-*.previous')
        self.assertEqual((old / '_internal' / local.name).read_bytes(), b'manual')
        self.assertEqual((old / EXE).read_bytes(), b'MZold')
        self.assertEqual((self.install / '_internal' / 'MT5Update.exe').read_bytes(), b'MZhelper-new')
        self.assertEqual(self.secret.read_bytes(), b'protected-fixture')
        self.assertEqual(self.db.read_bytes(), b'untouched-data-fixture')
        self.assertFalse(update.recover_update(self.install, self.data))

    def test_bad_digest_or_missing_component_does_not_run_callback(self):
        check = Mock()
        for skip, digest in [((), '0' * 64), ((PLATFORM,), None), (('docs/首次使用.md',), None)]:
            with self.subTest(skip=skip):
                self.hash = make_zip(self.archive, skip=skip)
                with self.assertRaises(update.UpdateInstallError):
                    self.apply(verify_candidate=check, expected_sha256=digest or self.hash)
                self.unchanged()
        check.assert_not_called()

    def test_rejects_unsafe_archive_layout_without_changing_existing_files(self):
        for item in ('other/file', PACKAGE + '../outside', PACKAGE + '_internal/../escape',
                     PACKAGE + '_internal/CON.txt', PACKAGE + '_internal/device:stream',
                     PACKAGE + '_internal/dir./app', PACKAGE + '_internal//app',
                     PACKAGE + '_internal/FOO~1.dll', PACKAGE + '_internal/live.sqlite3-wal',
                     PACKAGE + '_internal/PySIDE6/other', PACKAGE + 'docs/extra', PACKAGE + EXE + '/x'):
            with self.subTest(item=item):
                self.hash = make_zip(self.archive, extra=[(item, b'no')])
                with self.assertRaises(update.UpdateInstallError):
                    self.apply()
                self.unchanged()
        link = zipfile.ZipInfo(PACKAGE + '_internal/entry')
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.hash = make_zip(self.archive, extra=[(link, b'target')])
        with self.assertRaises(update.UpdateInstallError):
            self.apply()
        self.assertFalse((self.root / 'outside').exists())
        self.assertFalse(list(self.root.glob('.mt5-update-*')))

    def test_bounds_are_checked_before_launch_and_old_directory_is_intact(self):
        check = Mock()
        for limit in ('_LIMIT_ARCHIVE', '_LIMIT_FILE', '_LIMIT_TOTAL', '_LIMIT_MEMBERS'):
            with self.subTest(limit=limit), patch.object(update, limit, 2):
                with self.assertRaises(update.UpdateInstallError):
                    self.apply(verify_candidate=check)
                self.unchanged()
        check.assert_not_called()

    def test_unknown_install_root_data_and_unrelated_same_name_directories_are_never_modified(self):
        for name in ('用户手工数据.txt', 'docs/用户说明.md', '_internal/live.sqlite3', '_internal/other.dpapi'):
            with self.subTest(name=name):
                extra = self.install / name
                extra.write_bytes(b'keep')
                with self.assertRaises(update.UpdateInstallError):
                    self.apply()
                self.assertEqual(extra.read_bytes(), b'keep')
                self.unchanged()
                extra.unlink()
        token = UUID(int=1)
        for suffix in ('new', 'previous'):
            with self.subTest(suffix=suffix), patch.object(update, 'uuid4', return_value=token):
                collision = self.root / ('.mt5-update-' + token.hex + '.' + suffix)
                collision.mkdir()
                (collision / 'keep').write_bytes(b'unrelated')
                with self.assertRaises(update.UpdateInstallError):
                    self.apply()
                self.assertEqual((collision / 'keep').read_bytes(), b'unrelated')
                self.unchanged()
                collision.rename(collision.with_suffix('.saved-' + suffix))

    def test_preflight_failure_leaves_foreign_files_alone_during_stage_cleanup(self):
        paths = []

        def fail(candidate):
            untouched = candidate / '_internal' / 'added-by-something-else'
            untouched.write_bytes(b'not-owned')
            paths.append(untouched)
            raise RuntimeError('synthetic check failure')

        with self.assertRaises(update.UpdateInstallError):
            self.apply(verify_candidate=fail)
        self.assertEqual(paths[0].read_bytes(), b'not-owned')
        self.assertFalse(self.journal.exists())
        self.unchanged()

    def test_launch_error_restores_old_not_database(self):
        def fail(path):
            self.assertEqual((path / EXE).read_bytes(), b'MZnew')
            raise OSError('simulation')

        with self.assertRaises(update.UpdateInstallError):
            self.apply(after_switch=fail)
        self.unchanged()
        self.assertFalse(self.journal.exists())
        self.assertFalse(update.recover_update(self.install, self.data))

    def test_reentry_after_every_rename_boundary_is_idempotent(self):
        real_move = update._move_new
        for barrier in ('before-old', 'before-new', 'before-commit'):
            def stop(source, destination):
                if ((barrier == 'before-old' and source == self.install) or
                        (barrier == 'before-new' and destination == self.install) or
                        (barrier == 'before-commit' and source == self.journal)):
                    raise InterruptedPower()
                real_move(source, destination)

            with self.subTest(barrier=barrier):
                with patch.object(update, '_move_new', side_effect=stop), self.assertRaises(InterruptedPower):
                    self.apply()
                self.assertTrue(self.journal.is_file())
                with self.assertRaises(update.UpdateInstallError):
                    self.apply()
                self.assertTrue(update.recover_update(self.install, self.data))
                self.assertFalse(update.recover_update(self.install, self.data))
                self.unchanged()

    def test_recovery_refuses_mismatched_identity_or_untrusted_journal_paths(self):
        def power_loss(fixed):
            raise InterruptedPower()

        with self.assertRaises(InterruptedPower):
            self.apply(after_switch=power_loss)
        original_journal = self.journal.read_bytes()
        record = json.loads(original_journal)
        record['token'] = '../elsewhere'
        self.journal.write_text(json.dumps(record), encoding='ascii')
        with self.assertRaises(update.UpdateInstallError):
            update.recover_update(self.install, self.data)
        self.assertEqual((self.install / EXE).read_bytes(), b'MZnew')
        self.journal.write_bytes(original_journal)
        displaced = self.root / 'keep-new'
        self.install.rename(displaced)
        self.install.mkdir()
        local = self.install / 'unrelated'
        local.write_bytes(b'keep')
        with self.assertRaises(update.UpdateInstallError):
            update.recover_update(self.install, self.data)
        self.assertEqual(local.read_bytes(), b'keep')
        self.install.rename(self.root / 'keep-unrelated')
        displaced.rename(self.install)
        self.assertTrue(update.recover_update(self.install, self.data))
        self.unchanged()

    def test_data_overlap_and_unpack_tree_used_as_install_are_refused(self):
        for install, data in ((self.data, self.data), (self.root, self.data), (self.install, self.install / 'docs'),
                              (self.root, self.root / 'missing')):
            with self.subTest(install=install, data=data), self.assertRaises(update.UpdateInstallError):
                update.install_update(install, data, self.archive, '2.9.0', verify_candidate=Mock())
        self.unchanged()


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.root / '用户资料'
        self.folder = self.root / '备份'
        self.data.mkdir()
        self.folder.mkdir()
        self.source = self.data / 'live.sqlite3'
        self.backup = self.folder / 'live.sqlite3'

    def test_snapshot_includes_wal_commits_but_changes_to_backup_cannot_affect_source(self):
        with closing(sqlite3.connect(self.source)) as live:
            live.execute('PRAGMA journal_mode=WAL')
            live.execute('PRAGMA wal_autocheckpoint=0')
            live.execute('CREATE TABLE synthetic (item TEXT PRIMARY KEY)')
            live.execute("INSERT INTO synthetic VALUES('expected')")
            live.commit()
            self.assertGreater(Path(str(self.source) + '-wal').stat().st_size, 0)
            self.assertTrue(update.snapshot_database(self.data, self.backup))
            with closing(sqlite3.connect(self.backup)) as copy:
                self.assertEqual(copy.execute('SELECT * FROM synthetic').fetchall(), [('expected',)])
                copy.execute('DELETE FROM synthetic')
                copy.commit()
            self.assertEqual(live.execute('SELECT * FROM synthetic').fetchall(), [('expected',)])

    def test_missing_live_db_or_existing_destination_never_creates_or_replaces_it(self):
        self.assertFalse(update.snapshot_database(self.data, self.backup))
        self.assertFalse(self.source.exists())
        self.assertFalse(self.backup.exists())
        self.backup.write_bytes(b'keep')
        with self.assertRaises(update.UpdateInstallError):
            update.snapshot_database(self.data, self.backup)
        self.assertEqual(self.backup.read_bytes(), b'keep')

    def test_invalid_source_or_destination_sidecar_does_not_leave_partial_backup(self):
        self.source.write_bytes(b'not a database')
        with self.assertRaises(update.UpdateInstallError):
            update.snapshot_database(self.data, self.backup)
        self.assertFalse(self.backup.exists())
        self.assertEqual(list(self.folder.iterdir()), [])
        wal = Path(str(self.backup) + '-wal')
        wal.write_bytes(b'keep')
        with self.assertRaises(update.UpdateInstallError):
            update.snapshot_database(self.data, self.backup)
        self.assertEqual(wal.read_bytes(), b'keep')

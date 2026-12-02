# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Serhii Sheiko
import json
import contextlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import resource_core as core
from dev_resources import finalize, summarize, recover
import apk_retention as apk


class RetentionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        self.store = core.Store(self.base / 'state')
        self.idle = patch('resource_core.assert_idle').start()
        self.addCleanup(patch.stopall)
        self.sequence = 0

    def build(self, *, code=0, package='example.app', version=1, variant='debug', filters=None):
        record = self.store.create(self.repo, 'build', 'session', 'android', ['**/*.apk', '*.txt', '*.aab'])
        self.sequence += 1
        record.update(created=self.sequence, command_exit=code)
        work = self.store.work(record)
        apk = work / 'gradle-build/0123456789abcdef/app/outputs/apk/debug/app-debug.apk'
        apk.parent.mkdir(parents=True)
        apk.write_bytes(f'APK {self.sequence}'.encode())
        (work / 'report.txt').write_text('report must survive')
        (work / 'release.aab').write_bytes(b'release must survive')
        core.retain(self.store, record, record['retain'], code == 0)
        entry = next(a for a in record['artifacts'] if a['path'].endswith('.apk'))
        entry['debug_apk'] = dict(schema=1, package=package, version_code=version,
                                  variant=variant, filters=filters or [], module='app')
        core.remove_work(self.store, record)
        record['status'] = 'cleaned'
        self.store.save(record)
        core.write_json(self.store.evidence(record) / 'summary.json', summarize(self.store, record))
        return record, Path(entry['path'])

    def test_success_retires_only_older_debug_and_updates_receipt(self):
        old, path = self.build()
        current, latest = self.build()
        self.assertTrue(finalize(self.store, current))
        self.assertFalse(path.exists())
        self.assertTrue(latest.exists())
        saved = self.store.load(old['id'])
        self.assertEqual(len(saved['artifacts']), 2)
        self.assertEqual(saved['retired_debug_apks'][0]['state'], 'deleted')
        for artifact in saved['artifacts']:
            self.assertEqual(core.digest(Path(artifact['path'])), artifact['sha256'])
        summary = json.loads((self.store.evidence(old) / 'summary.json').read_text())
        self.assertEqual(summary['artifacts'], saved['artifacts'])
        self.assertTrue(finalize(self.store, current))  # idempotent

    def test_failed_replacement_preserves_last_good_build(self):
        old, path = self.build()
        current, _ = self.build(code=7)
        self.assertTrue(finalize(self.store, current))
        self.assertTrue(path.exists())

    def test_repeated_downgrades_keep_latest_and_highest_only(self):
        high, highest = self.build(version=10)
        middle, obsolete = self.build(version=9)
        finalize(self.store, middle)
        current, latest = self.build(version=8)
        finalize(self.store, current)
        self.assertTrue(highest.exists())
        self.assertTrue(latest.exists())
        self.assertFalse(obsolete.exists())

    def test_incomplete_cleanup_cannot_replace_good_build(self):
        old, path = self.build()
        current, _ = self.build()
        with patch('dev_resources.remove_work', side_effect=core.Unsafe('busy')):
            self.assertFalse(finalize(self.store, current))
        self.assertTrue(path.exists())

    def test_different_apps_variants_splits_and_higher_versions_survive(self):
        for options in ({'package': 'other.app'}, {'variant': 'demoDebug'},
                        {'filters': [{'filterType': 'ABI', 'value': 'arm64-v8a'}]}, {'version': 9}):
            with self.subTest(options=options):
                old, path = self.build(**options)
                current, _ = self.build()
                finalize(self.store, current)
                self.assertTrue(path.exists())

    def test_legacy_receipts_are_not_automatically_adopted(self):
        old, path = self.build()
        del next(a for a in old['artifacts'] if a['path'] == str(path))['debug_apk']
        self.store.save(old)
        current, _ = self.build()
        finalize(self.store, current)
        self.assertTrue(path.exists())

    def test_modified_old_apk_is_preserved_and_warning_is_visible(self):
        old, path = self.build()
        current, _ = self.build()
        path.write_bytes(b'changed')
        finalize(self.store, current)
        self.assertTrue(path.exists())
        self.assertTrue(current['debug_retention_warnings'])

    def test_missing_or_modified_replacement_cannot_delete_old(self):
        for missing in (False, True):
            with self.subTest(missing=missing):
                old, path = self.build()
                current, latest = self.build()
                latest.unlink() if missing else latest.write_bytes(b'changed')
                apk.prune_debug_apks(self.store, current)
                self.assertTrue(path.exists())
                self.assertTrue(current['debug_retention_warnings'])

    def test_symlink_cannot_delete_its_target(self):
        old, path = self.build()
        current, _ = self.build()
        target = self.base / 'foreign.apk'
        path.rename(target)
        path.symlink_to(target)
        finalize(self.store, current)
        self.assertTrue(target.exists())
        self.assertTrue(path.is_symlink())

    def test_open_files_or_busy_run_are_preserved(self):
        old, path = self.build()
        current, _ = self.build()
        with self.store.lock('run-' + old['id']):
            finalize(self.store, current)
        self.assertTrue(path.exists())
        with patch('resource_core.assert_idle', side_effect=core.Unsafe('open file')):
            apk.prune_debug_apks(self.store, current)
        self.assertTrue(path.exists())
        old['runner_pid'] = 123
        self.store.save(old)
        with patch('resource_core.process_identity', return_value='live or reused'):
            apk.prune_debug_apks(self.store, current)
        self.assertTrue(path.exists())

    def test_blocked_old_run_is_protected(self):
        old, path = self.build()
        old['status'] = 'blocked'
        self.store.save(old)
        current, _ = self.build()
        finalize(self.store, current)
        self.assertTrue(path.exists())

    def test_crash_after_unlink_retries_signed_pending_receipt(self):
        old, path = self.build()
        current, latest = self.build()
        save = self.store.save
        def fail_after_unlink(record):
            if record['id'] == old['id'] and not path.exists():
                raise OSError('simulated interrupted record write')
            save(record)
        with patch.object(self.store, 'save', side_effect=fail_after_unlink):
            finalize(self.store, current)
        self.assertFalse(path.exists())
        self.assertEqual(self.store.load(old['id'])['retired_debug_apks'][0]['state'], 'pending')
        recover(self.store, session='session')
        saved = self.store.load(old['id'])
        self.assertEqual(saved['retired_debug_apks'][0]['state'], 'deleted')
        self.assertEqual(len(saved['artifacts']), 2)
        self.assertTrue(latest.exists())

    def test_crash_before_summary_update_is_repaired(self):
        old, path = self.build()
        current, _ = self.build()
        with patch('apk_retention.refresh_summary', side_effect=OSError('interrupted')):
            finalize(self.store, current)
        self.assertFalse(path.exists())
        recover(self.store, session='session')
        summary = json.loads((self.store.evidence(old) / 'summary.json').read_text())
        self.assertEqual(len(summary['artifacts']), 2)
        self.assertEqual(self.store.load(current['id'])['retired_debug_bytes'], len(b'APK 1'))

    def test_next_build_can_finish_pending_retirement_and_account_for_it(self):
        old, path = self.build()
        interrupted, _ = self.build()
        save = self.store.save
        def fail_after_unlink(record):
            if record['id'] == old['id'] and not path.exists():
                raise OSError('simulated interrupted record write')
            save(record)
        with patch.object(self.store, 'save', side_effect=fail_after_unlink):
            finalize(self.store, interrupted)
        current, latest = self.build()
        finalize(self.store, current)
        self.assertEqual(current['retired_debug_bytes'], len(b'APK 1') + len(b'APK 2'))
        self.assertEqual(self.store.load(old['id'])['retired_debug_apks'][0]['retired_by_run'], current['id'])
        self.assertTrue(latest.exists())

    def test_recovery_respects_scope_for_retirement_retry(self):
        old, path = self.build()
        current, _ = self.build()
        recover(self.store, session='unrelated')
        self.assertTrue(path.exists())
        recover(self.store, repo=self.base / 'other-repo')
        self.assertTrue(path.exists())
        recover(self.store, session='session')
        self.assertFalse(path.exists())

    def test_recovery_repairs_affected_session_when_replacement_is_elsewhere(self):
        old, path = self.build()
        current, latest = self.build()
        current['session'] = 'replacement-session'
        self.store.save(current)
        save = self.store.save
        def fail_after_unlink(record):
            if record['id'] == old['id'] and not path.exists():
                raise OSError('simulated interrupted record write')
            save(record)
        with patch.object(self.store, 'save', side_effect=fail_after_unlink):
            finalize(self.store, current)
        recover(self.store, session='session')
        saved = self.store.load(old['id'])
        self.assertEqual(saved['retired_debug_apks'][0]['state'], 'deleted')
        self.assertEqual(len(saved['artifacts']), 2)
        self.assertTrue(latest.exists())

    def test_recovery_reloads_record_changed_before_lock_acquisition(self):
        old, path = self.build()
        current, latest = self.build()
        original_lock = self.store.lock
        original_records = self.store.records
        interleaved = False
        @contextlib.contextmanager
        def lock(name):
            nonlocal interleaved
            if name == 'run-' + old['id'] and not interleaved:
                interleaved = True
                finalize(self.store, current)
            with original_lock(name):
                yield
        with patch.object(self.store, 'records', side_effect=lambda: iter(sorted(original_records(), key=lambda r: r['created']))), \
                patch.object(self.store, 'lock', side_effect=lock):
            recover(self.store, session='session')
        saved = self.store.load(old['id'])
        self.assertFalse(path.exists())
        self.assertEqual(len(saved['artifacts']), 2)
        self.assertEqual(saved['retired_debug_apks'][0]['state'], 'deleted')
        self.assertTrue(latest.exists())

    def test_pending_unlink_cannot_bypass_missing_latest_survivor(self):
        high, _ = self.build(version=10)
        middle, path = self.build(version=9)
        middle['session'] = 'affected-session'
        self.store.save(middle)
        current, latest = self.build(version=8)
        unlink = Path.unlink
        def fail_before_unlink(target, *args, **kwargs):
            if target == path:
                raise OSError('interrupted before unlink')
            return unlink(target, *args, **kwargs)
        with patch.object(Path, 'unlink', new=fail_before_unlink):
            finalize(self.store, current)
        self.assertEqual(self.store.load(middle['id'])['retired_debug_apks'][0]['state'], 'pending')
        latest.unlink()
        recover(self.store, session='affected-session')
        self.assertTrue(path.exists())
        self.assertEqual(self.store.load(middle['id'])['retired_debug_apks'][0]['state'], 'pending')


class ClassificationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.source = self.work / 'gradle-build/0123456789abcdef/app/outputs/apk/debug/app-debug.apk'
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b'fixture')
        self.metadata = dict(version=3, artifactType={'type': 'APK'}, applicationId='example.app',
                             variantName='debug', elements=[dict(outputFile='app-debug.apk', filters=[],
                                                               attributes=[], versionCode=5)])
        self.badging = "package: name='example.app' versionCode='5' versionName='1.0'\napplication-debuggable\n"
        self.addCleanup(patch.stopall)
        patch('apk_retention.aapt2', return_value=Path('/sdk/aapt2')).start()
        self.command = patch('resource_core.command').start()

    def inspect(self):
        self.source.with_name('output-metadata.json').write_text(json.dumps(self.metadata))
        self.command.return_value.stdout = self.badging
        return apk.inspect_debug_apk(self.source, self.work)

    def test_manifest_and_metadata_must_agree(self):
        self.assertEqual(self.inspect()['package'], 'example.app')
        self.metadata['applicationId'] = 'other.app'
        with self.assertRaises(core.Unsafe):
            self.inspect()

    def test_release_and_instrumentation_apks_are_protected(self):
        self.badging = self.badging.replace('application-debuggable\n', '')
        self.assertIsNone(self.inspect())
        self.badging += 'application-debuggable\ninstrumentation: name=runner\n'
        self.assertIsNone(self.inspect())

    def test_only_intermediate_gradle_debug_locations_are_eligible(self):
        for path in ('source/release/app-debug.apk', 'delivery/app-debug.apk',
                     'gradle-build/0123456789abcdef/app/outputs/apk/release/app-release.apk',
                     'gradle-build/0123456789abcdef/app/outputs/apk/androidTest/debug/app-debug-androidTest.apk'):
            with self.subTest(path=path):
                self.assertIsNone(apk.inspect_debug_apk(self.work / path, self.work))
        self.command.assert_not_called()

    def test_split_filters_are_recorded(self):
        self.metadata['elements'][0]['filters'] = [{'filterType': 'DENSITY', 'value': 'xxhdpi'}]
        self.assertEqual(self.inspect()['filters'], self.metadata['elements'][0]['filters'])

    def test_unknown_metadata_and_missing_inspector_protect_files(self):
        self.metadata['version'] = 99
        with self.assertRaises(core.Unsafe):
            self.inspect()
        self.metadata['version'] = 3
        with patch('apk_retention.aapt2', side_effect=core.Unsafe('unavailable')):
            with self.assertRaises(core.Unsafe):
                self.inspect()
        self.assertTrue(self.source.exists())

    def test_retention_captures_classification_and_is_repeatable(self):
        repo = self.work / 'repo'
        repo.mkdir()
        store = core.Store(self.work / 'state')
        record = store.create(repo, 'task', 'session', 'android', ['**/*.apk'])
        source = store.work(record) / self.source.relative_to(self.work)
        source.parent.mkdir(parents=True)
        source.write_bytes(b'fixture')
        source.with_name('output-metadata.json').write_text(json.dumps(self.metadata))
        self.command.return_value.stdout = self.badging
        core.retain(store, record, record['retain'], True)
        core.retain(store, record, record['retain'], True)
        self.assertEqual(len(record['artifacts']), 1)
        self.assertEqual(record['artifacts'][0]['debug_apk']['version_code'], 5)


if __name__ == '__main__':
    unittest.main()

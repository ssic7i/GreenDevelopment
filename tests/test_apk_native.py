# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Serhii Sheiko
"""Opt-in: exercise real aapt2, signed receipts and lsof using copies of a debug APK."""
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import apk_retention as apk
import resource_core as core
from dev_resources import finalize


@unittest.skipUnless(os.environ.get('DEV_WORKFLOW_APK_SMOKE_APK'), 'needs an existing debug APK')
class NativeApkTests(unittest.TestCase):
    def test_real_manifest_and_cleanup_preserve_original_and_latest(self):
        original = Path(os.environ['DEV_WORKFLOW_APK_SMOKE_APK']).resolve()
        checksum = core.digest(original)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            repo = root / 'repo'
            repo.mkdir()
            store = core.Store(root / 'state')
            badging = core.command([apk.aapt2(root), 'dump', 'badging', original]).stdout
            package = re.search(r"^package: name='([^']+)' versionCode='([0-9]+)'", badging, re.M)
            self.assertIsNotNone(package)
            self.assertIn('application-debuggable', badging.splitlines())
            records = []
            paths = []
            for index in range(2):
                record = store.create(repo, 'native-apk-smoke', 'test', 'android', ['**/*.apk', '*.txt', '*.aab'])
                record.update(created=index, command_exit=0)
                work = store.work(record)
                source = work / 'gradle-build/0123456789abcdef/app/outputs/apk/debug/app-debug.apk'
                source.parent.mkdir(parents=True)
                shutil.copyfile(original, source)
                metadata = dict(version=3, artifactType={'type': 'APK'}, applicationId=package[1], variantName='debug',
                                elements=[dict(outputFile=source.name, versionCode=int(package[2]), filters=[], attributes=[])])
                source.with_name('output-metadata.json').write_text(json.dumps(metadata))
                (work / 'report.txt').write_text('keep report')
                (work / 'release.aab').write_bytes(b'keep release')
                with store.lock('run-' + record['id']):
                    self.assertTrue(finalize(store, record))
                self.assertFalse(record.get('debug_retention_warnings'))
                records.append(record)
                paths.append(Path(next(a['path'] for a in record['artifacts'] if a['path'].endswith('.apk'))))
            self.assertFalse(paths[0].exists())
            self.assertEqual(core.digest(paths[1]), checksum)
            for record in records:
                saved = store.load(record['id'])
                for entry in saved['artifacts']:
                    self.assertEqual(core.digest(Path(entry['path'])), entry['sha256'])
                self.assertFalse(store.work(record).exists())
            self.assertEqual(store.load(records[0]['id'])['retired_debug_apks'][0]['state'], 'deleted')
        self.assertEqual(core.digest(original), checksum)

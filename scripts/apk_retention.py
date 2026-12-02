# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Serhii Sheiko
"""Retire verified intermediate debug APKs, never arbitrary evidence or releases."""
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time

import resource_core as core


def intermediate(relative):
    match = re.fullmatch(r'gradle-build/[a-f0-9]{16}/(.+)/outputs/apk/(.+)/([^/]+\.apk)', str(relative))
    if not match or match[2].split('/')[-1] != 'debug' or 'androidTest' in match[2].split('/'):
        return None
    return match[1]


def aapt2(work):
    roots = [os.environ.get(name) for name in ('ANDROID_SDK_ROOT', 'ANDROID_HOME')]
    properties = work / 'source/local.properties'
    if properties.is_file():
        for line in properties.read_text().splitlines():
            if line.startswith('sdk.dir='):
                roots.append(line.partition('=')[2].replace('\\ ', ' ').replace('\\:', ':'))
    roots.extend([str(Path.home() / 'Library/Android/sdk'), str(Path.home() / 'Android/Sdk')])
    for root in filter(None, roots):
        for tool in sorted((Path(root) / 'build-tools').glob('*/aapt2'), reverse=True):
            if tool.is_file() and os.access(tool, os.X_OK):
                return tool
    found = shutil.which('aapt2')
    if found:
        return Path(found)
    raise core.Unsafe('aapt2 unavailable; debug APK kept without automatic retirement')


def inspect_debug_apk(source, work):
    """Require both Gradle output metadata and the APK's own debuggable manifest."""
    module = intermediate(source.relative_to(work))
    if module is None:
        return None
    metadata = json.loads(source.with_name('output-metadata.json').read_text())
    variant = metadata.get('variantName', '')
    if (metadata.get('version') != 3 or metadata.get('artifactType', {}).get('type') != 'APK'
            or not isinstance(variant, str) or not variant.lower().endswith('debug')):
        raise core.Unsafe('Unrecognized Gradle debug metadata; APK protected')
    elements = [e for e in metadata.get('elements', []) if e.get('outputFile') == source.name]
    if len(elements) != 1:
        raise core.Unsafe('Ambiguous Gradle APK output; APK protected')
    element = elements[0]
    filters = element.get('filters')
    if (not isinstance(filters, list) or element.get('attributes', [])
            or any(not isinstance(f, dict) or set(f) != {'filterType', 'value'}
                   or not all(isinstance(v, str) and v for v in f.values()) for f in filters)):
        raise core.Unsafe('Unknown APK split metadata; APK protected')
    badging = core.command([aapt2(work), 'dump', 'badging', source]).stdout
    package = re.search(r"^package: name='([^']+)' versionCode='([0-9]+)'", badging, re.M)
    if not package or 'application-debuggable' not in badging.splitlines() or re.search(r'^instrumentation:', badging, re.M):
        return None
    if metadata.get('applicationId') != package[1] or element.get('versionCode') != int(package[2]):
        raise core.Unsafe('APK and Gradle metadata disagree; APK protected')
    return dict(schema=1, package=package[1], version_code=int(package[2]), variant=variant,
                module=module, filters=sorted(filters, key=lambda f: (f['filterType'], f['value'])))


def group(artifact):
    info = artifact.get('debug_apk', {})
    if info.get('schema') != 1:
        return None
    return (info['package'], info['module'], info['variant'],
            json.dumps(info['filters'], sort_keys=True))


def verified_path(store, record, artifact, *, missing=False):
    root = core.canonical(store.evidence(record) / 'artifacts')
    path = core.canonical(artifact['path'])
    if not path.is_relative_to(root) or intermediate(path.relative_to(root)) is None:
        raise core.Unsafe('APK outside recorded intermediate outputs')
    if missing and not path.exists():
        return path
    core.identity(path)
    if not stat.S_ISREG(path.lstat().st_mode) or core.digest(path) != artifact['sha256']:
        raise core.Unsafe('APK changed since retention; keeping it')
    return path


def refresh_summary(store, record):
    path = store.evidence(record) / 'summary.json'
    summary = core.read_json(path) if path.exists() else {'id': record['id'], 'status': record['status']}
    changes = dict(artifacts=record['artifacts'], retired_debug_apks=record.get('retired_debug_apks', []))
    if any(summary.get(key) != value for key, value in changes.items()):
        summary.update(changes)
        core.write_json(path, summary)


def retire(store, old, artifact, replacement_record, replacement, trigger):
    receipts = old.setdefault('retired_debug_apks', [])
    pending = next((r for r in receipts if r['path'] == artifact['path'] and r['state'] == 'pending'), None)
    path = verified_path(store, old, artifact, missing=pending is not None)
    replacement_path = verified_path(store, replacement_record, replacement)
    if pending is not None:
        pending.update(retired_by_run=trigger['id'], replacement_run=replacement_record['id'], replacement_path=str(replacement_path),
                       replacement_sha256=replacement['sha256'])
    if path.exists():
        core.assert_idle(path.parent)
        # Persist intent before unlink: an interruption can be retried without
        # treating unrelated missing files as a successful cleanup.
        if pending is None:
            pending = {**artifact, 'state': 'pending', 'retired_by_run': trigger['id'],
                       'replacement_run': replacement_record['id'], 'replacement_path': str(replacement_path),
                       'replacement_sha256': replacement['sha256']}
            receipts.append(pending)
        store.save(old)
        verified_path(store, replacement_record, replacement)
        verified_path(store, old, artifact).unlink()
    pending.update(state='deleted', retired_at=time.time())
    old['artifacts'].remove(artifact)
    store.save(old)
    refresh_summary(store, old)


def inactive(record):
    pids = [p['pid'] for p in record.get('processes', [])]
    if record.get('runner_pid'):
        pids.append(record['runner_pid'])
    if any(core.process_identity(pid) is not None for pid in pids):
        raise core.Unsafe('Recorded process still exists; APK protected')


def retired_bytes(store, run_id):
    return sum(receipt['bytes'] for record in store.records()
               for receipt in record.get('retired_debug_apks', [])
               if receipt['state'] == 'deleted' and receipt.get('retired_by_run') == run_id)


def repair_retirements(store, record):
    """Repair this scoped record, even when its replacement belongs to another session."""
    if not record.get('retired_debug_apks'):
        return
    try:
        with store.lock('debug-apk-retention'):
            for receipt in record['retired_debug_apks']:
                if receipt['state'] != 'pending':
                    continue
                with store.lock('run-' + receipt['replacement_run']):
                    replacement_record = store.load(receipt['replacement_run'])
                    if replacement_record['status'] != 'cleaned' or replacement_record.get('command_exit') != 0:
                        raise core.Unsafe('Retirement replacement no longer complete')
                    inactive(replacement_record)
                    artifact = next((a for a in record['artifacts'] if a['path'] == receipt['path']
                                     and a['sha256'] == receipt['sha256']), None)
                    replacement = next((a for a in replacement_record['artifacts']
                                        if a['path'] == receipt['replacement_path']
                                        and a['sha256'] == receipt['replacement_sha256']), None)
                    if (artifact is None or replacement is None or group(artifact) is None
                            or group(artifact) != group(replacement)
                            or artifact['debug_apk']['version_code'] > replacement['debug_apk']['version_code']):
                        raise core.Unsafe('Retirement replacement proof unavailable')
                    # Direct repair only finishes an unlink that already
                    # happened. Normal pruning rechecks both survivors before
                    # deleting an APK that is still present.
                    if verified_path(store, record, artifact, missing=True).exists():
                        raise core.Unsafe('Pending APK still present; awaiting verified replacement pruning')
                    retire(store, record, artifact, replacement_record, replacement, record)
            record['retired_debug_bytes'] = retired_bytes(store, record['id'])
            store.save(record)
            refresh_summary(store, record)
    except (core.Unsafe, OSError, ValueError) as exc:
        record.setdefault('debug_retention_warnings', []).append(str(exc))
        store.save(record)


def prune_debug_apks(store, current):
    """Called under the current run lock, only after its command and cleanup succeed."""
    if current.get('command_exit') != 0 or current['status'] != 'cleaned':
        return
    latest = [a for a in current['artifacts'] if group(a) is not None]
    if not latest:
        return
    warnings = current.setdefault('debug_retention_warnings', [])
    try:
        with store.lock('debug-apk-retention'):
            records = list(store.records())
            # Keep both the latest successful build and the highest successful
            # version; repeated downgrades must not preserve every intermediate.
            replacements = {group(a): (current, a) for a in latest}
            protected = {(current['id'], a['path']) for a in latest}
            for record in records:
                if record['created'] > current['created'] or record['status'] != 'cleaned' or record.get('command_exit') != 0:
                    continue
                for artifact in record['artifacts']:
                    key = group(artifact)
                    if key not in replacements:
                        continue
                    previous_record, previous = replacements[key]
                    if (artifact['debug_apk']['version_code'], record['created']) > (previous['debug_apk']['version_code'], previous_record['created']):
                        replacements[key] = (record, artifact)
            protected.update((r['id'], a['path']) for r, a in replacements.values())
            for old in records:
                if old['id'] == current['id'] or old['created'] >= current['created'] or old['status'] != 'cleaned':
                    continue
                candidates = [(a, *replacements[group(a)]) for a in old['artifacts']
                              if group(a) in replacements and (old['id'], a['path']) not in protected
                              and a['debug_apk']['version_code'] <= replacements[group(a)][1]['debug_apk']['version_code']]
                if not candidates and not old.get('retired_debug_apks'):
                    continue
                try:
                    with store.lock('run-' + old['id']):
                        inactive(old)
                        for artifact, replacement_record, replacement in candidates:
                            if artifact not in old['artifacts']:
                                continue
                            lock = (contextlib.nullcontext() if replacement_record['id'] == current['id']
                                    else store.lock('run-' + replacement_record['id']))
                            with lock:
                                if replacement_record['id'] != current['id']:
                                    inactive(replacement_record)
                                # The newest build is also a required survivor,
                                # even when the highest version authorizes retirement.
                                for survivor in latest:
                                    if group(survivor) == group(artifact):
                                        verified_path(store, current, survivor)
                                retire(store, old, artifact, replacement_record, replacement, current)
                        refresh_summary(store, old)
                except (core.Unsafe, OSError, ValueError) as exc:
                    warnings.append(f"{old['id']}: {exc}")
            current['retired_debug_bytes'] = retired_bytes(store, current['id'])
    except (core.Unsafe, OSError, ValueError) as exc:
        warnings.append(str(exc))
    current['debug_retention_warnings'] = list(dict.fromkeys(warnings))
    store.save(current)

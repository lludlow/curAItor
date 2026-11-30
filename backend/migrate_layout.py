"""Offline, resumable migration from imported archive packages to category folders.

Run --plan first. Stop curAItor before --apply or --rollback. No model code or network
requests are used. The original manifests, catalog records, and every source file
are preserved. All data files are SHA-256 checked before and after relocation.
"""
import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import stat
import time
from datetime import datetime, timezone
from pathlib import Path


def digest(path):
    result = hashlib.sha256()
    started = time.monotonic()
    size = path.stat().st_size
    processed = 0
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            result.update(chunk)
            processed += len(chunk)
            if time.monotonic() - started >= 15:
                print(json.dumps({'phase': 'hashing', 'bytes': processed, 'file_size': size}), flush=True)
                started = time.monotonic()
    return result.hexdigest()


def atomic_json(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.chmod(mode)
    os.replace(temporary, path)


def inside(root, relative):
    path = Path(relative)
    if path.is_absolute() or not path.parts or any(part in ('.', '..') for part in path.parts):
        raise ValueError('Unsafe migration path: ' + str(relative))
    result = root / path
    for parent in (result, *result.parents):
        if parent == root:
            break
        if parent.is_symlink():
            raise ValueError('Migration refuses symlinks: ' + str(relative))
    if not result.resolve().is_relative_to(root):
        raise ValueError('Migration path escapes library')
    return result


def file_record(path):
    info = path.stat()
    return {'size': info.st_size, 'mode': stat.S_IMODE(info.st_mode), 'uid': info.st_uid, 'gid': info.st_gid}


def make_plan(root, migration_id=None):
    root = Path(root).resolve()
    migration_id = migration_id or datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', migration_id):
        raise ValueError('Invalid migration ID')
    models_dir = root / '.curaitor/models'
    model_paths = sorted(models_dir.glob('*.json'))
    models = [(path, json.loads(path.read_text())) for path in model_paths]
    legacy = [(path, model) for path, model in models
              if (model.get('archive_manifest_path') or '').startswith('library/')]
    owner = models_dir.stat()
    plan = {'version': 1, 'migration_id': migration_id,
            'created_at': datetime.now(timezone.utc).isoformat(),
            'owner': {'uid': owner.st_uid, 'gid': owner.st_gid},
            'catalog_ids': sorted(model['id'] for _, model in models),
            'catalog_sha256': {path.name: digest(path) for path, _ in models},
            'catalog_info': {path.name: file_record(path) for path, _ in models},
            'index_info': file_record(root / '.curaitor/index.json') if (root / '.curaitor/index.json').exists() else None,
            'models': [], 'directories': {}, 'weight_bytes': 0, 'support_bytes': 0}
    claimed_files = set()
    occupied = {model['relative_path'] for _, model in models if (model.get('archive_manifest_path') or '').startswith('.curaitor/') or not model.get('archive_manifest_path')}
    targets = set()
    entries = set()
    for catalog_path, model in legacy:
        if not re.fullmatch(r'[0-9a-f-]{36}', model['id']):
            raise ValueError('Invalid catalog model ID')
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', model['category']):
            raise ValueError('Category must be a single directory name')
        manifest_path = inside(root, model['archive_manifest_path'])
        entry = manifest_path.parent
        if entry in entries:
            raise ValueError('Shared/multi-weight packages need an explicit grouped migration')
        entries.add(entry)
        manifest = json.loads(manifest_path.read_text())
        if manifest != model.get('archive_snapshot'):
            raise ValueError('Source manifest changed since import: ' + str(manifest_path.relative_to(root)))
        weights = [item for item in manifest['files'] if item.get('role') == 'weights']
        if len(weights) != 1:
            raise ValueError('This migration requires one weight per imported package')
        weight = weights[0]
        payload = inside(root, model['relative_path'])
        expected_payload = inside(entry, weight['path'])
        if payload != expected_payload:
            raise ValueError('Imported weight path was changed; review it before migration')
        if not payload.is_file() or payload.stat().st_size != weight['size']:
            raise ValueError('Missing payload or size mismatch: ' + model['relative_path'])
        if not re.fullmatch(r'[0-9a-f]{64}', weight['sha256']):
            raise ValueError('Missing or invalid original weight hash')
        if model.get('hash', {}).get('sha256') != weight['sha256']:
            raise ValueError('Catalog and original weight hashes differ')
        target = str(Path(model['category']) / payload.name)
        collision = target in occupied or target in targets or inside(root, target).exists()
        if collision:
            target = str(Path(model['category']) / (payload.stem + '--' + weight['sha256'][:12] + payload.suffix))
            if target in targets or target in occupied or inside(root, target).exists():
                target = str(Path(model['category']) / (payload.stem + '--' + weight['sha256'][:12] + '--' + model['id'][:8] + payload.suffix))
        if target in targets or target in occupied or inside(root, target).exists():
            raise ValueError('Could not choose a unique destination')
        targets.add(target)
        supporting = str(Path('.curaitor/supporting') / model['id'] / ('imported-' + migration_id))
        if inside(root, supporting).exists():
            raise ValueError('Source capture destination already exists')
        files = []
        by_path = {item['path']: item for item in manifest['files']}
        for path in sorted(entry.rglob('*')):
            if path.is_symlink():
                raise ValueError('Imported package contains a symlink')
            if not path.is_file():
                continue
            relative = str(path.relative_to(entry))
            original = by_path.get(relative)
            info = file_record(path)
            if original and info['size'] != original['size']:
                raise ValueError('Original source material size mismatch: ' + relative)
            expected = original['sha256'] if original else digest(path)
            is_weight = path == payload
            destination = target if is_weight else str(Path(supporting) / relative)
            if destination in targets and not is_weight:
                raise ValueError('Duplicate destination')
            if not is_weight:
                targets.add(destination)
            record = {'source': str(path.relative_to(root)), 'destination': destination,
                      'sha256': expected, 'kind': 'weights' if is_weight else (original or {}).get('role', 'historical-record'), **info}
            files.append(record)
            claimed_files.add(path)
            plan['weight_bytes' if is_weight else 'support_bytes'] += info['size']
        for original in manifest['files']:
            if inside(entry, original['path']) not in claimed_files:
                raise ValueError('Original manifest file is missing: ' + original['path'])
        for directory in (entry, *entry.parents, *[p for p in entry.rglob('*') if p.is_dir()]):
            if directory == root or not directory.is_relative_to(root / 'library'):
                continue
            plan['directories'][str(directory.relative_to(root))] = file_record(directory)
        plan['models'].append({'id': model['id'], 'before': model, 'target': target,
                               'supporting': supporting, 'files': files, 'collision': collision})
    if any(path.is_symlink() for path in (root / 'library').rglob('*')):
        raise ValueError('Uncataloged symlinks require review before migration')
    unclaimed = [str(path.relative_to(root)) for path in (root / 'library').rglob('*')
                 if path.is_file() and path not in claimed_files]
    if unclaimed:
        raise ValueError('Uncataloged legacy files require review: ' + ', '.join(unclaimed[:5]))
    return plan


def _mkdir(path, root, owner):
    missing = []
    while not path.exists() and path != root:
        missing.append(path)
        path = path.parent
    for directory in reversed(missing):
        directory.mkdir()
        directory.chmod(0o755)
        if os.geteuid() == 0:
            os.chown(directory, owner['uid'], owner['gid'])


def _after_record(item, plan):
    model = copy.deepcopy(item['before'])
    manifest = model['archive_snapshot']
    source = manifest.get('source') or {}
    usage = copy.deepcopy(manifest.get('usage') or {})
    activation = usage.get('activation') or {}
    words = activation.get('trigger_words') or []
    prefixes = activation.get('prompt_prefixes') or ([activation['prompt_prefix']] if activation.get('prompt_prefix') else [])
    usage['activation'] = {**activation, 'status': 'published' if words or prefixes else 'not-published',
                           'trigger_words': words, 'prompt_prefixes': prefixes}
    usage['base_family'] = (manifest.get('compatibility') or {}).get('family')
    usage.setdefault('training', {'status': 'see-source-material'})
    recommended = usage.get('recommended') or {}
    usage['author_guidance'] = '\n\n'.join(str(recommended[key]) for key in ('author_version_guidance', 'author_model_guidance') if recommended.get(key))
    weight = next(record for record in item['files'] if record['kind'] == 'weights')
    original_weight = next(record for record in manifest['files'] if record.get('role') == 'weights')
    published = (original_weight.get('upstream_digest') or {}).get('sha256')
    identity = copy.deepcopy(source)
    if source.get('repo'):
        identity['repo_id'] = source['repo']
    model['relative_path'] = item['target']
    model['filename'] = Path(item['target']).name
    model['archive_manifest_path'] = str(Path(item['supporting']) / 'archive.json')
    material = copy.deepcopy(model.get('preservation') or {})
    # Retain any newer source captures as well as all original imported material.
    captured = material.get('files', []) + [
        {'kind': record['kind'], 'label': record['source'].removeprefix(str(Path(item['before']['archive_manifest_path']).parent) + '/'),
         'path': record['destination'], 'status': 'captured', 'size': record['size'], 'sha256': record['sha256']}
        for record in item['files'] if record['kind'] != 'weights']
    material.update({'migration_id': plan['migration_id'], 'captured_at': material.get('captured_at') or plan['created_at'],
                     'provider': material.get('provider') or model['source'].get('provider'),
                     'identity': material.get('identity') or identity, 'usage': material.get('usage') or usage,
                     'permissions': material.get('permissions') or manifest.get('license') or {},
                     'verification': {'status': 'matched-upstream' if published == weight['sha256'] else 'local-hash-only',
                                      'local_sha256': weight['sha256'], 'published_sha256': published}, 'files': captured})
    model['preservation'] = material
    return model


def _check_file(path, record):
    if not path.is_file() or path.stat().st_size != record['size'] or digest(path) != record['sha256']:
        raise ValueError('Hash/size verification failed: ' + str(path))


def _backup(root, plan, journal):
    backup = journal / 'backup'
    if backup.exists():
        return
    temporary = journal / 'backup.pending'
    if temporary.exists():
        shutil.rmtree(temporary)
    shutil.copytree(root / '.curaitor/models', temporary / 'models')
    for name in ('index.json', 'config.json', 'categories.json'):
        if (root / '.curaitor' / name).is_file():
            shutil.copy2(root / '.curaitor' / name, temporary / name)
    for filename, expected in plan['catalog_sha256'].items():
        if digest(temporary / 'models' / filename) != expected:
            raise ValueError('Catalog changed during backup')
    temporary.rename(backup)


def _validate_plan(plan):
    if plan.get('version') != 1 or not re.fullmatch(r'[a-zA-Z0-9_-]+', plan.get('migration_id', '')):
        raise ValueError('Unsupported or unsafe migration plan')
    for item in plan['models']:
        if not re.fullmatch(r'[0-9a-f-]{36}', item['id']):
            raise ValueError('Invalid planned model ID')
        expected = str(Path('.curaitor/supporting') / item['id'] / ('imported-' + plan['migration_id']))
        if item['supporting'] != expected:
            raise ValueError('Unexpected supporting-file destination')
        category = item['before']['category']
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', category) or Path(item['target']).parent != Path(category):
            raise ValueError('Unexpected weight destination')
        entry = Path(item['before']['archive_manifest_path']).parent
        if not entry.is_relative_to('library'):
            raise ValueError('Unexpected source package')
        for record in item['files']:
            if not Path(record['source']).is_relative_to(entry):
                raise ValueError('Planned source is outside its package')
            expected_file = item['target'] if record['kind'] == 'weights' else str(Path(expected) / Path(record['source']).relative_to(entry))
            if record['destination'] != expected_file:
                raise ValueError('Unexpected planned destination')


def apply_plan(root, plan, progress=None):
    _validate_plan(plan)
    root = Path(root).resolve()
    journal = root / '.curaitor/migrations' / plan['migration_id']
    journal.mkdir(parents=True, exist_ok=True)
    journal.chmod(0o700)
    _backup(root, plan, journal)
    atomic_json(journal / 'plan.json', plan)
    current_ids = sorted(p.stem for p in (root / '.curaitor/models').glob('*.json'))
    if current_ids != plan['catalog_ids']:
        raise ValueError('Catalog membership changed after planning')
    count = 0
    for item in plan['models']:
        catalog_path = root / '.curaitor/models' / (item['id'] + '.json')
        current = json.loads(catalog_path.read_text())
        after = _after_record(item, plan)
        if current not in (item['before'], after):
            raise ValueError('Catalog edits detected after planning; refusing to overwrite them')
        before_stats = {}
        for record in item['files']:
            source = inside(root, record['source'])
            destination = inside(root, record['destination'])
            if source.exists() and destination.exists():
                raise ValueError('Both source and destination exist; refusing to overwrite')
            if source.exists():
                _check_file(source, record)
                info = source.stat()
                before_stats[record['source']] = (info.st_size, info.st_mtime_ns, info.st_ino)
            else:
                _check_file(destination, record)
        for record in item['files']:
            source = inside(root, record['source'])
            destination = inside(root, record['destination'])
            if source.exists() and destination.exists():
                raise ValueError('Both source and destination exist; refusing to overwrite')
            if source.exists():
                info = source.stat()
                if before_stats[record['source']] != (info.st_size, info.st_mtime_ns, info.st_ino):
                    raise ValueError('Source changed during migration')
                _mkdir(destination.parent, root, plan['owner'])
                atomic_json(journal / 'state.json', {'status': 'moving', 'model_id': item['id'], 'source': record['source'], 'destination': record['destination'], 'models_complete': count})
                # Offline migration only. EXDEV fails safely; no silent copy/delete fallback.
                source.rename(destination)
            _check_file(destination, record)
            destination.chmod(0o644)
            if os.geteuid() == 0:
                os.chown(destination, plan['owner']['uid'], plan['owner']['gid'])
        _mkdir(inside(root, item['supporting']), root, plan['owner'])
        path_map = [{'from': record['source'], 'to': record['destination'], 'sha256': record['sha256']} for record in item['files']]
        map_path = inside(root, str(Path(item['supporting']) / 'path-map.json'))
        atomic_json(map_path, {'migration_id': plan['migration_id'], 'files': path_map}, 0o644)
        if os.geteuid() == 0:
            os.chown(map_path, plan['owner']['uid'], plan['owner']['gid'])
        atomic_json(catalog_path, after, 0o644)
        if os.geteuid() == 0:
            os.chown(catalog_path, plan['owner']['uid'], plan['owner']['gid'])
        count += 1
        atomic_json(journal / 'state.json', {'status': 'running', 'models_complete': count, 'models_total': len(plan['models'])})
        if progress:
            progress({'phase': 'model-complete', 'models_complete': count, 'models_total': len(plan['models'])})
    index = [json.loads(path.read_text()) for path in sorted((root / '.curaitor/models').glob('*.json'))]
    atomic_json(root / '.curaitor/index.json', index, 0o644)
    if os.geteuid() == 0:
        os.chown(root / '.curaitor/index.json', plan['owner']['uid'], plan['owner']['gid'])
    for relative in sorted(plan['directories'], key=lambda p: len(Path(p).parts), reverse=True):
        directory = inside(root, relative)
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    result = {'status': 'complete', 'models_complete': count, 'weight_bytes': plan['weight_bytes'],
              'support_bytes': plan['support_bytes'], 'files_verified': sum(len(item['files']) for item in plan['models'])}
    atomic_json(journal / 'state.json', result)
    return result


def rollback_plan(root, plan):
    _validate_plan(plan)
    root = Path(root).resolve()
    journal = root / '.curaitor/migrations' / plan['migration_id']
    # Preflight every moved file and catalog record before changing anything.
    for item in plan['models']:
        current = json.loads((root / '.curaitor/models' / (item['id'] + '.json')).read_text())
        if current not in (item['before'], _after_record(item, plan)):
            raise ValueError('Catalog was edited after migration; automatic rollback would overwrite edits')
        for record in item['files']:
            source, dest = inside(root, record['source']), inside(root, record['destination'])
            if source.exists() and dest.exists():
                raise ValueError('Both old and new paths exist; review before rollback')
            if dest.exists():
                _check_file(dest, record)
            elif not source.is_file():
                raise ValueError('Original and migrated files are both missing')
    for item in reversed(plan['models']):
        for record in reversed(item['files']):
            source, dest = inside(root, record['source']), inside(root, record['destination'])
            if dest.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                dest.rename(source)
            source.chmod(record['mode'])
            if os.geteuid() == 0:
                os.chown(source, record['uid'], record['gid'])
        backup_path = journal / 'backup/models' / (item['id'] + '.json')
        shutil.copy2(backup_path, root / '.curaitor/models' / backup_path.name)
        if os.geteuid() == 0:
            info = plan['catalog_info'][backup_path.name]
            os.chown(root / '.curaitor/models' / backup_path.name, info['uid'], info['gid'])
    for relative, info in sorted(plan['directories'].items(), key=lambda pair: len(Path(pair[0]).parts), reverse=True):
        path = inside(root, relative)
        if path.exists():
            path.chmod(info['mode'])
            if os.geteuid() == 0:
                os.chown(path, info['uid'], info['gid'])
    if (journal / 'backup/index.json').exists():
        shutil.copy2(journal / 'backup/index.json', root / '.curaitor/index.json')
        if os.geteuid() == 0 and plan.get('index_info'):
            info = plan['index_info']
            os.chown(root / '.curaitor/index.json', info['uid'], info['gid'])
    atomic_json(journal / 'state.json', {'status': 'rolled-back'})
    return {'status': 'rolled-back', 'models': len(plan['models'])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path('/library'))
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--migration-id')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--rollback', action='store_true')
    parser.add_argument('--offline-confirmed', action='store_true')
    args = parser.parse_args()
    if args.apply or args.rollback:
        if not args.offline_confirmed or (args.apply and args.rollback):
            parser.error('Stop curAItor first, confirm --offline-confirmed, and choose apply OR rollback')
        import fcntl
        lock_path = args.root / '.curaitor/.layout-migration.lock'
        with lock_path.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            plan = json.loads(args.plan.read_text())
            result = rollback_plan(args.root, plan) if args.rollback else apply_plan(args.root, plan, lambda value: print(json.dumps(value), flush=True))
    else:
        plan = make_plan(args.root, args.migration_id)
        atomic_json(args.plan, plan)
        result = {'status': 'planned', 'models': len(plan['models']), 'weight_bytes': plan['weight_bytes'],
                  'support_bytes': plan['support_bytes'], 'filename_collisions': sum(item['collision'] for item in plan['models']),
                  'files': sum(len(item['files']) for item in plan['models'])}
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    main()

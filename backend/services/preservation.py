"""Capture upstream source material separately from editable catalog metadata."""
import asyncio
import hashlib
import ipaddress
import json
from io import BytesIO
import re
import socket
import os
import shutil
import uuid
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit, urljoin

import httpx
from PIL import Image

from .. import config
from ..utils import get_now, to_iso, safe_resolve, sanitize_filename
from . import metadata
from .descriptions import _prose
from .civitai import is_civitai_url
from .thumbnails import card_from_capture, store_card

MAX_DOCUMENT_BYTES = 32 * 1024 * 1024
MAX_PREVIEWS = 20


def validate_public_url(url: str) -> None:
    parsed = urlsplit(url)
    hostname = parsed.hostname or ''
    allowed = ('civitai.com', 'civitai.red', 'civitai.green', 'huggingface.co', 'hf.co', 'github.com', 'githubusercontent.com',
               'xethub.hf.co')
    if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443)
            or not any(hostname == host or hostname.endswith('.' + host) for host in allowed)):
        raise ValueError('External source host is not supported for automatic capture')
    addresses = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError('Source URL does not resolve to public internet addresses')


async def fetch_document(url: str, provider: str | None = None) -> bytes:
    """Bound streamed bytes and validate every redirect; never forward credentials."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(15, read=30), follow_redirects=False) as client:
        for _ in range(8):
            await asyncio.to_thread(validate_public_url, url)
            hostname = urlsplit(url).hostname
            headers = {}
            if provider == 'huggingface' and hostname == 'huggingface.co' and config.HUGGINGFACE_TOKEN:
                headers['Authorization'] = 'Bearer ' + config.HUGGINGFACE_TOKEN
            elif provider == 'civitai' and hostname == 'civitai.com' and config.CIVITAI_API_KEY:
                # The key is issued for civitai.com only; mirror hosts get content requests without it.
                headers['Authorization'] = 'Bearer ' + config.CIVITAI_API_KEY
            async with client.stream('GET', url, headers=headers) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers['location'])
                    continue
                response.raise_for_status()
                if int(response.headers.get('content-length', 0)) > MAX_DOCUMENT_BYTES:
                    raise ValueError('Supporting file exceeds the 32 MiB capture limit')
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_DOCUMENT_BYTES:
                        raise ValueError('Supporting file exceeds the 32 MiB capture limit')
                return bytes(data)
    raise ValueError('Too many source redirects')


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []
        self.active = None

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            href = dict(attrs).get('href', '')
            self.active = [href, '']
            if urlsplit(href).path.lower().endswith('.json'):
                self.urls.append(href)


    def handle_data(self, data):
        if self.active:
            self.active[1] += data

    def handle_endtag(self, tag):
        if tag == 'a' and self.active:
            if 'workflow' in self.active[1].lower():
                self.urls.append(self.active[0])
            self.active = None


def civitai_usage(model: dict, version: dict) -> dict:
    words = [word for word in (version.get('trainedWords') or []) if isinstance(word, str) and word.strip()]
    guidance = '\n\n'.join(filter(None, [version.get('description'), model.get('description')]))
    plain = _prose(guidance)
    activation_guidance = _prose(version.get('description') or '')
    if not activation_guidance and len(model.get('modelVersions') or []) == 1:
        activation_guidance = _prose(model.get('description') or '')
    explicit = re.search(r'\bno trigger(?: words?)?s? (?:is |are )?(?:needed|required|necessary)\b', activation_guidance, re.I)
    activation = {'status': 'published' if words else 'explicit-none' if explicit else 'not-published',
                  'trigger_words': words, 'prompt_prefixes': [],
                  'evidence': explicit.group(0) if explicit and not words else None}
    # Retain settings as the author/API supplied them; do not invent defaults.
    recommended = {key: version[key] for key in ('recommendedSettings', 'settings', 'strength', 'clipSkip')
                   if version.get(key) is not None}
    strength = re.findall(r'(?:lora\s+)?(?:strength|weight)\s*(?:[:=]|of|between)?\s*(-?\d+(?:\.\d+)?(?:\s*[-–]\s*\d+(?:\.\d+)?)?)', plain, re.I)
    if strength:
        recommended['author_strength_statements'] = strength
    prefix = re.findall(r'(?:prompt prefix|prefix)\s*:\s*([^\n]+)', plain, re.I)
    activation['prompt_prefixes'] = prefix
    training = version.get('trainingDetails')
    return {'base_family': version.get('baseModel'), 'activation': activation,
            'recommended': recommended, 'author_guidance': plain,
            'training': {'status': 'published' if training else 'not-published',
                         'details': training, 'training_status': version.get('trainingStatus')}}


def _hf_kind(filename: str) -> str | None:
    name = Path(filename).name.lower()
    if name.startswith(('readme', 'modelcard', 'model_card')):
        return 'description'
    if name.startswith(('license', 'licence', 'copying', 'notice')):
        return 'license'
    if name.endswith('.index.json'):
        return 'shard-index'
    if 'chat_template' in name or name.endswith(('.jinja', '.jinja2')):
        return 'chat-template'
    if name.startswith(('tokenizer', 'vocab', 'merges', 'special_tokens', 'added_tokens', 'spiece', 'sentencepiece')):
        return 'tokenizer'
    if name.endswith(('.json', '.yaml', '.yml')) and 'config' in name:
        return 'config'
    if name.endswith('.json') and 'workflow' in filename.lower():
        return 'workflow'
    return None


def rebase_capture(capture: dict, prefix: str) -> dict:
    """Return a copy whose captured paths are library-relative under ``prefix``."""
    rebased = dict(capture)
    rebased['files'] = [{**item, 'path': f"{prefix}/{item['path']}"} if item.get('path') else dict(item)
                        for item in capture['files']]
    return rebased


async def capture_material(root: Path, prefix: str, provider: str, context: dict, local_sha256: str | None) -> dict:
    """Capture source material into ``root``; returned paths are ``prefix``-relative.

    ``capture.json`` inside ``root`` records root-relative paths, so it remains
    meaningful wherever the bundle is copied.
    """
    generation = uuid.uuid4().hex
    root.mkdir(parents=True, exist_ok=False)
    capture = {'generation': generation, 'captured_at': to_iso(get_now()), 'provider': provider, 'files': [], 'usage': {},
               'verification': {'local_sha256': local_sha256}, 'identity': {}, 'permissions': {}}

    def save(path, data, kind, label=None):
        if isinstance(data, str):
            data = data.encode('utf-8')
        dest = safe_resolve(root, path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        record = {'kind': kind, 'label': label or path, 'status': 'captured',
                  'path': path, 'size': len(data),
                  'sha256': hashlib.sha256(data).hexdigest()}
        capture['files'].append(record)
        return record

    def save_json(path, data, kind, label=None):
        return save(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n', kind, label)

    def unavailable(kind, label, reason, url=None):
        record = {'kind': kind, 'label': label, 'status': 'unavailable', 'reason': reason}
        if url:
            record['url'] = url
        capture['files'].append(record)

    semaphore = asyncio.Semaphore(4)
    async def retrieve(url, path, kind, label=None, expected=None):
        async with semaphore:
            try:
                data = await fetch_document(url, provider)
                if expected and hashlib.sha256(data).hexdigest() != expected.lower():
                    raise ValueError('Supporting file SHA-256 does not match upstream')
                if kind == 'workflow' and path.endswith('.json'):
                    if not isinstance(json.loads(data), (dict, list)):
                        raise ValueError('Linked workflow is not a JSON object or list')
                embedded = None
                if kind == 'preview' and not path.endswith(('.mp4', '.webm')):
                    try:
                        with Image.open(BytesIO(data)) as image:
                            embedded = image.info.get('workflow')
                            image.verify()
                    except Exception:
                        raise ValueError('Preview response is not a valid image')
                record = save(path, data, kind, label)
                record['source_url'] = url
                if embedded:
                    try:
                        workflow = json.loads(embedded)
                        if isinstance(workflow, dict):
                            save_json('workflows/' + Path(path).stem + '-embedded.json', workflow, 'workflow', 'Workflow embedded in ' + (label or path))
                    except (ValueError, TypeError):
                        pass
                if expected:
                    record['verification'] = 'matched-upstream'
            except (httpx.HTTPError, ValueError, OSError) as exc:
                reason = f'Upstream returned HTTP {exc.response.status_code}' if isinstance(exc, httpx.HTTPStatusError) else str(exc) if isinstance(exc, ValueError) else 'Source could not be downloaded'
                unavailable(kind, label or path, reason, url)

    jobs = []
    if provider == 'civitai':
        model, version, selected = (context[key] for key in ('model', 'version', 'file'))
        capture['identity'] = {'model_id': model['id'], 'version_id': version['id'], 'file_id': selected['id'],
                               'filename': selected['name'], 'published_sha256': context['sha256']}
        capture['verification'].update(status='matched-upstream' if local_sha256 == context['sha256'] else 'not-verified', published_sha256=context['sha256'])
        capture['usage'] = civitai_usage(model, version)
        capture['permissions'] = {key: value for key, value in model.items()
                                  if key.startswith('allow') or key in ('license', 'licenseUrl')}
        save_json('model.json', model, 'metadata', 'Complete model API response')
        save_json('version.json', version, 'metadata', 'Complete version API response')
        save('model-description.html', model.get('description') or '', 'description', 'Original model description')
        save('version-description.html', version.get('description') or '', 'description', 'Original version description')
        save_json('permissions.json', capture['permissions'], 'permissions', 'Publisher permissions')
        save_json('usage.json', capture['usage'], 'usage', 'Structured usage and training information')
        if not any('license' in (f.get('type', '') + f.get('name', '')).lower() for f in version.get('files', [])):
            unavailable('license', 'License text', 'No separate license text was published; publisher permission fields are preserved')
        links = _Links()
        links.feed((model.get('description') or '') + (version.get('description') or ''))
        for index, url in enumerate(dict.fromkeys(links.urls)):
            if index >= 20:
                unavailable('workflow', 'Linked workflow', 'Workflow capture limit reached', url)
                continue
            if url.startswith('https://github.com/') and '/blob/' in url:
                url = url.replace('https://github.com/', 'https://raw.githubusercontent.com/', 1).replace('/blob/', '/', 1)
            suffix = Path(urlsplit(url).path).suffix.lower()
            if suffix not in ('.json', '.png', '.webp', '.zip'):
                suffix = '.download'
            jobs.append(retrieve(url, f'workflows/linked-{index+1:02d}{suffix}', 'workflow', 'Supplied linked workflow'))
        images = version.get('images', [])
        for index, image in enumerate(images):
            label = f'Preview {index+1}'
            if index >= MAX_PREVIEWS:
                unavailable('preview', label, 'Preview capture limit reached', image.get('url'))
                continue
            save_json(f'previews/{index+1:02d}.json', image,
                      'generation-metadata' if image.get('meta') else 'preview-metadata', label + ' source metadata')
            if not image.get('meta'):
                unavailable('generation-metadata', label + ' generation settings', 'No generation metadata was published for this preview')
            url = image.get('url')
            if url:
                suffix = Path(urlsplit(url).path).suffix.lower()
                if image.get('type') == 'video' and suffix not in ('.mp4', '.webm'):
                    suffix = '.mp4'  # Civitai sometimes names video previews .jpeg
                elif suffix not in ('.png', '.jpg', '.jpeg', '.webp', '.gif', '.mp4', '.webm'):
                    suffix = '.image'
                jobs.append(retrieve(url, f'previews/{index+1:02d}{suffix}', 'preview', label))
            meta = image.get('meta') or {}
            if isinstance(meta, dict):
                for key in ('workflow', 'comfyWorkflow'):
                    if isinstance(meta.get(key), dict):
                        save_json(f'workflows/preview-{index+1:02d}-{key}.json', meta[key], 'workflow', 'Workflow supplied with ' + label)
        if not images:
            unavailable('preview', 'Previews', 'No previews were published for this version')
        for item in version.get('files', []):
            if item['id'] == selected['id'] or item.get('type') == 'Model':
                continue
            name = sanitize_filename(item.get('name') or str(item['id']))
            kind = 'license' if 'license' in name.lower() else 'workflow' if 'workflow' in name.lower() else 'attachment'
            if item.get('sizeKB', 0) * 1024 > MAX_DOCUMENT_BYTES:
                unavailable(kind, name, 'Supporting file exceeds the 32 MiB capture limit')
            else:
                jobs.append(retrieve(f"https://civitai.com/api/download/models/{version['id']}?fileId={item['id']}",
                                     f"attachments/{item['id']}-{name}", kind, name, (item.get('hashes') or {}).get('SHA256')))
    elif provider == 'huggingface':
        info, files, parsed = (context[key] for key in ('info', 'files', 'parsed'))
        capture['identity'] = {'repo_id': parsed['repo_id'], 'commit': info['commit'], 'filename': parsed['filename']}
        expected = context.get('sha256')
        capture['verification'].update(status='matched-upstream' if expected and local_sha256 == expected else 'not-verified' if not local_sha256 else 'local-hash-only', published_sha256=expected)
        save_json('repository.json', info.get('raw', info), 'metadata', 'Complete pinned repository API response')
        save_json('files.json', files, 'metadata', 'Pinned repository file inventory')
        card_data = info.get('raw', {}).get('cardData') or {}
        capture['usage'] = {'base_family': card_data.get('base_model'),
                            'activation': {'status': 'not-published', 'trigger_words': [], 'prompt_prefixes': []},
                            'training': {'status': 'see-source-material'}}
        capture['permissions'] = {key: card_data[key] for key in ('license', 'license_name', 'license_link') if card_data.get(key)}
        training = {key: card_data[key] for key in ('datasets', 'training', 'trainingDetails', 'training_parameters') if card_data.get(key)}
        capture['usage']['training'] = {'status': 'published' if training else 'not-published', 'details': training or None}
        instance_prompt = card_data.get('instance_prompt')
        if instance_prompt:
            capture['usage']['activation'] = {'status': 'published', 'trigger_words': [],
                                               'prompt_prefixes': [instance_prompt], 'evidence': 'HF model-card instance_prompt'}
        selected_dir = Path(parsed['filename']).parent
        parents = {selected_dir, *selected_dir.parents}
        for item in files:
            name = item['filename']
            kind = _hf_kind(name)
            if not kind:
                continue
            if Path(name).parent not in parents and not any(Path(name).parent == parent / 'tokenizer' for parent in parents) and kind not in ('description', 'license'):
                continue
            if item.get('size', 0) > MAX_DOCUMENT_BYTES:
                unavailable(kind, name, 'Supporting file exceeds the 32 MiB capture limit')
                continue
            jobs.append(retrieve(item['download_url'], 'files/' + name, kind, name, item.get('sha256')))
    await asyncio.gather(*jobs)
    if provider == 'civitai' and not any(item['kind'] == 'workflow' for item in capture['files']):
        unavailable('workflow', 'Supplied workflows', 'No linked or embedded workflow was published in the source metadata')
    if provider == 'huggingface':
        for item in capture['files']:
            if item.get('status') == 'captured' and item['kind'] in ('tokenizer', 'config') and item['path'].endswith('.json'):
                try:
                    data = json.loads(safe_resolve(root, item['path']).read_text())
                    if isinstance(data, dict) and data.get('chat_template'):
                        capture['files'].append({**item, 'kind': 'chat-template', 'label': 'Chat template embedded in ' + item['label']})
                        break
                except (ValueError, OSError):
                    pass
    if provider == 'huggingface':
        for kind in ('description', 'license', 'config', 'tokenizer', 'chat-template', 'shard-index', 'workflow'):
            if not any(item['kind'] == kind for item in capture['files']):
                unavailable(kind, kind.replace('-', ' ').capitalize(), 'No separate matching file was published at the selected commit')
    save_json('capture.json', {key: value for key, value in capture.items()}, 'manifest', 'Source capture inventory')
    return rebase_capture(capture, prefix)


def preservation_view(model) -> dict | None:
    """One presentation shape for new captures and existing imported archives."""
    from .descriptions import _details
    if model.preservation:
        view = dict(model.preservation)
    elif model.archive_snapshot and model.archive_manifest_path:
        manifest = model.archive_snapshot
        original_usage = manifest.get('usage') or {}
        activation = original_usage.get('activation') or {}
        words = activation.get('trigger_words') or []
        view = {'provider': model.source.provider, 'identity': manifest.get('source', {}),
                'verification': {'status': 'recorded-at-import', 'local_sha256': (model.hash or {}).get('sha256')},
                'usage': {'base_family': manifest.get('compatibility', {}).get('family'),
                          'activation': {'status': 'published' if words else 'not-published', 'trigger_words': words,
                                         'prompt_prefixes': [activation['prompt_prefix']] if activation.get('prompt_prefix') else []},
                          'recommended': original_usage.get('recommended', {}),
                          'training': {'status': 'see-source-material'},
                          'author_guidance': ''},
                'permissions': manifest.get('license', {}),
                'files': [{'kind': f.get('role'), 'label': f['path'], 'path': f['path'], 'status': 'captured',
                           'size': f.get('size'), 'sha256': f.get('sha256'), 'origin': 'archive'}
                          for f in manifest.get('files', []) if f.get('role') != 'weights']}
    else:
        return None
    from .portable_catalog import current_verification
    view['current_verification'] = current_verification(model)
    view['portable'] = bool(model.portable)
    usage = view.get('usage', {})
    view['settings_markdown'] = _details(usage.get('recommended') or {})
    view['training_markdown'] = _details(usage.get('training', {}).get('details') or {})
    view['permissions_markdown'] = _details(view.get('permissions') or {})
    return view


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


async def refresh_material(model_id: str):
    """Re-verify source identity and replace only the preserved-source fields.

    Personal metadata and payload bytes never change. A confirmed local hash
    mismatch is persisted as its own outcome and clears the current verified
    claim; network/capture failures retain the previous record unchanged.
    """
    from . import civitai, huggingface
    from .metadata import load_model, save_model, metadata_write_lock
    from .portable import assets_path, PortableError
    from .portable_catalog import persist_model, record_verification, transfers_dir
    model = load_model(model_id)
    if not model:
        raise ValueError('Model not found')
    payload = safe_resolve(config.LIBRARY_PATH, model.relative_path)
    original_stat = payload.stat()
    local_hash = await asyncio.to_thread(_file_hash, payload)
    provider = model.source.provider
    if provider in (None, 'manual', 'url') and is_civitai_url(model.source.url):
        provider = 'civitai'  # source URL saved before civitai.red/.green were recognised
    published = None
    unpinned_revision = None
    if provider == 'civitai':
        if model.source.version_id:
            url = f'https://civitai.com/api/download/models/{model.source.version_id}'
        else:
            original_source = (model.archive_snapshot or {}).get('source') or {}
            url = original_source.get('url') or model.source.url or ''
        if model.source.file_id:
            # Exact file identity is known: resolve it, then compare bytes ourselves.
            context = await civitai.resolve_file(url, model.source.model_id, model.source.version_id,
                                                model.source.file_id)
        else:
            context = await civitai.resolve_file(url, model.source.model_id, model.source.version_id,
                                                None, local_sha256=local_hash)
        published = context['sha256']
    elif provider == 'huggingface':
        repo_id, commit, filename = model.source.repo_id, model.source.commit, model.source.filename
        if not repo_id or not commit:
            # Identity may only exist as the source URL (pasted by hand, or saved before parsing).
            parsed = huggingface.parse_hf_url(model.source.url or '') or {}
            if parsed and (not repo_id or parsed['repo_id'] == repo_id):
                repo_id = parsed['repo_id']
                filename = filename or parsed['filename']
                revision = parsed['revision']
                if re.fullmatch(r'[0-9a-fA-F]{40}', revision):
                    commit = revision
                else:
                    # A branch or tag only becomes a pin once the local bytes match it below.
                    commit = (await huggingface.get_repo_info(repo_id, revision))['commit']
                    unpinned_revision = revision
        if not repo_id or not commit:
            raise ValueError('A pinned Hugging Face repository and commit are required to refresh this model. '
                             'Set the source to the model\'s Hugging Face URL, then refresh.')
        commit = huggingface._full_commit(commit)
        info = await huggingface.get_repo_info(repo_id, commit)
        files = await huggingface.list_repo_files(repo_id, commit)
        selected = next((f for f in files if f['filename'] == filename), None)
        if selected is None:
            matches = [f for f in files if f.get('sha256') == local_hash]
            selected = matches[0] if len(matches) == 1 else None
        if selected is None:
            raise ValueError('Cannot identify the original file at the pinned Hugging Face commit')
        published = selected.get('sha256')
        context = {'info': info, 'files': files, 'parsed': {'repo_id': repo_id, 'filename': selected['filename']},
                   'sha256': published, 'repo_id': repo_id, 'commit': commit}
        if unpinned_revision and not published:
            # Without a published digest the bytes cannot be matched, so the branch's commit proves nothing.
            raise ValueError(f'Hugging Face publishes no SHA-256 for this file on "{unpinned_revision}", so it '
                             'cannot be matched to a commit. Set the source to a URL pinned to the commit you '
                             'downloaded (…/tree/<commit> or …/blob/<commit>/<file>), then refresh.')
        if unpinned_revision and published and published.lower() != local_hash:
            # Upstream may simply have moved on; that is not evidence the local file is wrong.
            raise ValueError(f'The file on Hugging Face "{unpinned_revision}" no longer matches the local copy. '
                             'Set the source to a URL pinned to the commit you downloaded '
                             '(…/tree/<commit> or …/blob/<commit>/<file>), then refresh.')
    else:
        raise ValueError('No Civitai or Hugging Face source is recorded for this model. Add its Civitai version '
                         'URL or pinned Hugging Face file URL as the source, then refresh.')

    if published and published.lower() != local_hash:
        _persist_mismatch(model_id, model.relative_path, local_hash, original_stat, published)
        raise ValueError('Local file does not match the published SHA-256; current verification was cleared '
                         'and the previous source record retained')

    # Capture into staging first. A catalog-only model is adopted (sidecar and assets
    # published beside the file, as a download would) only after the capture succeeded,
    # and the adoption is rolled back if the refresh fails afterwards.
    stage = transfers_dir() / f'refresh-{uuid.uuid4().hex}'
    capture_root = stage / 'source'
    final_prefix = str(assets_path(Path(model.relative_path)) / 'source')
    card = (None, None)
    try:
        captured = await capture_material(capture_root, final_prefix, provider, context, local_hash)
        if not model.thumbnail and 'thumbnail' not in (model.overrides or []):
            card = await card_from_capture(captured, capture_root, final_prefix)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise

    from .portable_catalog import adopt_model, unadopt_model
    saved = False
    replaced = None
    target = None
    legacy = None
    current = None
    try:
        with metadata_write_lock:
            # Reload after network I/O so concurrent personal edits are never overwritten.
            current = load_model(model_id)
            if current is None:
                raise ValueError('Model was removed during source capture')
            if current.relative_path != model.relative_path:
                raise ValueError('Model path changed during source capture; retry the refresh')
            current_stat = payload.stat()
            if (current_stat.st_size, current_stat.st_mtime_ns, current_stat.st_ino) != (original_stat.st_size, original_stat.st_mtime_ns, original_stat.st_ino):
                raise ValueError('Model bytes changed during source capture; retry the refresh')
            if not current.portable:
                legacy = current.model_copy(deep=True)
                current = adopt_model(model_id)
            assets = assets_path(payload)
            if assets.is_symlink():
                raise PortableError('The assets directory is a symlink; refusing to write into it')
            target = assets / 'source'
            assets.mkdir(exist_ok=True)
            if os.path.lexists(target):
                replaced = assets / f'.source-replaced-{uuid.uuid4().hex}'
                os.rename(target, replaced)
            os.rename(capture_root, target)
            # Keep exported material that lives outside the replaced source capture.
            assets_prefix = str(assets_path(Path(current.relative_path))) + '/'
            kept = [item for item in (current.preservation or {}).get('files', [])
                    if item.get('path') and not item['path'].startswith(final_prefix + '/')
                    and item['path'].startswith(assets_prefix)]
            captured = {**captured, 'files': captured['files'] + kept}
            current.preservation = captured
            if provider == 'civitai':
                identity = captured['identity']
                for key in ('model_id', 'version_id', 'file_id', 'published_sha256'):
                    setattr(current.source, key, identity[key])
            elif provider == 'huggingface':
                current.source.repo_id, current.source.commit = context['repo_id'], context['commit']
                if published:
                    current.source.published_sha256 = published.lower()
            _fill_like_download(current, provider, context, captured, card)
            record_verification(current, local_hash, current_stat, published=published)
            persist_model(current)
            saved = True
    finally:
        if not saved:
            if target is not None and target.exists() and not os.path.lexists(capture_root):
                os.rename(target, capture_root)
            if replaced is not None and replaced.exists():
                os.rename(replaced, target)
            if legacy is not None:
                unadopt_model(legacy)
        elif replaced is not None:
            shutil.rmtree(replaced, ignore_errors=True)
        shutil.rmtree(stage, ignore_errors=True)
    return preservation_view(current)


def _persist_mismatch(model_id: str, relative_path: str, local_hash: str, stat, published: str) -> None:
    """Record a confirmed mismatch; if that fails, still clear the active verified claim."""
    from .metadata import load_model, save_model, metadata_write_lock, rebuild_index
    from .portable_catalog import persist_model, record_verification
    with metadata_write_lock:
        current = load_model(model_id)
        if current is None or current.relative_path != relative_path:
            return
        record_verification(current, local_hash, stat, published=published)
        try:
            persist_model(current)
        except Exception as exc:
            fallback = load_model(model_id)
            if fallback is not None:
                fallback.verification = {**(fallback.verification or {}), 'current': 'unverified'}
                save_model(fallback)
                rebuild_index()
            raise ValueError(f'Local file does not match the published SHA-256, and the mismatch could not be '
                             f'saved ({exc}); the model is now shown as unverified') from exc


def _default_name(filename: str) -> str:
    """The name scan suggests for a file (extension removed, separators as spaces)."""
    return re.sub(r'[_-]', ' ', Path(filename).stem)


def _fill_like_download(model, provider: str, context: dict, captured: dict, card=(None, None)) -> None:
    """Fill what a curAItor download would have recorded, never replacing personal values.

    A field counts as personal when it is in ``overrides`` or holds a non-default value.
    """
    from .library import suggest_file_format
    overrides = set(model.overrides or [])
    if provider == 'civitai':
        version, source_model, selected = context['version'], context['model'], context['file']
        model.source.filename = model.source.filename or selected.get('name')
        model.source.download_url = model.source.download_url or context.get('download_url')
        if 'name' not in overrides and source_model.get('name') and model.name == _default_name(model.filename):
            model.name = source_model['name']
        if 'base_model' not in overrides and not model.base_model and version.get('baseModel'):
            model.base_model = version['baseModel']
    elif provider == 'huggingface':
        from . import huggingface
        filename = context['parsed']['filename']
        model.source.filename = model.source.filename or filename
        if not model.source.download_url and model.source.repo_id and model.source.commit:
            model.source.download_url = huggingface.get_download_url(model.source.repo_id, filename, model.source.commit)
    if 'description' not in overrides and not (model.description or '').strip():
        from .descriptions import build_description
        cards = [{'path': item['path'], 'role': 'model-card'} for item in captured['files']
                 if item.get('kind') == 'description' and item.get('status') == 'captured']
        if cards:
            model.description = build_description({'files': cards}, config.LIBRARY_PATH)
    suggestion = suggest_file_format(model.filename) or {}
    merged = dict(model.format or {})
    for key, value in suggestion.items():
        if key not in merged and f'format.{key}' not in overrides:
            merged[key] = value
    model.format = merged or None
    # Uploading or deleting a thumbnail is personal; refresh never replaces that choice.
    if not model.thumbnail and 'thumbnail' not in overrides and any(card):
        fields = store_card(model.id, *card)
        model.thumbnail, model.thumbnail_video = fields['thumbnail'], fields['thumbnail_video']


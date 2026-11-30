"""Real temporary bytes exercise exact identity, source capture, refresh, and failure boundaries."""
import asyncio
import hashlib
import json
from io import BytesIO
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from backend import config
from backend.schemas.model import ModelMetadata, ModelSource
from backend.services import civitai, metadata, preservation, retrieval

PAYLOAD = b'verified lora weights'
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
DOWNLOAD = 'https://civitai.com/api/download/models/20?fileId=30'


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'LIBRARY_PATH', tmp_path)
    monkeypatch.setattr(config, 'CIVITAI_API_KEY', '')
    monkeypatch.setattr(config, 'HUGGINGFACE_TOKEN', '')
    for name, relative in {'METADATA_DIR': '.curaitor', 'MODELS_DIR': '.curaitor/models',
                           'THUMBNAILS_DIR': '.curaitor/thumbnails', 'INDEX_FILE': '.curaitor/index.json',
                           'CONFIG_FILE': '.curaitor/config.json', 'CATEGORIES_FILE': '.curaitor/categories.json'}.items():
        monkeypatch.setattr(metadata, name, tmp_path / relative)
    monkeypatch.setattr(retrieval, 'THUMBNAILS_DIR', tmp_path / '.curaitor/thumbnails')
    return tmp_path


@pytest.fixture
def source(monkeypatch):
    model = {'id': 10, 'name': 'Example', 'description': '<p>Full original description with <a href="https://example.com">a link</a>.</p>',
             'allowCommercialUse': ['Image'], 'allowDerivatives': False, 'modelVersions': []}
    version = {'id': 20, 'modelId': 10, 'baseModel': 'Example family', 'description': '<p>Version guidance.</p>',
               'trainedWords': [], 'trainingDetails': {'epochs': 4}, 'images': [],
               'recommendedSettings': {'strength': 0.7},
               'files': [{'id': 30, 'name': 'model.safetensors', 'type': 'Model', 'sizeKB': 1,
                          'hashes': {'SHA256': DIGEST}, 'downloadUrl': DOWNLOAD}]}
    model['modelVersions'] = [version]
    monkeypatch.setattr(civitai, 'get_model_raw', AsyncMock(return_value=model))
    monkeypatch.setattr(civitai, 'get_version_raw', AsyncMock(return_value=version))
    return model, version


def install_transport(monkeypatch, respond):
    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: client_type(transport=httpx.MockTransport(respond), **kwargs))


def test_civitai_download_preserves_identity_originals_and_usage(source, monkeypatch, isolated):
    install_transport(monkeypatch, lambda request: httpx.Response(200, content=PAYLOAD))
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai',
                                                description='My editable description'))
    assert (model.source.model_id, model.source.version_id, model.source.file_id) == (10, 20, 30)
    assert model.source.published_sha256 == DIGEST
    assert model.preservation['verification']['status'] == 'matched-upstream'
    assert model.preservation['usage']['activation']['status'] == 'not-published'
    assert model.preservation['usage']['base_family'] == 'Example family'
    assert model.preservation['usage']['training']['details'] == {'epochs': 4}
    assert model.preservation['permissions']['allowDerivatives'] is False
    assert model.description == 'My editable description'
    captured = {file['label']: file for file in model.preservation['files'] if file['status'] == 'captured'}
    original = isolated / captured['Complete version API response']['path']
    assert json.loads(original.read_text()) == source[1]
    html = isolated / captured['Original model description']['path']
    assert html.read_text() == source[0]['description']
    assert (isolated / model.relative_path).read_bytes() == PAYLOAD


def test_wrong_civitai_hash_never_publishes_model_or_supporting_files(source, monkeypatch, isolated):
    install_transport(monkeypatch, lambda request: httpx.Response(200, content=b'corrupt'))
    with pytest.raises(ValueError, match='SHA-256'):
        asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    assert not (isolated / 'loras/model.safetensors').exists()
    assert metadata.load_all_models() == []
    assert not list(isolated.rglob('*.downloading*'))
    assert not (isolated / '.curaitor/supporting').exists()


@pytest.mark.parametrize('change,error', [('model', 'does not belong'), ('file', 'not found'), ('hash', 'valid SHA-256')])
def test_civitai_resolution_fails_closed(source, change, error):
    _, version = source
    if change == 'model':
        version['modelId'] = 999
    if change == 'file':
        version['files'][0]['id'] = 999
    if change == 'hash':
        version['files'][0]['hashes'] = {}
    with pytest.raises(ValueError, match=error):
        asyncio.run(civitai.resolve_file(DOWNLOAD, model_id=10))


@pytest.mark.parametrize('url', ['https://civitai.com.evil.test/models/10', 'http://civitai.com/models/10',
                                  'https://user@civitai.com/models/10', 'https://evil.test/civitai.com/models/10'])
def test_civitai_urls_are_authority_checked(url):
    assert civitai.parse_civitai_url(url) is None


@pytest.mark.parametrize('host', ['civitai.red', 'civitai.green', 'www.civitai.com'])
def test_civitai_mirror_hosts_are_civitai_sources(host):
    url = f'https://{host}/models/10?modelVersionId=20'
    assert civitai.parse_civitai_url(url) == {'model_id': '10', 'version_id': '20', 'file_id': None}
    assert retrieval.detect_provider(url) == 'civitai'
    assert civitai.parse_civitai_url(f'https://{host}.evil.test/models/10') is None


@pytest.mark.parametrize('status', [401, 403, 404])
def test_keyless_civitai_rejection_explains_the_api_key(monkeypatch, status):
    monkeypatch.setattr(civitai, '_client', None)
    install_transport(monkeypatch, lambda request: httpx.Response(status))
    with pytest.raises(ValueError, match='CIVITAI_API_KEY'):
        asyncio.run(civitai.get_version_raw('20'))
    monkeypatch.setattr(config, 'CIVITAI_API_KEY', 'test-secret')
    monkeypatch.setattr(civitai, '_client', None)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(civitai.get_version_raw('20'))


def test_no_trigger_needed_is_distinct_from_no_information(source):
    model, version = source
    assert preservation.civitai_usage(model, version)['activation']['status'] == 'not-published'
    for statement in ('No trigger words are needed.', 'No trigger words needed.'):
        version['description'] = '<p>' + statement + '</p>'
        assert preservation.civitai_usage(model, version)['activation']['status'] == 'explicit-none'
    version['trainedWords'] = ['exact <trigger>']
    assert preservation.civitai_usage(model, version)['activation']['status'] == 'published'
    assert preservation.civitai_usage(model, version)['activation']['trigger_words'] == ['exact <trigger>']


def test_preview_metadata_workflow_and_license_are_preserved(source, monkeypatch, isolated):
    model, version = source
    model['description'] += '<p><a href="https://raw.githubusercontent.com/org/repo/main/workflow.json">Workflow</a></p>'
    version['images'] = [{'url': 'https://image.civitai.com/preview.png', 'meta': {'prompt': 'exact prompt', 'seed': 123}}]
    version['files'].append({'id': 31, 'name': 'LICENSE.txt', 'type': 'License', 'downloadUrl': 'ignored', 'sizeKB': 1})
    output = BytesIO()
    Image.new('RGB', (2, 2)).save(output, format='PNG')
    def respond(request):
        if request.url.path.endswith('workflow.json'):
            return httpx.Response(200, json={'nodes': [{'id': 1}], 'links': []})
        if request.url.path.endswith('preview.png'):
            return httpx.Response(200, content=output.getvalue())
        if request.url.params.get('fileId') == '31':
            return httpx.Response(200, content=b'License text')
        return httpx.Response(200, content=PAYLOAD)
    install_transport(monkeypatch, respond)
    monkeypatch.setattr(preservation, 'validate_public_url', lambda url: None)
    record = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    files = record.preservation['files']
    assert any(file['kind'] == 'workflow' and file['status'] == 'captured' for file in files)
    assert any(file['kind'] == 'license' and file['status'] == 'captured' for file in files)
    image = next(file for file in files if file['kind'] == 'preview' and file['status'] == 'captured')
    assert (isolated / image['path']).read_bytes() == output.getvalue()
    generation = next(file for file in files if file['kind'] == 'generation-metadata')
    assert json.loads((isolated / generation['path']).read_text())['meta']['seed'] == 123


def test_optional_capture_failure_is_explicit(source, monkeypatch):
    source[1]['images'] = [{'url': 'https://image.civitai.com/missing.png', 'meta': {}}]
    def respond(request):
        return httpx.Response(404) if request.url.host == 'image.civitai.com' else httpx.Response(200, content=PAYLOAD)
    install_transport(monkeypatch, respond)
    monkeypatch.setattr(preservation, 'validate_public_url', lambda url: None)
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    unavailable = [file for file in model.preservation['files'] if file['kind'] == 'preview']
    assert unavailable[0]['status'] == 'unavailable'
    assert '404' in unavailable[0]['reason']


def test_refresh_existing_lora_keeps_edits_and_checks_actual_bytes(source, monkeypatch, isolated, client):
    path = isolated / 'loras/personal-name.safetensors'
    path.parent.mkdir()
    path.write_bytes(PAYLOAD)
    model = ModelMetadata(name='Personal name', filename=path.name, relative_path='loras/' + path.name,
                          category='loras', description='My edited notes', tags=['mine'],
                          source=ModelSource(provider='civitai', url='https://civitai.com/models/10?modelVersionId=20'))
    metadata.save_model(model)
    response = client.post(f'/api/models/{model.id}/preservation/refresh')
    assert response.status_code == 200, response.text
    current = metadata.load_model(model.id)
    assert (current.name, current.description, current.tags) == ('Personal name', 'My edited notes', ['mine'])
    assert current.source.file_id == 30
    assert current.preservation['verification']['status'] == 'matched-upstream'
    listed = client.get(f'/api/models/{model.id}/preservation').json()['preservation']
    item = next(file for file in listed['files'] if file['status'] == 'captured')
    assert client.get(f"/api/models/{model.id}/supporting-files/{item['path']}").status_code == 200
    assert client.get(f'/api/models/{model.id}/supporting-files/.curaitor/config.json').status_code == 404
    path.write_bytes(b'changed bytes')
    response = client.post(f'/api/models/{model.id}/preservation/refresh')
    assert response.status_code == 400
    assert metadata.load_model(model.id).preservation == current.preservation


def test_cross_model_supporting_file_access_is_rejected(source, monkeypatch, isolated, client):
    install_transport(monkeypatch, lambda request: httpx.Response(200, content=PAYLOAD))
    first = asyncio.run(retrieval.download_model(DOWNLOAD, 'one.safetensors', 'loras', provider='civitai'))
    second = asyncio.run(retrieval.download_model(DOWNLOAD, 'two.safetensors', 'loras', provider='civitai'))
    item = next(file for file in first.preservation['files'] if file['status'] == 'captured')
    response = client.get(f"/api/models/{second.id}/supporting-files/{item['path']}")
    assert response.status_code == 404


def test_credentials_are_not_forwarded_to_preview_redirect_host(monkeypatch):
    monkeypatch.setattr(config, 'CIVITAI_API_KEY', 'test-secret')
    seen = []
    def respond(request):
        seen.append((request.url.host, request.headers.get('Authorization')))
        if request.url.host == 'civitai.com':
            return httpx.Response(302, headers={'Location': 'https://image.civitai.com/image.png'})
        return httpx.Response(200, content=b'public image bytes')
    install_transport(monkeypatch, respond)
    monkeypatch.setattr(preservation, 'validate_public_url', lambda url: None)
    assert asyncio.run(preservation.fetch_document('https://civitai.com/image', 'civitai')) == b'public image bytes'
    assert seen == [('civitai.com', 'Bearer test-secret'), ('image.civitai.com', None)]


@pytest.mark.parametrize('mirror', ['civitai.red', 'civitai.green', 'www.civitai.com'])
def test_civitai_key_stays_on_issuing_origin(monkeypatch, mirror):
    monkeypatch.setattr(config, 'CIVITAI_API_KEY', 'test-secret')
    seen = []
    def respond(request):
        seen.append((request.url.host, request.headers.get('Authorization')))
        if request.url.host == 'civitai.com':
            return httpx.Response(302, headers={'Location': f'https://{mirror}/workflow.json'})
        return httpx.Response(200, content=b'mirror bytes')
    install_transport(monkeypatch, respond)
    monkeypatch.setattr(preservation, 'validate_public_url', lambda url: None)
    assert asyncio.run(preservation.fetch_document('https://civitai.com/workflow', 'civitai')) == b'mirror bytes'
    assert asyncio.run(preservation.fetch_document(f'https://{mirror}/preview.png', 'civitai')) == b'mirror bytes'
    assert seen == [('civitai.com', 'Bearer test-secret'), (mirror, None), (mirror, None)]


def test_redirect_to_private_host_is_rejected(monkeypatch):
    seen = []
    def validate(url):
        if '127.0.0.1' in url:
            raise ValueError('Private destination')
    def respond(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={'Location': 'https://127.0.0.1/private'})
    install_transport(monkeypatch, respond)
    monkeypatch.setattr(preservation, 'validate_public_url', validate)
    with pytest.raises(ValueError, match='Private'):
        asyncio.run(preservation.fetch_document('https://image.civitai.com/image'))
    assert seen == ['https://image.civitai.com/image']


def test_public_url_validation_rejects_private_dns(monkeypatch):
    monkeypatch.setattr(preservation.socket, 'getaddrinfo', lambda *args, **kwargs: [(2, 1, 6, '', ('127.0.0.1', 443))])
    with pytest.raises(ValueError, match='public internet'):
        preservation.validate_public_url('https://image.civitai.com/preview.png')


def test_document_capture_is_size_bounded(monkeypatch):
    install_transport(monkeypatch, lambda request: httpx.Response(200, headers={'content-length': str(preservation.MAX_DOCUMENT_BYTES + 1)}, content=b'oversized'))
    monkeypatch.setattr(preservation, 'validate_public_url', lambda url: None)
    with pytest.raises(ValueError, match='capture limit'):
        asyncio.run(preservation.fetch_document('https://image.civitai.com/preview.png'))


def test_hf_supporting_assets_are_pinned_and_chat_template_is_detected(monkeypatch, isolated):
    commit = 'a' * 40
    assets = {'README.md': b'# Complete model card', 'LICENSE': b'License text',
              'config.json': b'{"model_type":"example"}',
              'tokenizer_config.json': b'{"chat_template":"{{ messages }}"}',
              'model.safetensors.index.json': b'{"weight_map":{"layer":"model-01.safetensors"}}'}
    files = [{'filename': name, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
              'download_url': f'https://huggingface.co/org/repo/resolve/{commit}/{name}'} for name, data in assets.items()]
    seen = []
    def respond(request):
        seen.append(request.url.path)
        return httpx.Response(200, content=assets[request.url.path.rsplit('/', 1)[1]])
    install_transport(monkeypatch, respond)
    monkeypatch.setattr(preservation, 'validate_public_url', lambda url: None)
    context = {'info': {'commit': commit, 'raw': {'sha': commit, 'cardData': {}}}, 'files': files,
               'parsed': {'repo_id': 'org/repo', 'filename': 'model.safetensors'}, 'sha256': DIGEST}
    capture = asyncio.run(preservation.capture_material(isolated / 'capture', 'capture', 'huggingface', context, DIGEST))
    for kind in ('description', 'license', 'config', 'tokenizer', 'chat-template', 'shard-index'):
        assert any(file['kind'] == kind and file['status'] == 'captured' for file in capture['files'])
    assert all('/resolve/' + commit + '/' in path for path in seen)
    assert len(seen) == len(assets)


def test_long_descriptions_are_not_truncated_and_keys_are_not_stored(source, monkeypatch, isolated):
    source[0]['description'] = '<p>' + 'Original guidance. ' * 100 + '</p>'
    monkeypatch.setattr(config, 'CIVITAI_API_KEY', 'test-secret-key')
    def respond(request):
        assert request.headers['Authorization'] == 'Bearer test-secret-key'
        return httpx.Response(200, content=PAYLOAD)
    install_transport(monkeypatch, respond)
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    assert len(model.description) > 500
    assert model.description.count('Original guidance.') == 100
    assert 'test-secret-key' not in json.dumps(model.model_dump())
    for item in model.preservation['files']:
        if item['status'] == 'captured':
            assert b'test-secret-key' not in (isolated / item['path']).read_bytes()


def test_refresh_preserves_edits_made_during_network_capture(source, monkeypatch, isolated):
    path = isolated / 'model.safetensors'
    path.write_bytes(PAYLOAD)
    model = ModelMetadata(name='Before', filename=path.name, relative_path=path.name,
                          source=ModelSource(provider='civitai', url='https://civitai.com/models/10?modelVersionId=20'))
    metadata.save_model(model)
    original = preservation.capture_material
    async def capture_and_edit(*args, **kwargs):
        captured = await original(*args, **kwargs)
        edited = metadata.load_model(model.id)
        edited.name = 'Edited while capturing'
        edited.description = 'New personal notes'
        edited.tags = ['new-tag']
        metadata.save_model(edited)
        return captured
    monkeypatch.setattr(preservation, 'capture_material', capture_and_edit)
    asyncio.run(preservation.refresh_material(model.id))
    current = metadata.load_model(model.id)
    assert (current.name, current.description, current.tags) == ('Edited while capturing', 'New personal notes', ['new-tag'])


def test_embedded_preview_workflow_does_not_also_report_workflow_missing(source, monkeypatch):
    from PIL.PngImagePlugin import PngInfo
    source[1]['images'] = [{'url': 'https://image.civitai.com/preview.png', 'meta': {'seed': 1}}]
    info = PngInfo()
    info.add_text('workflow', json.dumps({'nodes': [{'id': 1}], 'links': []}))
    output = BytesIO()
    Image.new('RGB', (2, 2)).save(output, format='PNG', pnginfo=info)
    def respond(request):
        return httpx.Response(200, content=output.getvalue() if request.url.host == 'image.civitai.com' else PAYLOAD)
    install_transport(monkeypatch, respond)
    monkeypatch.setattr(preservation, 'validate_public_url', lambda url: None)
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    workflows = [item for item in model.preservation['files'] if item['kind'] == 'workflow']
    assert len(workflows) == 1
    assert workflows[0]['status'] == 'captured'


def test_parent_guidance_for_another_version_does_not_claim_no_trigger(source):
    model, version = source
    model['description'] = '<p>No trigger words needed for the old version.</p>'
    model['modelVersions'] = [version, {'id': 999}]
    version['description'] = ''
    assert preservation.civitai_usage(model, version)['activation']['status'] == 'not-published'


def test_source_api_supporting_html_download_is_attachment(source, monkeypatch, client):
    install_transport(monkeypatch, lambda request: httpx.Response(200, content=PAYLOAD))
    model = asyncio.run(retrieval.download_model(DOWNLOAD, 'model.safetensors', 'loras', provider='civitai'))
    item = next(file for file in model.preservation['files'] if file['label'] == 'Original model description')
    response = client.get(f"/api/models/{model.id}/supporting-files/{item['path']}")
    assert response.status_code == 200
    assert response.headers['content-disposition'].startswith('attachment')
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert response.text == source[0]['description']


HF_COMMIT = '8df0c7338cf68cfcd89ca7e461fe679905634607'


def _hf_model(isolated, url):
    path = isolated / 'loras/hf.safetensors'
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(PAYLOAD)
    model = ModelMetadata(name='hf', filename=path.name, relative_path='loras/' + path.name, category='loras',
                          source=ModelSource(provider='huggingface', url=url))
    metadata.save_model(model)
    return model


def _hf_upstream(monkeypatch, sha256, commit=HF_COMMIT):
    from backend.services import huggingface
    seen = []
    async def repo_info(repo_id, revision='main'):
        seen.append(revision)
        return {'commit': commit, 'raw': {'sha': commit, 'cardData': {}}}
    async def repo_files(repo_id, revision='main'):
        return [{'filename': 'upstream-name.safetensors', 'size': len(PAYLOAD), 'sha256': sha256,
                 'download_url': f'https://huggingface.co/{repo_id}/resolve/{revision}/upstream-name.safetensors'}]
    monkeypatch.setattr(huggingface, 'get_repo_info', repo_info)
    monkeypatch.setattr(huggingface, 'list_repo_files', repo_files)
    monkeypatch.setattr(preservation, 'validate_public_url', lambda url: None)
    install_transport(monkeypatch, lambda request: httpx.Response(404))
    return seen


def test_editing_source_to_pinned_hf_url_records_identity(isolated, client):
    model = _hf_model(isolated, None)
    response = client.put(f'/api/models/{model.id}',
                          json={'source_url': f'https://huggingface.co/org/repo/tree/{HF_COMMIT.upper()}'})
    assert response.status_code == 200, response.text
    source = metadata.load_model(model.id).source
    assert (source.provider, source.repo_id, source.commit, source.filename) == ('huggingface', 'org/repo', HF_COMMIT, None)
    client.put(f'/api/models/{model.id}', json={'source_url': 'https://huggingface.co/org/other/blob/main/x.safetensors'})
    source = metadata.load_model(model.id).source
    assert (source.repo_id, source.commit, source.filename) == ('org/other', None, 'x.safetensors')


def test_refresh_derives_pinned_hf_identity_from_source_url(monkeypatch, isolated):
    model = _hf_model(isolated, f'https://huggingface.co/org/repo/tree/{HF_COMMIT}')
    _hf_upstream(monkeypatch, DIGEST)
    asyncio.run(preservation.refresh_material(model.id))
    current = metadata.load_model(model.id)
    assert (current.source.repo_id, current.source.commit) == ('org/repo', HF_COMMIT)
    assert current.source.filename == 'upstream-name.safetensors'
    assert current.preservation['verification']['status'] == 'matched-upstream'


def test_refresh_pins_branch_url_only_when_bytes_match(monkeypatch, isolated):
    model = _hf_model(isolated, 'https://huggingface.co/org/repo/blob/main/upstream-name.safetensors')
    seen = _hf_upstream(monkeypatch, 'f' * 64)
    with pytest.raises(ValueError, match='no longer matches'):
        asyncio.run(preservation.refresh_material(model.id))
    current = metadata.load_model(model.id)
    assert current.source.commit is None and not current.verification
    seen = _hf_upstream(monkeypatch, DIGEST)
    asyncio.run(preservation.refresh_material(model.id))
    assert seen[0] == 'main'
    current = metadata.load_model(model.id)
    assert (current.source.commit, current.source.published_sha256) == (HF_COMMIT, DIGEST)


def test_new_hf_source_clears_previous_provider_identity(isolated, client):
    model = _hf_model(isolated, None)
    model.source = ModelSource(provider='civitai', url='https://civitai.com/models/10?modelVersionId=20',
                               model_id=10, version_id=20, file_id=30, published_sha256='e' * 64)
    metadata.save_model(model)
    client.put(f'/api/models/{model.id}', json={'source_url': f'https://huggingface.co/org/repo/tree/{HF_COMMIT}'})
    source = metadata.load_model(model.id).source
    assert (source.model_id, source.version_id, source.file_id, source.published_sha256) == (None,) * 4


def test_refresh_refuses_branch_url_without_published_digest(monkeypatch, isolated):
    model = _hf_model(isolated, 'https://huggingface.co/org/repo/blob/main/upstream-name.safetensors')
    _hf_upstream(monkeypatch, None)
    with pytest.raises(ValueError, match='publishes no SHA-256'):
        asyncio.run(preservation.refresh_material(model.id))
    assert metadata.load_model(model.id).source.commit is None

"""Live verification of the requested LoRA in temporary storage only.

Run from the checkout: PYTHONPATH=. .venv/bin/python scripts/smoke_civitai.py
Downloads approximately 218 MiB plus available previews; removes them on exit.
CIVITAI_API_KEY may be supplied as an environment variable if required upstream.
"""
import asyncio
import argparse
import hashlib
import json
import tempfile
from collections import Counter
from pathlib import Path

import httpx

from backend import config
from backend.services import civitai, metadata, retrieval
from backend.services.preservation import refresh_material, capture_material


async def main(metadata_only=False):
    with tempfile.TemporaryDirectory(prefix='curaitor-civitai-smoke-') as directory:
        root = Path(directory).resolve()
        config.LIBRARY_PATH = root
        for name, relative in {'METADATA_DIR': '.curaitor', 'MODELS_DIR': '.curaitor/models',
                               'THUMBNAILS_DIR': '.curaitor/thumbnails', 'INDEX_FILE': '.curaitor/index.json',
                               'CONFIG_FILE': '.curaitor/config.json', 'CATEGORIES_FILE': '.curaitor/categories.json'}.items():
            setattr(metadata, name, root / relative)
        retrieval.THUMBNAILS_DIR = metadata.THUMBNAILS_DIR
        context = await civitai.resolve_file('https://civitai.com/models/105945?modelVersionId=3485667',
                                             file_id=3393571)
        if metadata_only:
            capture = await capture_material('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'civitai', context, None)
            assert capture['verification']['status'] == 'not-verified'
            assert capture['usage']['activation']['status'] == 'not-published'
            print(json.dumps({'metadata_only': True, 'weight_verification': 'not performed',
                              'identity': capture['identity'],
                              'capture_counts': dict(Counter(item['status'] for item in capture['files'])),
                              'captured_kinds': dict(Counter(item['kind'] for item in capture['files'] if item['status'] == 'captured')),
                              'source_preview_count': len(context['version'].get('images', [])),
                              'unavailable': [{'kind': f['kind'], 'reason': f['reason']} for f in capture['files'] if f['status'] != 'captured']}))
            if civitai._client:
                await civitai._client.aclose()
            return
        model = await retrieval.download_model(context['download_url'], context['file']['name'], 'loras',
                                              provider='civitai', civitai_model_id=105945,
                                              civitai_version_id=3485667, civitai_file_id=3393571)
        assert model.hash['sha256'] == context['sha256']
        assert model.preservation['usage']['activation']['status'] == 'not-published'
        for item in model.preservation['files']:
            if item['status'] == 'captured':
                assert hashlib.sha256((root / item['path']).read_bytes()).hexdigest() == item['sha256']
        model.name = 'Personal name'
        model.description = 'Personal notes'
        model.tags = ['personal-tag']
        metadata.save_model(model)
        refreshed = await refresh_material(model.id)
        current = metadata.load_model(model.id)
        assert (current.name, current.description, current.tags) == ('Personal name', 'Personal notes', ['personal-tag'])
        assert refreshed['verification']['status'] == 'matched-upstream'
        print(json.dumps({'model_id':105945, 'version_id':3485667, 'file_id':3393571,
                          'bytes': model.size, 'sha256': model.hash['sha256'],
                          'activation_status': refreshed['usage']['activation']['status'],
                          'capture_counts': dict(Counter(item['status'] for item in refreshed['files'])),
                          'unavailable': [{'kind': f['kind'], 'reason': f['reason']} for f in refreshed['files'] if f['status'] != 'captured'],
                          'personal_edits_preserved_on_refresh': True}))
    if civitai._client:
        await civitai._client.aclose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--metadata-only', action='store_true')
    args = parser.parse_args()
    try:
        asyncio.run(main(args.metadata_only))
    except httpx.HTTPStatusError as error:
        print(json.dumps({'upstream_http_status': error.response.status_code, 'verification_completed': False}))
        raise SystemExit(1)

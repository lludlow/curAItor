"""Public download + mapped sync smoke test; uses temporary storage only.

Run from the checkout: PYTHONPATH=. .venv/bin/python scripts/smoke_public_hf.py
"""
import asyncio
import hashlib
import tempfile
from pathlib import Path
from backend import config
from backend.services import metadata, retrieval, huggingface
from backend.services.host_layouts import save_layout
from backend.services.sync import sync_model_to_host, get_sync_status

async def main():
    config.HUGGINGFACE_TOKEN = ""  # Exercise anonymous public acquisition.
    with tempfile.TemporaryDirectory(prefix='curaitor-live-') as temporary:
        root = Path(temporary).resolve()
        config.LIBRARY_PATH = root / 'library'
        config.HOSTS_ROOT = root / 'hosts'
        (config.HOSTS_ROOT / 'smoke-gpu').mkdir(parents=True)
        metadata.METADATA_DIR = config.LIBRARY_PATH / '.curaitor'
        metadata.MODELS_DIR = metadata.METADATA_DIR / 'models'
        metadata.THUMBNAILS_DIR = metadata.METADATA_DIR / 'thumbnails'
        metadata.INDEX_FILE = metadata.METADATA_DIR / 'index.json'
        metadata.CONFIG_FILE = metadata.METADATA_DIR / 'config.json'
        metadata.CATEGORIES_FILE = metadata.METADATA_DIR / 'categories.json'
        metadata.initialize_library()
        resolved = await retrieval.resolve_url('https://huggingface.co/hf-internal-testing/tiny-random-bert')
        file = next(f for f in resolved['files'] if f['filename'] == 'pytorch_model.bin')
        assert len(resolved['commit']) == 40
        assert file['commit'] == resolved['commit']
        model = await retrieval.download_model(file['download_url'], 'tiny-random-bert.bin', 'llm')
        assert model.source.commit == resolved['commit']
        actual = hashlib.sha256((config.LIBRARY_PATH / model.relative_path).read_bytes()).hexdigest()
        assert actual == file['sha256'] == model.hash['sha256']
        for item in model.preservation['files']:
            if item['status'] == 'captured':
                assert hashlib.sha256((config.LIBRARY_PATH / item['path']).read_bytes()).hexdigest() == item['sha256']
        save_layout('smoke-gpu', {'llm': 'runtime/models'})
        sync_model_to_host(model.id, 'smoke-gpu')
        target = config.HOSTS_ROOT / 'smoke-gpu/runtime/models/tiny-random-bert.bin'
        assert hashlib.sha256(target.read_bytes()).hexdigest() == actual
        assert get_sync_status('smoke-gpu')[0]['status'] == 'synced'
        print({'repo': model.source.repo_id, 'commit': model.source.commit, 'bytes': model.size,
               'upstream_hash_matched': True, 'supporting_files_hashed': True, 'mapped_host_copy_hash_matched': True})
    if huggingface._client:
        await huggingface._client.aclose()
asyncio.run(main())

"""Packages (increment 2): selective HF acquisition, variants, shards, projectors.

A fake Hugging Face serves small repos shaped like real ones. Every scenario runs
in a temporary library.
"""
import asyncio
import hashlib
import json
import os
import shutil
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from backend import config
from backend.services import huggingface, library, metadata, packages, portable, portable_catalog, preservation, sync

A = "a" * 40
B = "b" * 40

GGUF_A = {
    "UD-Q4_K_XL/Qwen-UD-Q4_K_XL-00001-of-00003.gguf": b"q4 shard one",
    "UD-Q4_K_XL/Qwen-UD-Q4_K_XL-00002-of-00003.gguf": b"q4 shard two",
    "UD-Q4_K_XL/Qwen-UD-Q4_K_XL-00003-of-00003.gguf": b"q4 shard three",
    "Q8_0/Qwen-Q8_0.gguf": b"q8 weights",
    "BF16/Qwen-BF16-00001-of-00002.gguf": b"bf16 one",
    "BF16/Qwen-BF16-00002-of-00002.gguf": b"bf16 two",
    "mmproj-F16.gguf": b"projector",
    "README.md": b"# Qwen GGUF\n\nQuantized weights.",
}
GGUF_B = {**GGUF_A, "Q8_0/Qwen-Q8_0.gguf": b"q8 weights, requantized", "Q6_K/Qwen-Q6_K.gguf": b"q6 weights"}
STRATA = {
    "S/Qwen-S-qns.gguf": b"main S" * 4,
    "S/Qwen-S-qns-dense.gguf": b"dense S",
    "S-small/Qwen-S-small-qns.gguf": b"main small" * 3,
    "S-small/Qwen-S-small-qns-dense.gguf": b"dense small",
    "mmproj-Qwen-BF16.gguf": b"vision",
    "mtp/rt/draft.bin": b"draft layer",
}
INDEX = json.dumps({"weight_map": {"a": "model-00001-of-00002.safetensors",
                                   "b": "model-00002-of-00002.safetensors"}}).encode()
BASE = {
    "config.json": json.dumps({"model_type": "qwen", "torch_dtype": "bfloat16"}).encode(),
    "tokenizer.json": b"{}",
    "tokenizer_config.json": json.dumps({"chat_template": "{{ messages }}"}).encode(),
    "generation_config.json": b"{}",
    "model.safetensors.index.json": INDEX,
    "model-00001-of-00002.safetensors": b"st one",
    "model-00002-of-00002.safetensors": b"st two",
    "modeling_custom.py": b"print('never executed')",
}
REPOS = {("unsloth/Qwen-GGUF", A): GGUF_A, ("unsloth/Qwen-GGUF", B): GGUF_B,
         ("alesha/Qwen-S-Strata-GGUF", A): STRATA, ("Qwen/Qwen-Base", A): BASE}
GIT_STORED = {"README.md", "config.json", "tokenizer.json", "tokenizer_config.json", "generation_config.json",
              "modeling_custom.py", "model.safetensors.index.json"}  # small files: no published LFS hash


@pytest.fixture(autouse=True)
def lib(tmp_path, monkeypatch):
    root = tmp_path / "library"
    root.mkdir()
    monkeypatch.setattr(config, "LIBRARY_PATH", root)
    monkeypatch.setattr(config, "HUGGINGFACE_TOKEN", "")
    for name, relative in {"METADATA_DIR": ".curaitor", "MODELS_DIR": ".curaitor/models",
                           "THUMBNAILS_DIR": ".curaitor/thumbnails", "INDEX_FILE": ".curaitor/index.json",
                           "CONFIG_FILE": ".curaitor/config.json", "CATEGORIES_FILE": ".curaitor/categories.json"}.items():
        monkeypatch.setattr(metadata, name, root / relative)
    metadata.initialize_library()
    return root


@pytest.fixture(autouse=True)
def fake_hf(monkeypatch):
    requests = []

    async def info(repo_id, revision="main"):
        commit = revision if (repo_id, revision) in REPOS else A
        tags = ["gguf", "strata"] if "Strata" in repo_id else ["gguf"]
        return {"commit": commit, "tags": tags,
                "raw": {"sha": commit, "cardData": {"base_model": "Qwen/Qwen-Base", "license": "apache-2.0"},
                        "pipeline_tag": "text-generation"}}

    async def files(repo_id, commit):
        return [{"filename": path, "size": len(data),
                 "sha256": None if path in GIT_STORED else hashlib.sha256(data).hexdigest(),
                 "download_url": f"https://huggingface.co/{repo_id}/resolve/{commit}/{path}"}
                for path, data in REPOS[(repo_id, commit)].items()]

    def respond(request):
        requests.append(request.url.path)
        _, owner, name, _resolve, commit, path = request.url.path.split("/", 5)
        return httpx.Response(200, content=REPOS[(f"{owner}/{name}", commit)][path])

    monkeypatch.setattr(huggingface, "get_repo_info", AsyncMock(side_effect=info))
    monkeypatch.setattr(huggingface, "list_repo_files", AsyncMock(side_effect=files))
    monkeypatch.setattr(preservation, "validate_public_url", lambda url: None)
    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw))
    return requests


def acquire(repo, commit, paths, variants=None, **kw):
    async def run():
        plan = await packages.plan_acquisition(repo, commit, paths, separate_revision=kw.pop("separate_revision", False))
        return await packages.acquire(plan, variants=variants, category=kw.pop("category", "llm"), **kw)
    return asyncio.run(run())


def folder(name, repo=GGUF_A):
    return [p for p in repo if p.startswith(name + "/")]


def manifest(lib, model):
    return json.loads((lib / model.relative_path / "model.json").read_text())


# 4/15. A split quant is one entry; shard sets are scoped per variant.
def test_split_quant_imports_as_one_package_entry(lib):
    model = acquire("unsloth/Qwen-GGUF", A, folder("UD-Q4_K_XL"))
    assert len(metadata.load_all_models()) == 1
    assert model.kind == "package" and model.relative_path == "llm/Qwen-GGUF"
    variant = model.package["variants"][0]
    assert variant["entrypoint"] == "UD-Q4_K_XL/Qwen-UD-Q4_K_XL-00001-of-00003.gguf"
    assert len(variant["weights"]) == 3
    assert variant["format"]["precision"] == "UD-Q4_K_XL"
    assert variant["format"]["quantization_method"] == "gguf"
    for path in variant["weights"]:
        assert (lib / "llm/Qwen-GGUF" / path).read_bytes() == GGUF_A[path]  # repo-relative paths kept
    assert not list((lib / "llm/Qwen-GGUF").rglob("*.gguf.json"))  # members need no sidecars
    assert library.scan_for_untracked() == []
    status = portable_catalog.package_status(model)
    assert status["variants"][0]["complete"] and status["variants"][0]["verified"]

    (lib / "llm/Qwen-GGUF/UD-Q4_K_XL/Qwen-UD-Q4_K_XL-00002-of-00003.gguf").unlink()
    status = portable_catalog.package_status(metadata.load_model(model.id))
    assert status["variants"][0]["missing"] == ["UD-Q4_K_XL/Qwen-UD-Q4_K_XL-00002-of-00003.gguf"]
    assert any(i["type"] == "missing-member" for i in library.scan_library()["issues"])


def test_incomplete_shard_selection_fails_before_downloading(lib, fake_hf):
    with pytest.raises(portable.PortableError, match="complete shard set"):
        acquire("unsloth/Qwen-GGUF", A, folder("UD-Q4_K_XL")[:2])
    assert fake_hf == [] and metadata.load_all_models() == []


def test_shard_sets_cannot_borrow_from_another_variant():
    doc = {"schema": "portable-model", "schema_version": 1, "kind": "package",
           "id": "55555555-5555-4555-8555-555555555555", "metadata": {"name": "x"},
           "files": [{"id": "a1", "path": "a-00001-of-00002.gguf", "part": 1, "parts": 2},
                     {"id": "a2", "path": "a-00002-of-00002.gguf", "part": 2, "parts": 2},
                     {"id": "b1", "path": "b-00001-of-00002.gguf", "part": 1, "parts": 2}],
           "variants": [{"id": "a", "entrypoint": "a1", "weights": ["a1", "a2"]},
                        {"id": "b", "entrypoint": "b1", "weights": ["b1", "a2"]}]}
    errors = portable.validate_document(doc)
    assert any("variants/b" in e for e in errors)


# 20. Adding a quant later copies or rewrites nothing already published.
def test_adding_a_quant_extends_the_package_in_place(lib):
    first = acquire("unsloth/Qwen-GGUF", A, folder("UD-Q4_K_XL"))
    shard = lib / "llm/Qwen-GGUF/UD-Q4_K_XL/Qwen-UD-Q4_K_XL-00002-of-00003.gguf"
    before = shard.stat()
    second = acquire("unsloth/Qwen-GGUF", A, folder("BF16"))
    assert second.id == first.id and len(metadata.load_all_models()) == 1
    after = shard.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    names = [v["name"] for v in second.package["variants"]]
    assert len(names) == 2 and second.package["variants"][1]["format"]["precision"] == "BF16"
    assert all(v["complete"] for v in portable_catalog.package_status(second)["variants"])
    assert len(manifest(lib, second)["files"]) == 5


# Revision collisions are explicit; identical content is reused.
def test_changed_file_at_newer_commit_offers_separate_revision(lib):
    acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    with pytest.raises(packages.RevisionCollision) as caught:
        acquire("unsloth/Qwen-GGUF", B, ["Q8_0/Qwen-Q8_0.gguf"])
    assert caught.value.paths == ["Q8_0/Qwen-Q8_0.gguf"]
    original = metadata.load_all_models()[0]
    assert (lib / original.relative_path / "Q8_0/Qwen-Q8_0.gguf").read_bytes() == GGUF_A["Q8_0/Qwen-Q8_0.gguf"]

    revision = acquire("unsloth/Qwen-GGUF", B, ["Q8_0/Qwen-Q8_0.gguf"], separate_revision=True)
    assert revision.relative_path == "llm/Qwen-GGUF@bbbbbbb" and revision.id != original.id
    # New paths from the newer commit join the original package with their own source.
    extended = acquire("unsloth/Qwen-GGUF", B, ["Q6_K/Qwen-Q6_K.gguf"])
    assert extended.id in (original.id, revision.id)
    sources = {f["path"]: f["source"] for f in extended.package["files"]}
    assert sources["Q6_K/Qwen-Q6_K.gguf"].endswith("@" + B[:12])


def test_identical_shared_file_is_reused_across_commits(lib, fake_hf):
    acquire("unsloth/Qwen-GGUF", A, ["mmproj-F16.gguf", "Q8_0/Qwen-Q8_0.gguf"])
    fake_hf.clear()
    model = acquire("unsloth/Qwen-GGUF", B, ["Q6_K/Qwen-Q6_K.gguf", "mmproj-F16.gguf"],
                    variants=[{"id": "q6", "name": "Q6_K", "entrypoint": "Q6_K/Qwen-Q6_K.gguf",
                               "weights": ["Q6_K/Qwen-Q6_K.gguf"], "required": ["mmproj-F16.gguf"],
                               "relationships": [{"role": "vision-projector", "file": "mmproj-F16.gguf",
                                                  "basis": "user-selected"}]}])
    assert not any("mmproj" in path for path in fake_hf)  # same published hash: not downloaded again
    assert model.package["variants"][-1]["required"] == ["mmproj-F16.gguf"]


# 5/21. Projectors are suggested, attached only on confirmation; shared by variants.
def test_projector_is_suggested_not_attached(lib):
    proposal = packages.propose_variants([{"path": p} for p in STRATA], repo_id="alesha/Qwen-S-Strata-GGUF")
    by_name = {v["name"]: v for v in proposal["variants"]}
    assert set(by_name["S"]["weights"]) == {"S/Qwen-S-qns.gguf", "S/Qwen-S-qns-dense.gguf"}
    assert by_name["S"]["entrypoint"] == "S/Qwen-S-qns.gguf"  # largest file; user may change it
    assert all(v["relationships"] == [] for v in proposal["variants"])
    assert {s["file"] for s in proposal["suggestions"]} == {"mmproj-Qwen-BF16.gguf"}
    assert by_name["S"]["format"]["quantization_method"] == "qns"
    assert "precision" not in by_name["S"]["format"]  # no explicit label published
    assert by_name["S"]["format"]["compatible_runtimes"] == [
        {"runtime": "strata", "basis": "publisher", "evidence": "Repository name"}]

    def variant(name):
        weights = [f"{name}/Qwen-{name}-qns.gguf", f"{name}/Qwen-{name}-qns-dense.gguf"]
        return {"id": name.lower(), "name": name, "entrypoint": weights[0], "weights": weights,
                "required": ["mmproj-Qwen-BF16.gguf"],
                "relationships": [{"role": "vision-projector", "file": "mmproj-Qwen-BF16.gguf", "basis": "user-selected"}]}
    model = acquire("alesha/Qwen-S-Strata-GGUF", A, [*folder("S", STRATA), *folder("S-small", STRATA),
                                                    "mmproj-Qwen-BF16.gguf"], variants=[variant("S"), variant("S-small")])
    projectors = [f for f in model.package["files"] if f["role"] == "vision-projector"]
    assert len(projectors) == 1  # one member, referenced by both variants
    (lib / model.relative_path / "mmproj-Qwen-BF16.gguf").unlink()
    assert not any(v["complete"] for v in portable_catalog.package_status(metadata.load_model(model.id))["variants"])


def test_variant_cannot_mix_shard_sets():
    paths = [folder("UD-Q4_K_XL")[0], *folder("BF16")]
    with pytest.raises(portable.PortableError, match="different sets|complete shard set"):
        acquire("unsloth/Qwen-GGUF", A, [*folder("UD-Q4_K_XL"), *folder("BF16")],
                variants=[{"id": "mixed", "entrypoint": paths[0], "weights": [paths[0], paths[2]]}])


def test_unconfirmed_relationship_is_rejected():
    with pytest.raises(portable.PortableError, match="confirmed"):
        acquire("alesha/Qwen-S-Strata-GGUF", A, ["S/Qwen-S-qns.gguf", "S/Qwen-S-qns-dense.gguf", "mmproj-Qwen-BF16.gguf"],
                variants=[{"id": "s", "entrypoint": "S/Qwen-S-qns.gguf",
                           "weights": ["S/Qwen-S-qns.gguf", "S/Qwen-S-qns-dense.gguf"],
                           "relationships": [{"role": "vision-projector", "file": "mmproj-Qwen-BF16.gguf",
                                              "basis": "filename"}]}])


# 6. A full Transformers checkpoint keeps configs, tokenizer, index, and unknown files.
def test_full_transformers_repo_package(lib):
    model = acquire("Qwen/Qwen-Base", A, list(BASE))
    variant = model.package["variants"][0]
    assert variant["entrypoint"] == "config.json"
    assert set(variant["weights"]) == {"model-00001-of-00002.safetensors", "model-00002-of-00002.safetensors"}
    assert {"tokenizer.json", "tokenizer_config.json", "model.safetensors.index.json"} <= set(variant["required"])
    assert variant["format"] == {"file_format": "safetensors", "model_format": "hf", "quantization_method": "none",
                                 "precision": "bfloat16"}
    roles = {f["path"]: f["role"] for f in model.package["files"]}
    assert roles["modeling_custom.py"] == "other" and roles["model.safetensors.index.json"] == "shard-index"
    assert model.source.commit == A and model.base_model == "Qwen/Qwen-Base"
    unhashed = next(f for f in model.package["files"] if f["path"] == "config.json")
    assert unhashed["verification"]["status"] == "no-published-hash" and unhashed["hashes"]["sha256"]
    captured = [f for f in model.preservation["files"] if f["status"] == "captured"]
    assert captured and all((lib / f["path"]).is_file() for f in captured)
    assert captured[0]["path"].startswith("llm/Qwen-Base/model.json.assets/source/")


def test_shard_index_must_reference_selected_files(lib, tmp_path):
    (tmp_path / "model.safetensors.index.json").write_bytes(INDEX)
    members = {"model.safetensors.index.json": {"role": "shard-index"}}
    with pytest.raises(portable.PortableError, match="needs model-00002"):
        packages._check_shard_indexes(tmp_path, members, {"model.safetensors.index.json", "model-00001-of-00002.safetensors"})
    (tmp_path / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {"a": "../escape.safetensors"}}))
    with pytest.raises(portable.PortableError, match="unsafe"):
        packages._check_shard_indexes(tmp_path, members, set())
    with pytest.raises(portable.PortableError, match="complete shard set"):
        acquire("Qwen/Qwen-Base", A, ["config.json", "model.safetensors.index.json", "model-00001-of-00002.safetensors"],
                variants=[{"id": "partial", "entrypoint": "config.json", "weights": ["model-00001-of-00002.safetensors"],
                           "required": ["config.json", "model.safetensors.index.json"]}])
    assert metadata.load_all_models() == []
    assert not (lib / "llm/Qwen-Base").exists()


# 22. Format edits are personal and survive refresh and rebuild.
def test_variant_format_edits_survive_refresh_and_rebuild(lib):
    model = acquire("alesha/Qwen-S-Strata-GGUF", A, folder("S", STRATA))
    variant_id = model.package["variants"][0]["id"]
    runtimes = [{"runtime": "strata", "basis": "publisher", "evidence": "Repository name"},
                {"runtime": "llama.cpp", "basis": "user-verified"}]
    packages.set_variant_format(model.id, variant_id, {"precision": "S (2.4 bpw)", "compatible_runtimes": runtimes})
    asyncio.run(packages.refresh_package(model.id))
    shutil.rmtree(lib / ".curaitor")
    metadata.initialize_library()
    portable_catalog.rebuild_catalog()
    rebuilt = metadata.load_model(model.id)
    fmt = rebuilt.package["variants"][0]["format"]
    assert fmt["precision"] == "S (2.4 bpw)" and fmt["compatible_runtimes"] == runtimes
    assert {"format.precision", "format.compatible_runtimes"} <= set(rebuilt.package["variants"][0]["overrides"])
    status = portable_catalog.package_status(rebuilt)
    assert all(m["verification"] == "unverified" for m in status["members"].values())  # historical after rebuild
    packages.hash_package(model.id)
    assert portable_catalog.package_status(metadata.load_model(model.id))["variants"][0]["verified"]


def test_refresh_reports_member_mismatch(lib):
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    (lib / model.relative_path / "Q8_0/Qwen-Q8_0.gguf").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="do not match"):
        asyncio.run(packages.refresh_package(model.id))
    member = metadata.load_model(model.id).package["files"][0]
    assert member["verification"]["status"] == "mismatch"
    assert member["published_hashes"]["sha256"] == hashlib.sha256(GGUF_A["Q8_0/Qwen-Q8_0.gguf"]).hexdigest()


# Package-aware operations.
def test_move_rename_delete_and_rebuild_packages(lib):
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    library.update_model_metadata(model.id, {"name": "Qwen GGUF", "subfolder": "qwen"})
    moved = metadata.load_model(model.id)
    assert moved.relative_path == "llm/qwen/Qwen-GGUF"
    assert (lib / moved.relative_path / "Q8_0/Qwen-Q8_0.gguf").is_file()
    assert all((lib / f["path"]).is_file() for f in moved.preservation["files"] if f.get("path"))
    with pytest.raises(portable.PortableConflict, match="publisher filenames"):
        library.update_model_metadata(model.id, {"filename": "renamed"})
    library.rename_model(model.id, "My Qwen", rename_file=True)
    renamed = metadata.load_model(model.id)
    assert renamed.relative_path == "llm/qwen/My_Qwen"

    shutil.rmtree(lib / ".curaitor")
    metadata.initialize_library()
    assert portable_catalog.rebuild_catalog()["imported"] == 1
    assert metadata.load_model(model.id).name == "My Qwen"

    (lib / renamed.relative_path / "notes-from-me.txt").write_text("keep")
    result = library.delete_library_model(model.id)
    assert result["file_deleted"]
    assert (lib / renamed.relative_path / "notes-from-me.txt").read_text() == "keep"
    assert not (lib / renamed.relative_path / "model.json").exists()


def test_package_members_cannot_be_cataloged_or_synced_separately(lib):
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    with pytest.raises(portable.PortableConflict, match="belongs to the package"):
        library.catalog_model(f"{model.relative_path}/Q8_0/Qwen-Q8_0.gguf", "x", "llm", preserve_path=True)
    with pytest.raises(ValueError, match="Packages cannot be synced"):
        sync.sync_model_to_host(model.id, "host")


# 9. Bad manifests and boundaries produce visible issues without data loss.
def test_unrelated_model_json_nested_and_invalid_manifests(lib):
    (lib / "llm/publisher").mkdir(parents=True)
    (lib / "llm/publisher/model.json").write_text('{"architectures": ["X"]}')
    (lib / "llm/publisher/weights.gguf").write_bytes(b"w")
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    nested = lib / model.relative_path / "Q8_0"
    (nested / "model.json").write_text((lib / model.relative_path / "model.json").read_text())
    (lib / "llm/broken").mkdir()
    (lib / "llm/broken/model.json").write_text(json.dumps({"schema": "portable-model", "schema_version": 1,
                                                           "kind": "package", "id": "bad"}))
    (lib / "llm/broken/w.gguf").write_bytes(b"w")
    result = library.scan_library()
    kinds = {i["type"] for i in result["issues"]}
    assert {"nested-package", "invalid-manifest"} <= kinds
    untracked = {u["relative_path"] for u in result["untracked"]}
    assert "llm/publisher/weights.gguf" in untracked  # unrelated model.json is not ours
    assert "llm/broken/w.gguf" not in untracked  # members of our invalid manifest stay untouched
    assert json.loads((lib / "llm/publisher/model.json").read_text()) == {"architectures": ["X"]}


def test_member_path_escape_is_rejected():
    for path in ("../x.gguf", "/abs.gguf", "model.json", "model.json.assets/x.gguf", "a/../../b.gguf"):
        with pytest.raises(portable.PortableError):
            portable.check_member_path(path)


def test_symlinked_member_cannot_escape(lib, tmp_path):
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    outside = tmp_path / "outside"
    outside.mkdir()
    target = lib / model.relative_path / "Q8_0"
    shutil.rmtree(target)
    target.symlink_to(outside)
    with pytest.raises(portable.PortableError):
        portable.resolve_member(portable_catalog.bundle_for(model), "Q8_0/Qwen-Q8_0.gguf")


# 19. An interrupted addition leaves the published package recoverable.
def test_failed_addition_keeps_the_previous_manifest(lib, monkeypatch):
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    before = (lib / model.relative_path / "model.json").read_bytes()
    monkeypatch.setattr(packages, "persist_model", lambda m: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        acquire("unsloth/Qwen-GGUF", A, folder("BF16"))
    assert (lib / model.relative_path / "model.json").read_bytes() == before
    assert not (lib / model.relative_path / "BF16").exists()  # withdrawn
    assert not list((lib / ".curaitor/transfers").iterdir())


def test_api_inspect_propose_and_collision(lib):
    from fastapi.testclient import TestClient
    from backend.app import app
    client = TestClient(app)
    url = f"https://huggingface.co/unsloth/Qwen-GGUF/tree/{A}/UD-Q4_K_XL"
    inspected = client.post("/api/retrieve/hf/inspect", json={"url": url}).json()
    assert inspected["commit"] == A and sorted(inspected["preselected"]) == sorted(folder("UD-Q4_K_XL"))
    proposed = client.post("/api/retrieve/hf/propose",
                           json={"repo_id": "unsloth/Qwen-GGUF", "commit": A, "paths": inspected["preselected"]}).json()
    assert len(proposed["proposal"]["variants"]) == 1 and proposed["target"] is None
    acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    response = client.post("/api/retrieve/hf/propose",
                           json={"repo_id": "unsloth/Qwen-GGUF", "commit": B, "paths": ["Q8_0/Qwen-Q8_0.gguf"]})
    assert response.status_code == 409 and response.json()["collisions"] == ["Q8_0/Qwen-Q8_0.gguf"]
    view = client.get(f"/api/models/{metadata.load_all_models()[0].id}").json()
    assert view["package_status"]["variants"][0]["complete"]
    assert client.get(f"/api/models/{view['id']}/download").status_code == 409


def test_scanned_package_folder_catalogs_from_its_manifest(lib):
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    shutil.rmtree(lib / ".curaitor")
    metadata.initialize_library()
    for path in list((lib / ".curaitor/models").glob("*.json")):
        path.unlink()
    metadata.rebuild_index()
    scanned = library.scan_for_untracked()
    assert [u["relative_path"] for u in scanned] == [model.relative_path]
    assert scanned[0]["portable"]["id"] == model.id
    restored = library.catalog_model(model.relative_path, "ignored", "llm", preserve_path=True)
    assert restored.id == model.id and restored.kind == "package" and restored.name == model.name


def test_standalone_gguf_gets_format_suggestion(lib):
    (lib / "llm").mkdir(exist_ok=True)
    (lib / "llm/model-Q4_K_M.gguf").write_bytes(b"w")
    model = library.catalog_model("llm/model-Q4_K_M.gguf", "M", "llm", preserve_path=True)
    assert model.format == {"file_format": "gguf", "model_format": "gguf", "quantization_method": "gguf",
                            "precision": "Q4_K_M"}
    assert json.loads((lib / "llm/model-Q4_K_M.gguf.json").read_text())["format"]["precision"] == "Q4_K_M"


# 18. Explicit packaging of loose files previews and performs only the shown moves.
def test_create_package_from_loose_gguf_and_projector(lib):
    (lib / "llm").mkdir(exist_ok=True)
    (lib / "llm/vision-Q4_K_M.gguf").write_bytes(b"weights")
    (lib / "llm/mmproj-vision-f16.gguf").write_bytes(b"projector")
    (lib / "llm/unrelated.gguf").write_bytes(b"other model")
    weights = library.catalog_model("llm/vision-Q4_K_M.gguf", "Vision", "llm", preserve_path=True)
    projector = library.catalog_model("llm/mmproj-vision-f16.gguf", "Projector", "llm", preserve_path=True)
    other = library.catalog_model("llm/unrelated.gguf", "Other", "llm", preserve_path=True)
    library.update_model_metadata(weights.id, {"description": "My notes on this model"})
    from backend.routers.models import set_model_group, GroupRequest  # loose association, not a dependency
    asyncio.run(set_model_group(weights.id, GroupRequest(model_ids=[projector.id])))

    preview = packages.plan_create_package([weights.id, projector.id], "Vision", "llm")
    assert not preview["conflicts"] and not preview["adopt_in_place"]  # shared category folder is never adopted
    assert {m["to"] for m in preview["moves"]} == {"llm/Vision/vision-Q4_K_M.gguf", "llm/Vision/mmproj-vision-f16.gguf"}
    assert preview["proposal"]["variants"][0]["relationships"] == []
    assert preview["proposal"]["suggestions"][0]["file"] == "mmproj-vision-f16.gguf"
    assert (lib / "llm/vision-Q4_K_M.gguf").is_file()  # preview changed nothing

    variant = {"id": "q4", "name": "Q4_K_M", "entrypoint": "vision-Q4_K_M.gguf", "weights": ["vision-Q4_K_M.gguf"],
               "required": ["mmproj-vision-f16.gguf"],
               "relationships": [{"role": "vision-projector", "file": "mmproj-vision-f16.gguf", "basis": "user-selected"}]}
    result = packages.create_package([weights.id, projector.id], "Vision", "llm", variants=[variant])
    package = result["model"]
    ids = {m.id for m in metadata.load_all_models()}
    assert ids == {package.id, other.id}  # one authority; untouched neighbour remains
    assert (lib / "llm/unrelated.gguf").is_file() and (lib / "llm/unrelated.gguf.json").is_file()
    assert not (lib / "llm/vision-Q4_K_M.gguf.json").exists()
    doc = json.loads((lib / "llm/Vision/model.json").read_text())
    legacy = {m["name"]: m for m in doc["extensions"]["legacy_members"]}
    assert legacy["Vision"]["description"] == "My notes on this model" and legacy["Vision"]["group_id"]
    assert doc["variants"][0]["required"] == ["mmproj-vision-f16.gguf"]
    assert library.scan_library()["issues"] == []


def test_create_package_adopts_a_dedicated_folder_in_place(lib):
    (lib / "llm/my-model").mkdir(parents=True)
    for name in ("m-00001-of-00002.gguf", "m-00002-of-00002.gguf"):
        (lib / "llm/my-model" / name).write_bytes(name.encode())
    ids = [library.catalog_model(f"llm/my-model/{n}", n, "llm", preserve_path=True).id
           for n in ("m-00001-of-00002.gguf", "m-00002-of-00002.gguf")]
    preview = packages.plan_create_package(ids, "My model", "llm")
    assert preview["adopt_in_place"] and preview["moves"] == []
    package = packages.create_package(ids, "My model", "llm")["model"]
    assert package.relative_path == "llm/my-model"
    assert package.package["variants"][0]["entrypoint"] == "m-00001-of-00002.gguf"
    assert len(metadata.load_all_models()) == 1


def test_new_package_requires_a_weight_variant(lib, fake_hf):
    with pytest.raises(portable.PortableError, match="at least one variant"):
        acquire("Qwen/Qwen-Base", A, ["config.json", "tokenizer.json"])
    assert fake_hf == [] and metadata.load_all_models() == []
    model = acquire("Qwen/Qwen-Base", A, ["config.json", "model.safetensors.index.json",
                                          "model-00001-of-00002.safetensors", "model-00002-of-00002.safetensors"])
    extended = acquire("Qwen/Qwen-Base", A, ["tokenizer.json"])  # supporting-only additions are fine
    assert extended.id == model.id and len(extended.package["variants"]) == 1


def test_deleted_package_manifest_is_restored_by_rebuild(lib):
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    (lib / model.relative_path / "model.json").unlink()
    assert any(i["type"] == "missing-sidecar" for i in library.scan_library()["issues"])
    assert portable_catalog.rebuild_catalog()["restored"] == [f"{model.relative_path}/model.json"]
    assert portable_catalog.package_status(metadata.load_model(model.id))["variants"][0]["complete"]


# A sole projector beside the weights is preselected for confirmation; several are not.
def test_only_projector_is_recommended():
    one = packages.propose_variants([{"path": p} for p in ["Q8_0/Qwen-Q8_0.gguf", "mmproj-F16.gguf"]])
    assert [(s["file"], s["recommended"]) for s in one["suggestions"]] == [("mmproj-F16.gguf", True)]
    assert one["variants"][0]["relationships"] == []  # still never attached by the proposal
    two = packages.propose_variants([{"path": p} for p in ["Q8_0/Qwen-Q8_0.gguf", "mmproj-F16.gguf", "mmproj-BF16.gguf"]])
    assert {s["file"] for s in two["suggestions"]} == {"mmproj-F16.gguf", "mmproj-BF16.gguf"}
    assert not any(s["recommended"] for s in two["suggestions"])


# A projector downloaded later can be attached to variants already in the package.
def test_projector_attaches_to_existing_variants(lib):
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    variant_id = model.package["variants"][0]["id"]

    async def propose():
        plan = await packages.plan_acquisition("unsloth/Qwen-GGUF", A, ["mmproj-F16.gguf"])
        return packages.prepare_variants(plan, None)[0]
    suggestions = asyncio.run(propose())["suggestions"]
    assert [(s["variant"], s["existing"], s["recommended"]) for s in suggestions] == [(variant_id, True, True)]

    extended = acquire("unsloth/Qwen-GGUF", A, ["mmproj-F16.gguf"],
                       attachments=[{"variant": variant_id, "file": "mmproj-F16.gguf"}])
    variant = extended.package["variants"][0]
    assert extended.id == model.id and len(extended.package["variants"]) == 1
    assert variant["required"] == ["mmproj-F16.gguf"]
    assert variant["relationships"] == [{"role": "vision-projector", "file": "mmproj-F16.gguf", "basis": "user-selected"}]
    assert manifest(lib, extended)["variants"][0]["relationships"] == variant["relationships"]
    assert portable_catalog.package_status(metadata.load_model(model.id))["variants"][0]["complete"]

    async def propose_again():  # an attached variant is not offered a second projector
        plan = await packages.plan_acquisition("unsloth/Qwen-GGUF", A, ["mmproj-F16.gguf"])
        return packages.prepare_variants(plan, None)[0]
    assert asyncio.run(propose_again())["suggestions"] == []


def test_bad_attachments_fail_before_downloading(lib, fake_hf):
    with pytest.raises(portable.PortableError, match="existing package"):
        acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf", "mmproj-F16.gguf"],
                attachments=[{"variant": "x", "file": "mmproj-F16.gguf"}])
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    variant_id = model.package["variants"][0]["id"]
    fake_hf.clear()
    for attachment, message in [({"variant": "nope", "file": "mmproj-F16.gguf"}, "not in"),
                                ({"variant": variant_id, "file": "README.md"}, "neither selected"),
                                ({"variant": variant_id, "file": "Q8_0/Qwen-Q8_0.gguf"}, "not a vision projector")]:
        with pytest.raises(portable.PortableError, match=message):
            acquire("unsloth/Qwen-GGUF", A, ["mmproj-F16.gguf"], attachments=[attachment])
    assert fake_hf == []


# Hugging Face model cards may list base_model; both fields take the first entry.
def test_list_base_model_fills_base_family(lib, monkeypatch):
    original = huggingface.get_repo_info.side_effect

    async def info(repo_id, revision="main"):
        result = await original(repo_id, revision)
        result["raw"]["cardData"]["base_model"] = ["Qwen/Qwen-Base", "Qwen/Other"]
        return result
    monkeypatch.setattr(huggingface, "get_repo_info", AsyncMock(side_effect=info))
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    assert model.base_model == "Qwen/Qwen-Base"
    assert model.preservation["usage"]["base_family"] == "Qwen/Qwen-Base"
    assert manifest(lib, model)["usage"]["base_family"] == "Qwen/Qwen-Base"


# A quant added later is offered the projector the package already holds.
def test_new_variant_is_offered_the_packages_projector(lib, fake_hf):
    acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf", "mmproj-F16.gguf"])

    async def propose():
        plan = await packages.plan_acquisition("unsloth/Qwen-GGUF", A, folder("BF16"))
        return packages.prepare_variants(plan, None)[0]
    proposal = asyncio.run(propose())
    new_id = proposal["variants"][0]["id"]
    assert [(s["variant"], s["file"], s["recommended"]) for s in proposal["suggestions"]] == [
        (new_id, "mmproj-F16.gguf", True)]
    fake_hf.clear()
    variant = {**proposal["variants"][0], "required": ["mmproj-F16.gguf"],
               "relationships": [{"role": "vision-projector", "file": "mmproj-F16.gguf", "basis": "user-selected"}]}
    model = acquire("unsloth/Qwen-GGUF", A, folder("BF16"), variants=[variant])
    assert not any("mmproj" in path for path in fake_hf)
    assert model.package["variants"][-1]["required"] == ["mmproj-F16.gguf"]
    assert all(v["complete"] for v in portable_catalog.package_status(model)["variants"])


# A loose projector already in the package can be attached, swapped, and detached in place.
def test_set_variant_projector_in_place(lib, fake_hf):
    acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf"])
    model = acquire("unsloth/Qwen-GGUF", A, ["mmproj-F16.gguf"])  # added loose, attached to nothing
    variant_id = model.package["variants"][0]["id"]
    assert model.package["variants"][0]["relationships"] == []
    fake_hf.clear()

    attached = packages.set_variant_projector(model.id, variant_id, "mmproj-F16.gguf")
    variant = attached.package["variants"][0]
    assert variant["required"] == ["mmproj-F16.gguf"]
    assert variant["relationships"] == [{"role": "vision-projector", "file": "mmproj-F16.gguf", "basis": "user-selected"}]
    assert manifest(lib, attached)["variants"][0]["relationships"] == variant["relationships"]
    assert portable_catalog.package_status(metadata.load_model(model.id))["variants"][0]["complete"]

    detached = packages.set_variant_projector(model.id, variant_id, None)
    assert detached.package["variants"][0]["required"] == [] and detached.package["variants"][0]["relationships"] == []
    assert len(detached.package["files"]) == 2 and fake_hf == []  # the file stays; nothing is fetched

    with pytest.raises(portable.PortableError, match="not a vision projector"):
        packages.set_variant_projector(model.id, variant_id, "Q8_0/Qwen-Q8_0.gguf")
    with pytest.raises(portable.PortableError, match="not in this package"):
        packages.set_variant_projector(model.id, variant_id, "mmproj-BF16.gguf")
    with pytest.raises(ValueError, match="not found"):
        packages.set_variant_projector(model.id, "nope", "mmproj-F16.gguf")


def test_api_sets_variant_projector(lib):
    from fastapi.testclient import TestClient
    from backend.app import app
    client = TestClient(app)
    model = acquire("unsloth/Qwen-GGUF", A, ["Q8_0/Qwen-Q8_0.gguf", "mmproj-F16.gguf"])
    variant_id = model.package["variants"][0]["id"]
    url = f"/api/models/{model.id}/variants/{variant_id}/projector"
    view = client.put(url, json={"file": "mmproj-F16.gguf"}).json()
    assert view["package"]["variants"][0]["relationships"][0]["file"] == "mmproj-F16.gguf"
    assert client.put(url, json={"file": "README.md"}).status_code in (400, 409, 422)
    assert client.put(url, json={"file": None}).json()["package"]["variants"][0]["relationships"] == []

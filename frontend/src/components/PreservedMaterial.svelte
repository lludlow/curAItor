<script>
  import { onMount } from 'svelte';
  import { api } from '../lib/api.js';
  import ModelDescription from './ModelDescription.svelte';
  let { modelId } = $props();
  let material = $state(null);
  let loading = $state(true);
  let refreshing = $state(false);
  let error = $state('');
  let captured = $derived((material?.files || []).filter(file => file.status === 'captured'));
  let unavailable = $derived((material?.files || []).filter(file => file.status !== 'captured'));
  let activation = $derived(material?.usage?.activation);
  let expectedHash = $derived(material?.identity?.published_sha256 || material?.verification?.published_sha256);

  onMount(async () => {
    try {
      material = (await api.getPreservedMaterial(modelId)).preservation;
    } catch (err) {
      error = err.message;
    } finally {
      loading = false;
    }
  });

  async function refresh() {
    refreshing = true;
    error = '';
    try {
      material = (await api.refreshPreservedMaterial(modelId)).preservation;
    } catch (err) {
      error = err.message;
    } finally {
      refreshing = false;
    }
  }

  const downloadUrl = (file) => file.origin === 'archive'
    ? api.getArchiveFileUrl(modelId, file.path)
    : api.getSupportingFileUrl(modelId, file.path);
</script>

<section class="mt-6 border-t border-gray-700 pt-4">
  <div class="flex flex-wrap items-center justify-between gap-3">
    <h3 class="text-base font-semibold text-gray-200">Preserved source material</h3>
    <button class="rounded bg-gray-700 px-3 py-2 text-sm text-gray-200 hover:bg-gray-600 disabled:opacity-50" disabled={loading || refreshing} onclick={refresh}>{refreshing ? 'Verifying and capturing…' : material ? 'Refresh source material' : 'Capture source material'}</button>
  </div>
  <p class="mt-2 text-sm text-gray-400">Original source information is stored separately from your description, name, tags, and notes. Refreshing verifies the local model and keeps your edits.</p>
  {#if error}<p class="mt-3 text-sm text-red-400" role="alert">{error}</p>{/if}
  {#if loading}
    <p class="mt-3 text-sm text-gray-400">Loading source material…</p>
  {:else if material}
    <div class="mt-4 space-y-3 text-sm text-gray-300">
      {#if material.identity?.model_id}
        <p>Civitai model <strong>{material.identity.model_id}</strong> · version <strong>{material.identity.version_id}</strong> · file <strong>{material.identity.file_id || 'not recorded'}</strong></p>
      {:else if material.identity?.repo_id || material.identity?.repo}
        <p class="break-all">{material.identity.repo_id || material.identity.repo} · {material.identity.commit}</p>
      {/if}
      <p>{material.verification?.status === 'matched-upstream' ? 'Model bytes matched the published SHA-256 at capture time.' : material.verification?.status === 'recorded-at-import' ? 'Verification was recorded during the original import.' : material.verification?.status === 'not-verified' ? 'Weight verification has not been performed for this capture.' : 'A local hash is recorded; no published SHA-256 was available.'}</p>
      {#if material.current_verification}<p class={material.current_verification === 'verified' ? 'text-green-400' : material.current_verification === 'mismatch' ? 'text-red-400' : 'text-yellow-400'}>{material.current_verification === 'verified' ? 'Current local bytes match the published SHA-256.' : material.current_verification === 'mismatch' ? 'Current local bytes do not match the published SHA-256.' : material.current_verification === 'no-published-hash' ? 'Current local bytes are hashed; no published SHA-256 is available to compare.' : 'Current local bytes are unverified. Rehash to check them against recorded evidence.'}</p>{/if}
      {#if expectedHash}<p class="break-all font-mono text-xs text-gray-400">Published SHA-256: {expectedHash}</p>{/if}
      {#if material.usage?.base_family}<p><strong>Base family:</strong> {material.usage.base_family}</p>{/if}
      {#if activation}
        <div>
          <h4 class="font-medium text-gray-200">Activation</h4>
          {#if activation.status === 'published'}
            <ul class="mt-1 list-disc space-y-1 pl-6">{#each activation.trigger_words || [] as word}<li><code>{word}</code></li>{/each}</ul>
          {:else if activation.status === 'explicit-none'}
            <p class="mt-1">The author explicitly says no trigger is needed.</p>
            {#if activation.evidence}<p class="mt-1 text-gray-400">{activation.evidence}</p>{/if}
          {:else}
            <p class="mt-1 text-gray-400">No trigger information published.</p>
          {/if}
          {#each activation.prompt_prefixes || [] as prefix}<p class="mt-2 whitespace-pre-wrap"><strong>Prompt prefix:</strong> <code>{prefix}</code></p>{/each}
        </div>
      {/if}
      {#if material.settings_markdown}
        <details><summary class="cursor-pointer font-medium">Recommended settings</summary><ModelDescription content={material.settings_markdown} /></details>
      {/if}
      {#if material.training_markdown}
        <details><summary class="cursor-pointer font-medium">Training details</summary><ModelDescription content={material.training_markdown} /></details>
      {:else}<p class="text-gray-400">No structured training details published. Original descriptions may contain further guidance.</p>{/if}
      {#if material.usage?.author_guidance}
        <details><summary class="cursor-pointer font-medium">Original author guidance</summary><ModelDescription content={material.usage.author_guidance} /></details>
      {/if}
      {#if material.permissions_markdown}
        <details><summary class="cursor-pointer font-medium">License and publisher permissions</summary><ModelDescription content={material.permissions_markdown} /></details>
      {/if}
      <details>
        <summary class="cursor-pointer font-medium">Captured files ({captured.length})</summary>
        <ul class="mt-2 max-h-64 space-y-2 overflow-y-auto">{#each captured as file}<li><a class="break-all text-green-400 underline" href={downloadUrl(file)}>{file.label}</a><span class="ml-2 text-xs text-gray-500">{file.kind}</span></li>{/each}</ul>
      </details>
      {#if unavailable.length}
        <details>
          <summary class="cursor-pointer font-medium">Unavailable material ({unavailable.length})</summary>
          <ul class="mt-2 space-y-2 text-gray-400">{#each unavailable as file}<li><span class="font-medium text-gray-300">{file.label}:</span> {file.reason || 'Not captured'}</li>{/each}</ul>
        </details>
      {/if}
      {#if material.captured_at}<p class="text-xs text-gray-500">Captured {new Date(material.captured_at).toLocaleString()}</p>{/if}
    </div>
  {:else}
    <p class="mt-3 text-sm text-gray-400">No source capture is recorded yet. Capture it from the original Civitai version or pinned Hugging Face revision.</p>
  {/if}
</section>

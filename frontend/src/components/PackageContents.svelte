<script>
  import { api } from '../lib/api.js';
  import { formatSize } from '../lib/utils.js';
  import FormatEditor from './FormatEditor.svelte';

  let { modelId, onUpdated } = $props();
  let view = $state(null);
  let error = $state('');
  let showFiles = $state(false);
  let busy = $state('');

  async function load() {
    try {
      view = await api.getModel(modelId);
      error = '';
    } catch (err) {
      error = err.message;
    }
  }
  $effect(() => { modelId; load(); });

  const files = $derived(Object.fromEntries((view?.package?.files || []).map((f) => [f.id, f])));
  const status = $derived(view?.package_status || { members: {}, variants: [] });
  const variantStatus = (id) => status.variants.find((v) => v.id === id) || {};
  const sizeOf = (ids) => ids.reduce((total, id) => total + (files[id]?.size || 0), 0);
  const memberLabel = (id) => files[id]?.path || id;

  async function saveFormat(variantId, values) {
    view = await api.setVariantFormat(modelId, variantId, values);
    onUpdated?.();
  }

  async function run(kind) {
    busy = kind;
    error = '';
    try {
      if (kind === 'hash') await api.computeHash(modelId);
      else await api.refreshPreservedMaterial(modelId);
      await load();
    } catch (err) {
      error = err.message;
      await load();
    } finally {
      busy = '';
    }
  }
</script>

<section class="mb-4 rounded-lg border border-gray-700 bg-gray-800/60 p-4">
  <div class="flex flex-wrap items-center justify-between gap-2">
    <h4 class="text-xs uppercase tracking-wider text-gray-500">Package · {view?.package?.variants?.length || 0} variant{view?.package?.variants?.length === 1 ? '' : 's'}, {view?.package?.files?.length || 0} files</h4>
    <div class="flex gap-2">
      <button class="rounded bg-gray-700 px-2 py-1 text-xs text-gray-200 hover:bg-gray-600 disabled:opacity-50" disabled={!!busy} onclick={() => run('hash')}>{busy === 'hash' ? 'Hashing…' : 'Rehash files'}</button>
      <button class="rounded bg-gray-700 px-2 py-1 text-xs text-gray-200 hover:bg-gray-600 disabled:opacity-50" disabled={!!busy} onclick={() => run('refresh')}>{busy === 'refresh' ? 'Checking…' : 'Verify against source'}</button>
    </div>
  </div>
  {#if error}<p class="mt-2 text-sm text-red-400" role="alert">{error}</p>{/if}

  {#each view?.package?.variants || [] as variant (variant.id)}
    {@const state = variantStatus(variant.id)}
    <div class="mt-3 rounded border border-gray-700 bg-gray-900/60 p-3">
      <div class="flex flex-wrap items-center gap-2">
        <span class="text-sm font-medium text-gray-200">{variant.name || variant.id}</span>
        <span class="text-xs text-gray-500">{formatSize(sizeOf([...variant.weights, ...(variant.required || [])]))}</span>
        {#if !state.complete}
          <span class="rounded bg-red-900/40 px-2 py-0.5 text-xs text-red-300">Incomplete</span>
        {:else if state.verified}
          <span class="rounded bg-green-900/40 px-2 py-0.5 text-xs text-green-300">Verified</span>
        {:else}
          <span class="rounded bg-gray-800 px-2 py-0.5 text-xs text-gray-400" title="Rehash to check current bytes">Unverified</span>
        {/if}
      </div>
      <p class="mt-1 break-all font-mono text-xs text-gray-500">Load: {memberLabel(variant.entrypoint)}{variant.weights.length > 1 ? ` (+${variant.weights.length - 1} more weight file${variant.weights.length > 2 ? 's' : ''})` : ''}</p>
      {#each variant.relationships || [] as rel}
        <p class="mt-1 text-xs text-gray-400">{rel.role}: <span class="font-mono">{memberLabel(rel.file)}</span> <span class="text-gray-600">({rel.basis === 'publisher' ? 'publisher' : 'your choice'})</span></p>
      {/each}
      {#if state.missing?.length}
        <p class="mt-1 break-all text-xs text-red-400">Missing: {state.missing.join(', ')}</p>
      {/if}
      <FormatEditor format={variant.format} overrides={variant.overrides || []} onSave={(values) => saveFormat(variant.id, values)} />
    </div>
  {/each}

  <button class="mt-3 text-xs text-gray-400 underline hover:text-gray-200" onclick={() => showFiles = !showFiles} aria-expanded={showFiles}>
    {showFiles ? 'Hide files' : 'Show all files'}
  </button>
  {#if showFiles}
    <ul class="mt-2 max-h-64 space-y-1 overflow-y-auto">
      {#each view?.package?.files || [] as file (file.id)}
        {@const member = status.members[file.id] || {}}
        <li class="flex items-center gap-2 text-xs">
          <span class="min-w-0 flex-1 break-all font-mono {member.present ? 'text-gray-300' : 'text-red-400'}">{file.path}</span>
          <span class="shrink-0 text-gray-600">{file.role}</span>
          <span class="shrink-0 text-gray-500">{formatSize(file.size || 0)}</span>
          <span class="w-24 shrink-0 text-right {member.verification === 'verified' ? 'text-green-400' : member.verification === 'mismatch' ? 'text-red-400' : 'text-gray-500'}">
            {!member.present ? 'missing' : member.verification === 'no-published-hash' ? 'local hash only' : member.verification || 'unverified'}
          </span>
        </li>
      {/each}
    </ul>
  {/if}
</section>

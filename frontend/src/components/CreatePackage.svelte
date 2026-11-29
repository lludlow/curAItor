<script>
  import { untrack } from 'svelte';
  import { api } from '../lib/api.js';
  import { addToast } from '../lib/stores.js';

  // Explicit "Create package" from loose models: preview first, then only the shown moves.
  let { modelIds, defaultName = '', category = 'llm', categories = [], onCreated, onCancel } = $props();

  // Initial values only; the user edits them from here.
  let name = $state(untrack(() => defaultName));
  let targetCategory = $state(untrack(() => category));
  let preview = $state(null);
  let confirmed = $state({});
  let error = $state('');
  let busy = $state(false);

  async function loadPreview() {
    busy = true;
    error = '';
    try {
      preview = await api.previewCreatePackage({ model_ids: modelIds, name, category: targetCategory });
      confirmed = {};
    } catch (err) {
      error = err.message;
    }
    busy = false;
  }

  function variantsPayload() {
    return preview.proposal.variants.map((variant) => {
      const attached = preview.proposal.suggestions.filter((s) => s.variant === variant.id && confirmed[`${variant.id}|${s.file}`]);
      return { ...variant, required: [...new Set([...(variant.required || []), ...attached.map((s) => s.file)])],
               relationships: attached.map((s) => ({ role: s.role, file: s.file, basis: 'user-selected' })) };
    });
  }

  async function create() {
    busy = true;
    error = '';
    try {
      const result = await api.createPackage({ model_ids: modelIds, name, category: targetCategory, variants: variantsPayload() });
      if (result.warnings?.length) addToast({ type: 'warning', title: 'Package created with leftovers', message: result.warnings.join('; ') });
      else addToast({ type: 'success', title: 'Package created', message: name });
      onCreated?.(result.model);
    } catch (err) {
      error = err.message;
    }
    busy = false;
  }
</script>

<div class="mt-3 space-y-3 rounded border border-gray-700 bg-gray-900 p-3 text-sm">
  <p class="text-xs text-gray-400">Combine these files into one package. Grouping alone never moves files or claims they work together; this action does both, after you confirm.</p>
  <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
    <label class="text-xs text-gray-400">Package name<input bind:value={name} oninput={() => preview = null} class="mt-1 w-full rounded border border-gray-600 bg-gray-800 px-2 py-1 text-sm text-gray-200" /></label>
    <label class="text-xs text-gray-400">Category
      <select bind:value={targetCategory} onchange={() => preview = null} class="mt-1 w-full rounded border border-gray-600 bg-gray-800 px-2 py-1 text-sm text-gray-200">
        {#each categories as c}<option value={c.id}>{c.label}</option>{/each}
      </select>
    </label>
  </div>
  {#if !preview}
    <div class="flex gap-2">
      <button class="rounded bg-gray-700 px-3 py-1 text-xs text-gray-200 hover:bg-gray-600 disabled:opacity-50" disabled={busy || !name.trim()} onclick={loadPreview}>{busy ? 'Checking…' : 'Preview'}</button>
      <button class="rounded px-3 py-1 text-xs text-gray-400 hover:text-gray-200" onclick={onCancel}>Cancel</button>
    </div>
  {:else}
    {#if preview.conflicts.length}
      <ul class="space-y-1 text-xs text-yellow-300" role="alert">{#each preview.conflicts as c}<li>{c}</li>{/each}</ul>
    {:else}
      <p class="text-xs text-gray-300">{preview.adopt_in_place ? 'The folder' : 'New folder'} <span class="font-mono">{preview.destination}</span>{preview.adopt_in_place ? ' already holds only these files and becomes the package in place.' : ''}</p>
      {#if preview.moves.length}
        <ul class="space-y-0.5 font-mono text-xs text-gray-400">{#each preview.moves as m}<li class="break-all">{m.from} → {m.to}</li>{/each}</ul>
      {:else}<p class="text-xs text-gray-500">No files move.</p>{/if}
      {#each preview.proposal.variants as variant}
        <div class="rounded border border-gray-700 p-2">
          <p class="text-xs text-gray-200">{variant.name} <span class="font-mono text-gray-500">· loads {variant.entrypoint}</span></p>
          {#each preview.proposal.suggestions.filter((s) => s.variant === variant.id) as s}
            <label class="mt-1 flex items-start gap-2 text-xs text-gray-300">
              <input type="checkbox" bind:checked={confirmed[`${variant.id}|${s.file}`]} />
              <span>Attach <span class="font-mono">{s.file}</span> as {s.role} (only if you know it belongs)</span>
            </label>
          {/each}
        </div>
      {/each}
    {/if}
    {#if error}<p class="text-xs text-red-400" role="alert">{error}</p>{/if}
    <div class="flex gap-2">
      <button class="rounded bg-green-700 px-3 py-1 text-xs text-white hover:bg-green-600 disabled:opacity-50" disabled={busy || preview.conflicts.length} onclick={create}>{busy ? 'Creating…' : 'Create package'}</button>
      <button class="rounded px-3 py-1 text-xs text-gray-400 hover:text-gray-200" onclick={() => preview = null}>Back</button>
    </div>
  {/if}
  {#if error && !preview}<p class="text-xs text-red-400" role="alert">{error}</p>{/if}
</div>

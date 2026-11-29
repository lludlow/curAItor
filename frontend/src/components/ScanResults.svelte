<script>
  import { untrack } from 'svelte';
  import { api } from '../lib/api.js';
  import { formatSize } from '../lib/utils.js';

  let { results, categories, onCataloged, onDismiss } = $props();
  let items = $state(untrack(() =>
    (results.untracked || []).map((file) => ({
      ...file,
      selected: true,
      name: file.suggested_name || file.filename.replace(/\.[^.]+$/, '').replace(/[_-]/g, ' '),
      category: file.guessed_category || 'other',
      editing: false,
    }))
  ));
  let cataloging = $state(false);
  let error = $state(null);
  let activeCategory = $state(null);

  function toggleAll(checked) {
    items = items.map((item) => ({ ...item, selected: checked }));
  }

  const categoryLabel = (id) => categories.find((category) => category.id === id)?.label || id;
  let allSelected = $derived(items.length > 0 && items.every((item) => item.selected));
  let selectedCount = $derived(items.filter((item) => item.selected).length);
  let categoryCounts = $derived(categories.map((category) => ({ ...category, count: items.filter((item) => item.category === category.id).length })).filter((category) => category.count > 0));
  let visibleItems = $derived(activeCategory === null ? items : items.filter((item) => item.category === activeCategory));

  async function handleCatalog() {
    const selected = items.filter((item) => item.selected);
    if (selected.length === 0) return;
    cataloging = true;
    error = null;
    const addedPaths = new Set();
    const failures = [];
    try {
      // The API accepts at most 100 files per request; large scans need batches.
      for (let offset = 0; offset < selected.length; offset += 100) {
        const models = selected.slice(offset, offset + 100).map((item) => ({
          relative_path: item.relative_path,
          name: item.name,
          category: item.category,
          preserve_path: true,
        }));
        const result = await api.bulkCatalog(models);
        for (const model of result.cataloged || []) addedPaths.add(model.relative_path);
        failures.push(...(result.errors || []));
      }
      if (failures.length) {
        error = `${addedPaths.size} added; ${failures.length} could not be added. ${failures[0].relative_path}: ${failures[0].error}`;
      } else {
        onCataloged();
      }
    } catch (err) {
      error = `${addedPaths.size} added. ${err.message}`;
    } finally {
      // Keep failed and unselected rows, so partial success can be retried safely.
      items = items.filter((item) => !addedPaths.has(item.relative_path));
      activeCategory = null;
      cataloging = false;
    }
  }
</script>

<div class="mb-4 rounded-lg border border-gray-700 bg-gray-800">
  <div class="border-b border-gray-700 p-4">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <label class="flex items-center gap-3 text-sm font-medium text-gray-200">
        <input type="checkbox" checked={allSelected} onchange={(event) => toggleAll(event.target.checked)} disabled={cataloging} class="rounded" />
        {items.length} model{items.length !== 1 ? 's' : ''} found
      </label>
      <div class="flex items-center gap-3">
        <button class="rounded bg-green-700 px-4 py-2 text-sm font-medium text-white hover:bg-green-600 disabled:opacity-50" onclick={handleCatalog} disabled={cataloging || selectedCount === 0}>
          {cataloging ? 'Adding models…' : `Add ${selectedCount} to library`}
        </button>
        <button class="rounded px-2 py-1 text-gray-400 hover:text-gray-200 disabled:opacity-50" aria-label="Dismiss scan results" onclick={onDismiss} disabled={cataloging}>✕</button>
      </div>
    </div>
    <p class="mt-3 text-sm text-gray-400">Types come from folders and saved model information. Files stay in their current folders. Edit only what needs correcting.</p>
    <div class="mt-3 flex flex-wrap gap-2" aria-label="Filter scanned models by type">
      <button class="rounded px-3 py-1 text-sm {activeCategory === null ? 'bg-gray-600 text-white' : 'bg-gray-900 text-gray-400'}" aria-pressed={activeCategory === null} onclick={() => activeCategory = null}>All ({items.length})</button>
      {#each categoryCounts as category}
        <button class="rounded px-3 py-1 text-sm {activeCategory === category.id ? 'bg-gray-600 text-white' : 'bg-gray-900 text-gray-400'}" aria-pressed={activeCategory === category.id} onclick={() => activeCategory = category.id}>{category.id === 'other' ? 'Needs review' : category.label} ({category.count})</button>
      {/each}
    </div>
  </div>

  {#if error}<p class="bg-red-900/20 px-4 py-3 text-sm text-red-300" role="alert">{error}</p>{/if}
  {#if results.issues?.length}
    <details class="border-b border-gray-700 px-4 py-3 text-sm">
      <summary class="cursor-pointer text-yellow-400">{results.issues.length} metadata issue{results.issues.length !== 1 ? 's' : ''} found. Nothing was changed.</summary>
      <ul class="mt-2 space-y-1">{#each results.issues as issue}<li class="break-words text-gray-400"><span class="text-gray-300">{issue.path}</span>: {issue.message}</li>{/each}</ul>
    </details>
  {/if}

  <div class="max-h-[80vh] divide-y divide-gray-700 overflow-y-auto">
    {#each visibleItems as item (item.relative_path)}
      <div class="flex items-start gap-3 px-4 py-3">
        <input type="checkbox" bind:checked={item.selected} aria-label={`Select ${item.name}`} disabled={cataloging} class="mt-1 shrink-0 rounded" />
        <div class="min-w-0 flex-1">
          <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span class="break-words text-sm font-medium text-gray-200">{item.name}</span>
            <span class="rounded bg-gray-900 px-2 py-1 text-xs {item.category === 'other' ? 'text-yellow-400' : 'text-gray-400'}">{item.category === 'other' ? 'Needs review' : categoryLabel(item.category)}</span>
            <span class="text-xs text-gray-500">{formatSize(item.size)}</span>
            {#if item.portable?.status === 'native'}<span class="rounded bg-gray-900 px-2 py-1 text-xs text-green-400" title="Saved metadata will be used as-is">{item.portable.relocated_from ? 'Moved · saved info' : 'Saved info'}</span>{/if}
            {#if item.portable && item.portable.status !== 'native'}<span class="rounded bg-gray-900 px-2 py-1 text-xs text-yellow-400" title={(item.portable.errors || []).join('; ')}>Metadata needs repair</span>{/if}
          </div>
          <p class="mt-1 break-all text-xs text-gray-500">{item.relative_path}</p>
          {#if item.editing}
            <div class="mt-3 flex flex-wrap gap-3">
              <label class="min-w-0 flex-1 text-xs text-gray-400">Name
                <input bind:value={item.name} disabled={cataloging} class="mt-1 w-full rounded border border-gray-600 bg-gray-900 px-3 py-2 text-sm text-gray-200" />
              </label>
              <label class="text-xs text-gray-400">Type
                <select bind:value={item.category} disabled={cataloging} class="mt-1 block rounded border border-gray-600 bg-gray-900 px-3 py-2 text-sm text-gray-200">
                  {#each categories as category}<option value={category.id}>{category.label}</option>{/each}
                </select>
              </label>
            </div>
          {/if}
        </div>
        <button class="shrink-0 rounded px-2 py-1 text-sm text-gray-400 hover:text-gray-200 disabled:opacity-50" aria-label={`${item.editing ? 'Finish editing' : 'Edit'} ${item.name}`} aria-expanded={item.editing} onclick={() => item.editing = !item.editing} disabled={cataloging}>{item.editing ? 'Done' : 'Edit'}</button>
      </div>
    {/each}
  </div>
</div>

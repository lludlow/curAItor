<script>
  import { onMount } from 'svelte';
  import { api } from '../lib/api.js';

  let { hostId, categories, onSaved } = $props();
  let mappings = $state({});
  let loading = $state(true);
  let saving = $state(false);
  let error = $state('');
  let saved = $state(false);

  onMount(async () => {
    try {
      const result = await api.getHostLayout(hostId);
      mappings = result.mappings;
    } catch (err) {
      error = err.message;
    } finally {
      loading = false;
    }
  });

  async function save(event) {
    event.preventDefault();
    saving = true;
    saved = false;
    error = '';
    try {
      const clean = Object.fromEntries(Object.entries(mappings).filter(([, value]) => value.trim()).map(([key, value]) => [key, value.trim()]));
      await api.saveHostLayout(hostId, clean);
      saved = true;
      await onSaved();
    } catch (err) {
      error = err.message;
    } finally {
      saving = false;
    }
  }
</script>

<details class="mb-4 rounded-lg border border-gray-700 bg-gray-800 p-4">
  <summary class="cursor-pointer text-sm font-medium text-gray-200">Sync destinations</summary>
  <p class="mt-3 mb-4 max-w-prose text-sm text-gray-400">Choose a folder for each model type, relative to this host’s mounted directory. Leave a field empty to preserve the library path. Changes take effect the next time you sync.</p>
  {#if loading}
    <p class="text-sm text-gray-400">Loading destinations…</p>
  {:else}
    <form onsubmit={save}>
      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        {#each categories as category}
          <label class="block text-sm text-gray-300">
            {category.label}
            <input class="mt-1 w-full rounded border border-gray-600 bg-gray-900 px-3 py-2 text-gray-200" type="text" placeholder="Preserve library path" value={mappings[category.id] || ''} oninput={(event) => { mappings[category.id] = event.target.value; saved = false; }} />
          </label>
        {/each}
      </div>
      <button class="mt-4 rounded bg-jade px-4 py-2 text-sm font-medium text-ink hover:bg-jade-hover disabled:opacity-50" type="submit" disabled={saving}>{saving ? 'Saving…' : 'Save destinations'}</button>
      {#if saved}<p class="mt-3 text-sm text-green-400" role="status">Destinations saved. Sync models to apply them.</p>{/if}
    </form>
  {/if}
  {#if error}<p class="mt-3 text-sm text-red-400" role="alert">{error}</p>{/if}
</details>

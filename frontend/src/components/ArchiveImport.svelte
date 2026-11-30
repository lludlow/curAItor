<script>
  import { api } from '../lib/api.js';
  let result = $state(null);
  let busy = $state(false);
  let error = $state('');

  async function run(dryRun) {
    busy = true;
    error = '';
    try {
      result = await api.importArchive(dryRun);
    } catch (err) {
      error = err.message;
    } finally {
      busy = false;
    }
  }
</script>

<section class="mb-8 rounded-lg border border-gray-700 bg-gray-800 p-4">
  <h3 class="text-base font-semibold text-gray-200">Import existing AI Archive models</h3>
  <p class="mt-2 max-w-prose text-sm text-gray-400">Find archive manifests in the mounted library and add their models without moving files. Source revisions, hashes, activation guidance, and original metadata are retained. Import checks file sizes; it does not rehash weights.</p>
  <div class="mt-4 flex flex-wrap gap-3">
    <button class="rounded bg-gray-700 px-4 py-2 text-sm font-medium text-gray-200 hover:bg-gray-600 disabled:opacity-50" disabled={busy} onclick={() => run(true)}>{busy ? 'Scanning…' : 'Preview import'}</button>
    {#if result?.dry_run && result.imported > 0}
      <button class="rounded bg-jade px-4 py-2 text-sm font-medium text-ink hover:bg-jade-hover disabled:opacity-50" disabled={busy} onclick={() => run(false)}>Import {result.imported} model files</button>
    {/if}
  </div>
  {#if result}
    <p class="mt-3 text-sm text-gray-300" role="status">{result.manifests} manifests found. {result.imported} model files {result.dry_run ? 'ready to import' : 'imported'}. {result.skipped} already cataloged.</p>
    {#if !result.dry_run && result.imported > 0}<p class="mt-2 text-sm text-green-400">Open the Library to browse imported models.</p>{/if}
    {#each result.errors as item}
      <p class="mt-2 break-words text-sm text-red-400">{item.manifest}: {item.error}</p>
    {/each}
  {/if}
  {#if error}<p class="mt-3 text-sm text-red-400" role="alert">{error}</p>{/if}
</section>

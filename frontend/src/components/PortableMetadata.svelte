<script>
  import { api } from '../lib/api.js';
  let exportResult = $state(null);
  let rebuildResult = $state(null);
  let busy = $state('');
  let error = $state('');

  async function runExport(dryRun) {
    busy = 'export';
    error = '';
    try {
      exportResult = await api.exportPortable(dryRun);
    } catch (err) {
      error = err.message;
    } finally {
      busy = '';
    }
  }

  async function runRebuild(dryRun) {
    busy = 'rebuild';
    error = '';
    try {
      rebuildResult = await api.rebuildFromSidecars(dryRun);
    } catch (err) {
      error = err.message;
    } finally {
      busy = '';
    }
  }

  const restorable = (result) => (result.issues || []).filter((issue) => issue.type === 'missing-sidecar').length;
  const rebuildCount = (result) => result.imported + result.updated + result.relocated + (result.dry_run ? restorable(result) : 0);
</script>

<section class="mb-8 rounded-lg border border-gray-700 bg-gray-800 p-4">
  <h3 class="text-base font-semibold text-gray-200">Portable model metadata</h3>
  <p class="mt-2 max-w-prose text-sm text-gray-400">Each model keeps its name, edits, source identity, hashes, and source material in a <code>&lt;filename&gt;.json</code> file and an optional <code>&lt;filename&gt;.assets</code> folder next to it. Copy those along with the weights and the model stays identified on any machine, even if the <code>.gaitor</code> folder is gone.</p>

  <div class="mt-4">
    <h4 class="text-sm font-medium text-gray-200">Export existing catalog entries</h4>
    <p class="mt-1 max-w-prose text-sm text-gray-400">Writes metadata next to models that only exist in the catalog so far. Weights are never moved, and existing files are never overwritten. The catalog and its source material are left in place.</p>
    <div class="mt-3 flex flex-wrap gap-3">
      <button class="rounded bg-gray-700 px-4 py-2 text-sm font-medium text-gray-200 hover:bg-gray-600 disabled:opacity-50" disabled={!!busy} onclick={() => runExport(true)}>{busy === 'export' ? 'Checking…' : 'Preview export'}</button>
      {#if exportResult?.dry_run && exportResult.planned.length > 0}
        <button class="rounded bg-green-700 px-4 py-2 text-sm font-medium text-white hover:bg-green-600 disabled:opacity-50" disabled={!!busy} onclick={() => runExport(false)}>Export {exportResult.planned.length} models</button>
      {/if}
    </div>
    {#if exportResult}
      <p class="mt-3 text-sm text-gray-300" role="status">
        {exportResult.dry_run ? `${exportResult.planned.length} ready to export.` : `${exportResult.exported} exported.`}
        {exportResult.already_portable} already portable.
        {#if exportResult.conflicts.length}{exportResult.conflicts.length} need attention.{/if}
      </p>
      {#each [...exportResult.conflicts, ...exportResult.errors] as item}
        <p class="mt-2 break-words text-sm text-yellow-400">{item.path}: {item.error}</p>
      {/each}
    {/if}
  </div>

  <div class="mt-6">
    <h4 class="text-sm font-medium text-gray-200">Rebuild catalog from metadata files</h4>
    <p class="mt-1 max-w-prose text-sm text-gray-400">Reads every portable metadata file in the library. This adds copied-in or moved models and loads changes made outside gAItor. Weights are not rehashed and no sources are contacted, so recorded verification shows as unverified until you rehash.</p>
    <div class="mt-3 flex flex-wrap gap-3">
      <button class="rounded bg-gray-700 px-4 py-2 text-sm font-medium text-gray-200 hover:bg-gray-600 disabled:opacity-50" disabled={!!busy} onclick={() => runRebuild(true)}>{busy === 'rebuild' ? 'Reading…' : 'Preview rebuild'}</button>
      {#if rebuildResult?.dry_run && rebuildCount(rebuildResult) > 0}
        <button class="rounded bg-green-700 px-4 py-2 text-sm font-medium text-white hover:bg-green-600 disabled:opacity-50" disabled={!!busy} onclick={() => runRebuild(false)}>Apply {rebuildCount(rebuildResult)} changes</button>
      {/if}
    </div>
    {#if rebuildResult}
      <p class="mt-3 text-sm text-gray-300" role="status">
        {rebuildResult.imported} new, {rebuildResult.updated} updated, {rebuildResult.relocated} moved, {rebuildResult.unchanged} unchanged{#if rebuildResult.restored?.length}, {rebuildResult.restored.length} missing metadata file(s) recreated{/if}{rebuildResult.dry_run ? ' (preview)' : ''}.
        {#if rebuildResult.categories_added.length}Categories restored: {rebuildResult.categories_added.join(', ')}.{/if}
      </p>
      {#each rebuildResult.conflicts as item}
        <p class="mt-2 break-words text-sm text-yellow-400">{item.path}: {item.error}</p>
      {/each}
      {#each rebuildResult.issues as issue}
        <p class="mt-2 break-words text-sm text-yellow-400">{issue.path}: {issue.message}</p>
      {/each}
    {/if}
  </div>
  {#if error}<p class="mt-3 text-sm text-red-400" role="alert">{error}</p>{/if}
</section>

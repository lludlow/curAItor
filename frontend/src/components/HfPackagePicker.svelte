<script>
  import { api } from '../lib/api.js';
  import { addToast } from '../lib/stores.js';
  import { formatSize } from '../lib/utils.js';
  import FormatEditor from './FormatEditor.svelte';

  let { url, categories = [], onStarted } = $props();

  let repo = $state(null);
  let loading = $state(false);
  let error = $state('');
  let selected = $state(new Set());
  let open = $state(new Set());
  let review = $state(null);
  let variants = $state([]);
  let confirmed = $state({});
  let collision = $state(null);
  let separateRevision = $state(false);
  let name = $state('');
  let category = $state('llm');
  let baseModel = $state('');
  let submitting = $state(false);

  async function inspect() {
    loading = true;
    error = '';
    repo = null;
    review = null;
    try {
      repo = await api.inspectHf(url);
      selected = new Set(repo.preselected || []);
      open = new Set([...selected].map(folderOf));
      name = repo.existing?.[0]?.name || repo.suggested_name;
      baseModel = repo.base_model || '';
      category = categories.some((c) => c.id === 'llm') && (repo.pipeline_tag || '').includes('text') ? 'llm' : category;
    } catch (err) {
      error = err.message;
    }
    loading = false;
  }
  $effect(() => { url; inspect(); });

  const folderOf = (path) => (path.includes('/') ? path.split('/')[0] : '');
  const existingMembers = $derived(repo?.existing?.[0]?.members || {});
  const folders = $derived.by(() => {
    const groups = new Map();
    for (const file of repo?.files || []) {
      const key = folderOf(file.path);
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(file);
    }
    return [...groups.entries()].sort(([a], [b]) => (a === '' ? -1 : b === '' ? 1 : a.localeCompare(b)));
  });
  const selectedFiles = $derived((repo?.files || []).filter((f) => selected.has(f.path)));
  const selectedBytes = $derived(selectedFiles.reduce((sum, f) => sum + (f.size || 0), 0));
  // A vision repo whose projectors were left out downloads as text-only; say so before review.
  // Same rule as the backend's suggestions: a projector serves weights in its own folder or below it.
  const dirOf = (path) => (path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : '');
  const fits = (projector, weight) => {
    const p = dirOf(projector), w = dirOf(weight);
    return p === '' || w === p || w.startsWith(`${p}/`);
  };
  const projectors = $derived((repo?.files || []).filter((f) => f.role === 'vision-projector'));
  const uncovered = $derived(selectedFiles.filter((f) => f.role === 'weights'
    && !projectors.some((p) => (selected.has(p.path) || existingMembers[p.path]) && fits(p.path, f.path))));
  const offeredProjectors = $derived(projectors.filter((p) => !selected.has(p.path)
    && uncovered.some((w) => fits(p.path, w.path))));
  const missingProjector = $derived(offeredProjectors.length > 0);
  const isVisionRepo = $derived(/image|vision|video/.test(repo?.pipeline_tag || ''));

  function toggle(path) {
    const next = new Set(selected);
    next.has(path) ? next.delete(path) : next.add(path);
    selected = next;
    review = null;
  }
  function toggleFolder(files, checked) {
    const next = new Set(selected);
    for (const file of files) checked ? next.add(file.path) : next.delete(file.path);
    selected = next;
    review = null;
  }
  function toggleOpen(key) {
    const next = new Set(open);
    next.has(key) ? next.delete(key) : next.add(key);
    open = next;
  }

  async function propose() {
    error = '';
    collision = null;
    try {
      review = await api.proposeHfPackage({ repo_id: repo.repo_id, commit: repo.commit, paths: [...selected], separate_revision: separateRevision });
      variants = review.proposal.variants.map((v) => ({ ...v, original: v.format || {}, overrides: [] }));
      // A sole matching projector starts ticked; the user still confirms by downloading.
      confirmed = Object.fromEntries((review.proposal.suggestions || [])
        .filter((s) => s.recommended).map((s) => [`${s.variant}|${s.file}`, true]));
    } catch (err) {
      review = null;
      if (err.status === 409 && err.body?.collisions) collision = err.body;
      else error = err.message;
    }
  }

  function useSeparateRevision() {
    separateRevision = true;
    collision = null;
    propose();
  }

  const suggestionsFor = (variantId) => (review?.proposal.suggestions || []).filter((s) => s.variant === variantId && !s.existing);
  const existingSuggestions = $derived((review?.proposal.suggestions || []).filter((s) => s.existing));

  function payloadAttachments() {
    return existingSuggestions.filter((s) => confirmed[`${s.variant}|${s.file}`]).map((s) => ({ variant: s.variant, file: s.file }));
  }

  function payloadVariants() {
    return variants.map((variant) => {
      const attached = suggestionsFor(variant.id).filter((s) => confirmed[`${variant.id}|${s.file}`]);
      const required = [...new Set([...(variant.required || []), ...attached.map((s) => s.file)])];
      return {
        id: variant.id, name: variant.name, entrypoint: variant.entrypoint, weights: variant.weights,
        required, optional: variant.optional || [],
        relationships: attached.map((s) => ({ role: s.role, file: s.file, basis: 'user-selected' })),
        format: variant.format, overrides: variant.overrides,
      };
    });
  }

  async function download() {
    submitting = true;
    error = '';
    try {
      await api.downloadHfPackage({
        repo_id: repo.repo_id, commit: repo.commit, paths: [...selected], separate_revision: separateRevision,
        variants: payloadVariants(), attachments: payloadAttachments(), category, name, base_model: baseModel || null,
      });
      addToast({ type: 'info', title: 'Download started', message: `${selected.size} file(s) from ${repo.repo_id}` });
      onStarted?.();
    } catch (err) {
      if (err.status === 409 && err.body?.collisions) collision = err.body;
      else error = err.message;
    }
    submitting = false;
  }

  function editFormat(variant, values) {
    variant.format = { ...(variant.format || {}) };
    for (const [key, value] of Object.entries(values)) {
      if (value === null || (Array.isArray(value) && !value.length)) delete variant.format[key];
      else variant.format[key] = value;
      if (!variant.overrides.includes(`format.${key}`)) variant.overrides = [...variant.overrides, `format.${key}`];
    }
  }
</script>

<div class="mb-6 rounded-lg border border-gray-700 bg-gray-800 p-5">
  {#if loading}
    <p class="text-sm text-gray-400">Reading repository…</p>
  {:else if repo}
    <div class="flex flex-wrap items-center gap-2">
      <span class="rounded-full bg-gray-700 px-2 py-0.5 text-xs text-gray-300">huggingface</span>
      <span class="font-mono text-sm text-gray-200">{repo.repo_id}</span>
      <span class="font-mono text-xs text-gray-400" title={repo.commit}>pinned at {repo.commit.slice(0, 12)}</span>
    </div>
    {#if repo.existing?.length}
      <p class="mt-2 text-sm text-gray-400">Already in your library as <strong class="text-gray-200">{repo.existing[0].name}</strong> ({repo.existing[0].variants.length} variant{repo.existing[0].variants.length === 1 ? '' : 's'}). New files are added to it; nothing already downloaded is copied again.</p>
    {/if}
    <p class="mt-3 text-sm text-gray-400">Choose the files you want. Folders and filenames only suggest how files group into variants; you can adjust that next.</p>

    <div class="mt-3 max-h-96 divide-y divide-gray-700 overflow-y-auto rounded border border-gray-700">
      {#each folders as [key, files] (key)}
        {@const count = files.filter((f) => selected.has(f.path)).length}
        <div>
          {#if key}
            <div class="flex items-center gap-2 bg-gray-900/60 px-3 py-2">
              <input type="checkbox" aria-label={`Select folder ${key}`} checked={count === files.length} indeterminate={count > 0 && count < files.length}
                     onchange={(e) => toggleFolder(files, e.target.checked)} />
              <button class="flex-1 text-left font-mono text-sm text-gray-200" onclick={() => toggleOpen(key)} aria-expanded={open.has(key)}>{open.has(key) ? '▾' : '▸'} {key}/</button>
              <span class="text-xs text-gray-500">{files.length} files · {formatSize(files.reduce((s, f) => s + (f.size || 0), 0))}</span>
            </div>
          {/if}
          {#if !key || open.has(key)}
            {#each files as file (file.path)}
              <label class="flex items-center gap-2 px-3 py-1.5 text-xs {key ? 'pl-8' : ''}">
                <input type="checkbox" checked={selected.has(file.path)} onchange={() => toggle(file.path)} />
                <span class="min-w-0 flex-1 break-all font-mono text-gray-300">{key ? file.path.slice(key.length + 1) : file.path}</span>
                {#if existingMembers[file.path]}<span class="text-green-500">in library</span>{/if}
                <span class="shrink-0 text-gray-600">{file.role}</span>
                <span class="w-20 shrink-0 text-right text-gray-500">{formatSize(file.size || 0)}</span>
              </label>
            {/each}
          {/if}
        </div>
      {/each}
    </div>

    {#if missingProjector}
      <div class="mt-3 rounded border border-yellow-700 bg-yellow-900/20 p-3 text-sm text-yellow-200" role="status">
        <p>{#if isVisionRepo}This is a vision model ({repo.pipeline_tag}).{:else}This repository publishes vision projectors.{/if} Without a projector the weights download as text-only.</p>
        <div class="mt-2 flex flex-wrap gap-2">
          {#each offeredProjectors as file (file.path)}
            <button class="rounded bg-yellow-700 px-3 py-1 font-mono text-xs text-white hover:bg-yellow-600" onclick={() => toggle(file.path)}>
              Add {file.path} · {formatSize(file.size || 0)}
            </button>
          {/each}
        </div>
      </div>
    {/if}

    <div class="mt-3 flex flex-wrap items-center gap-3">
      <span class="text-sm text-gray-400">{selected.size} selected · {formatSize(selectedBytes)}</span>
      <button class="rounded bg-gray-700 px-4 py-2 text-sm text-gray-200 hover:bg-gray-600 disabled:opacity-50" disabled={!selected.size} onclick={propose}>Review variants</button>
    </div>

    {#if collision}
      <div class="mt-3 rounded border border-yellow-700 bg-yellow-900/20 p-3 text-sm text-yellow-200" role="alert">
        <p>{collision.detail}</p>
        <button class="mt-2 rounded bg-yellow-700 px-3 py-1 text-xs text-white hover:bg-yellow-600" onclick={useSeparateRevision}>Keep the existing files and download as a separate revision</button>
      </div>
    {/if}

    {#if review}
      <div class="mt-4 border-t border-gray-700 pt-4">
        <p class="text-sm text-gray-300">
          {#if review.target}Adds to <strong>{review.target.name}</strong> at <span class="font-mono">{review.target.relative_path}</span>.{:else}New package in <span class="font-mono">{category}/</span>{#if separateRevision} for revision {repo.commit.slice(0, 7)}{/if}.{/if}
          Downloads {formatSize(review.download_bytes)}{#if review.reuse.length}; reuses {review.reuse.length} identical file(s) already in the library{/if}.
        </p>
        {#if !review.target}
          <div class="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-3">
            <label class="text-xs text-gray-400">Name<input bind:value={name} class="mt-1 w-full rounded border border-gray-600 bg-gray-900 px-2 py-1.5 text-sm text-gray-200" /></label>
            <label class="text-xs text-gray-400">Category
              <select bind:value={category} class="mt-1 w-full rounded border border-gray-600 bg-gray-900 px-2 py-1.5 text-sm text-gray-200">
                {#each categories as c}<option value={c.id}>{c.label}</option>{/each}
              </select>
            </label>
            <label class="text-xs text-gray-400">Base model<input bind:value={baseModel} class="mt-1 w-full rounded border border-gray-600 bg-gray-900 px-2 py-1.5 text-sm text-gray-200" /></label>
          </div>
        {/if}

        {#each variants as variant (variant.id)}
          <div class="mt-3 rounded border border-gray-700 bg-gray-900/60 p-3">
            <label class="text-xs text-gray-400">Variant name
              <input bind:value={variant.name} class="mt-1 w-full rounded border border-gray-600 bg-gray-800 px-2 py-1 text-sm text-gray-200" />
            </label>
            <label class="mt-2 block text-xs text-gray-400">Entry file (what a runtime loads)
              <select bind:value={variant.entrypoint} class="mt-1 w-full rounded border border-gray-600 bg-gray-800 px-2 py-1 font-mono text-xs text-gray-200">
                {#each [...variant.weights, ...(variant.required || [])] as path}<option value={path}>{path}</option>{/each}
              </select>
            </label>
            <p class="mt-2 text-xs text-gray-500">{variant.weights.length} weight file{variant.weights.length === 1 ? '' : 's'}{#if variant.required?.length}, {variant.required.length} required file(s){/if}</p>
            {#each suggestionsFor(variant.id) as suggestion}
              <label class="mt-2 flex items-start gap-2 text-xs text-gray-300">
                <input type="checkbox" bind:checked={confirmed[`${variant.id}|${suggestion.file}`]} />
                <span>Attach <span class="font-mono">{suggestion.file}</span> as this variant's {suggestion.role}. <span class="text-gray-500">{suggestion.recommended ? "It's the only projector beside these weights; untick it if it doesn't belong." : "Only if you know it belongs; the name alone doesn't prove it."}</span></span>
              </label>
            {/each}
            <FormatEditor format={variant.format} overrides={variant.overrides} onSave={async (values) => editFormat(variant, values)} />
          </div>
        {/each}

        {#if existingSuggestions.length}
          <div class="mt-3 rounded border border-gray-700 bg-gray-900/60 p-3">
            <p class="text-xs text-gray-400">Variants already in {review.target?.name}</p>
            {#each existingSuggestions as suggestion (`${suggestion.variant}|${suggestion.file}`)}
              <label class="mt-2 flex items-start gap-2 text-xs text-gray-300">
                <input type="checkbox" bind:checked={confirmed[`${suggestion.variant}|${suggestion.file}`]} />
                <span>Attach <span class="font-mono">{suggestion.file}</span> to <strong>{suggestion.variant_name}</strong> as its {suggestion.role}.</span>
              </label>
            {/each}
          </div>
        {/if}

        {#if error}<p class="mt-3 text-sm text-red-400" role="alert">{error}</p>{/if}
        <button class="mt-4 rounded bg-green-600 px-4 py-2 text-sm text-white hover:bg-green-500 disabled:opacity-50" disabled={submitting} onclick={download}>
          {submitting ? 'Starting…' : `Download ${formatSize(review.download_bytes)}`}
        </button>
      </div>
    {/if}
  {/if}
  {#if error && !review}<p class="mt-3 text-sm text-red-400" role="alert">{error}</p>{/if}
</div>

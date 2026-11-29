<script>
  // Model format, quantization, precision, and runtime compatibility.
  // Values are open text; suggestions keep labels consistent. Only changed
  // fields are sent, and each one becomes a personal override.
  let { format = null, overrides = [], onSave, compact = false } = $props();

  const FIELDS = [
    { key: 'model_format', label: 'Model format', options: ['hf', 'gguf', 'mlx', 'gptq', 'awq', 'exl2', 'exl3', 'onnx', 'other'] },
    { key: 'file_format', label: 'File format', options: ['safetensors', 'gguf', 'pytorch', 'onnx'] },
    { key: 'quantization_method', label: 'Quantization', options: ['none', 'gguf', 'mlx', 'gptq', 'awq', 'exl2', 'exl3', 'compressed-tensors', 'bitsandbytes', 'qns'] },
    { key: 'precision', label: 'Precision (publisher label)', options: [] },
  ];
  const listId = (key) => `format-options-${key}`;

  let editing = $state(false);
  let saving = $state(false);
  let error = $state('');
  let draft = $state({});
  let runtimes = $state([]);
  let newRuntime = $state('');

  function start() {
    draft = Object.fromEntries(FIELDS.map((f) => [f.key, format?.[f.key] || '']));
    runtimes = (format?.compatible_runtimes || []).map((r) => ({ ...r }));
    newRuntime = '';
    error = '';
    editing = true;
  }

  function addRuntime() {
    const name = newRuntime.trim();
    if (!name) return;
    runtimes = [...runtimes.filter((r) => r.runtime !== name), { runtime: name, basis: 'user-verified' }];
    newRuntime = '';
  }

  async function save() {
    const changes = {};
    for (const field of FIELDS) {
      const value = draft[field.key].trim();
      if (value !== (format?.[field.key] || '')) changes[field.key] = value || null;
    }
    if (JSON.stringify(runtimes) !== JSON.stringify(format?.compatible_runtimes || [])) {
      changes.compatible_runtimes = runtimes;
    }
    if (!Object.keys(changes).length) { editing = false; return; }
    saving = true;
    error = '';
    try {
      await onSave(changes);
      editing = false;
    } catch (err) {
      error = err.message;
    } finally {
      saving = false;
    }
  }

  const isOverride = (key) => overrides.includes(`format.${key}`);
</script>

{#if !editing}
  <div class="flex flex-wrap items-center gap-1.5 {compact ? '' : 'mt-1'}">
    {#each FIELDS as field}
      {#if format?.[field.key]}
        <span class="rounded bg-gray-900 px-2 py-0.5 text-xs text-gray-300" title="{field.label}{isOverride(field.key) ? ' (set by you)' : ' (suggested)'}">
          {format[field.key]}{#if isOverride(field.key)}<span class="text-green-500" aria-label="set by you"> •</span>{/if}
        </span>
      {/if}
    {/each}
    {#each format?.compatible_runtimes || [] as runtime}
      <span class="rounded px-2 py-0.5 text-xs {runtime.basis === 'user-verified' ? 'bg-green-900/40 text-green-300' : 'bg-blue-900/40 text-blue-300'}"
            title={runtime.basis === 'user-verified' ? 'You verified this runtime' : `Publisher claim${runtime.evidence ? ': ' + runtime.evidence : ''}`}>
        {runtime.runtime} · {runtime.basis === 'user-verified' ? 'verified' : 'publisher'}
      </span>
    {/each}
    {#if !format || !Object.keys(format).length}<span class="text-xs italic text-gray-600">Format unknown</span>{/if}
    {#if onSave}<button class="text-xs text-gray-500 underline hover:text-gray-300" onclick={start}>Edit format</button>{/if}
  </div>
{:else}
  <div class="mt-2 space-y-2 rounded border border-gray-700 bg-gray-900 p-3">
    <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
      {#each FIELDS as field}
        <label class="text-xs text-gray-400">{field.label}
          <input bind:value={draft[field.key]} list={field.options.length ? listId(field.key) : undefined}
                 class="mt-1 w-full rounded border border-gray-600 bg-gray-800 px-2 py-1 text-sm text-gray-200" />
          {#if field.options.length}
            <datalist id={listId(field.key)}>{#each field.options as option}<option value={option}></option>{/each}</datalist>
          {/if}
        </label>
      {/each}
    </div>
    <div>
      <p class="text-xs text-gray-400">Compatible runtimes <span class="text-gray-600">(none listed means unknown)</span></p>
      <ul class="mt-1 space-y-1">
        {#each runtimes as runtime, index}
          <li class="flex items-center gap-2 text-xs text-gray-300">
            <span>{runtime.runtime}</span>
            <span class="text-gray-500">{runtime.basis === 'user-verified' ? 'verified by you' : `publisher${runtime.evidence ? ' · ' + runtime.evidence : ''}`}</span>
            <button class="ml-auto text-gray-500 hover:text-red-400" aria-label={`Remove ${runtime.runtime}`} onclick={() => runtimes = runtimes.filter((_, i) => i !== index)}>✕</button>
          </li>
        {/each}
      </ul>
      <div class="mt-1 flex gap-2">
        <input bind:value={newRuntime} placeholder="Runtime you verified, e.g. llama.cpp" onkeydown={(e) => e.key === 'Enter' && addRuntime()}
               class="flex-1 rounded border border-gray-600 bg-gray-800 px-2 py-1 text-sm text-gray-200" />
        <button class="rounded bg-gray-700 px-2 py-1 text-xs text-gray-200 hover:bg-gray-600" onclick={addRuntime}>Add</button>
      </div>
    </div>
    {#if error}<p class="text-xs text-red-400" role="alert">{error}</p>{/if}
    <div class="flex gap-2">
      <button class="rounded bg-green-700 px-3 py-1 text-xs text-white hover:bg-green-600 disabled:opacity-50" disabled={saving} onclick={save}>{saving ? 'Saving…' : 'Save format'}</button>
      <button class="rounded px-3 py-1 text-xs text-gray-400 hover:text-gray-200" onclick={() => editing = false}>Cancel</button>
    </div>
  </div>
{/if}

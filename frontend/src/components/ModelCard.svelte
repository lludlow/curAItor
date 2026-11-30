<script>
  import { modelFileType } from '../lib/utils.js';
  import { api } from '../lib/api.js';
  import defaultThumb from '../assets/default-thumb.svg';
  import { autoplayVideo } from '../lib/autoplayVideo.js';

  let { model, formatSize, onSelect, isDuplicate, hostMode, hostCount } = $props();

  const ext = $derived(modelFileType(model));
  const extBadge = $derived(ext.toUpperCase());
  const extColor = $derived(
    ext === 'safetensors' ? 'bg-blue-900/50 text-blue-400' :
    ext === 'gguf' ? 'bg-purple-900/50 text-purple-400' :
    ext === 'ckpt' ? 'bg-yellow-900/50 text-yellow-400' :
    ext === 'bin' ? 'bg-gray-700 text-gray-400' :
    ext === 'pt' || ext === 'pth' ? 'bg-orange-900/50 text-orange-400' :
    ext === 'onnx' ? 'bg-teal-900/50 text-teal-400' :
    'bg-gray-700 text-gray-400'
  );
  const thumbUrl = $derived(model.thumbnail ? api.getThumbnailUrl(model.id) : null);
  const videoUrl = $derived(model.thumbnail_video ? api.getThumbnailVideoUrl(model.id) : null);
</script>

<button
  class="{hostMode ? '' : 'bg-gray-800 rounded-lg border border-gray-700 hover:border-green-600/50'} transition-colors cursor-pointer text-left w-full overflow-hidden"
  onclick={onSelect}
>
  {#if videoUrl}
    <div class="w-full h-40 bg-gray-900 flex items-center justify-center">
      <video use:autoplayVideo={videoUrl} poster={thumbUrl} muted loop playsinline disablepictureinpicture
             aria-label={model.name} class="max-w-full max-h-40 object-contain"></video>
    </div>
  {:else if thumbUrl}
    <div class="w-full h-40 bg-gray-900 flex items-center justify-center">
      <img src={thumbUrl} alt={model.name} class="max-w-full max-h-40 object-contain" />
    </div>
  {:else}
    <div class="w-full h-40 bg-gray-900/50 flex items-center justify-center">
      <img src={defaultThumb} alt="" class="max-w-full max-h-24 object-contain" />
    </div>
  {/if}
  <div class="p-4">
    <div class="flex items-start justify-between mb-2">
      <h3 class="font-medium text-gray-100 truncate text-sm">{model.name}</h3>
    </div>
    <div class="flex items-center gap-2 mb-2 flex-wrap">
      <span class="text-xs font-medium px-2.5 py-1 rounded bg-green-900/40 text-green-400 border border-green-700/40">
        {model.category}
      </span>
      {#if model.base_model}
        <span class="text-xs font-medium px-2 py-0.5 rounded bg-purple-900/40 text-purple-400 border border-purple-700/40">
          {model.base_model}
        </span>
      {/if}
    </div>
    <p class="text-xs text-gray-500 truncate mb-3">{#if model.kind === 'package'}<span class="mr-1 rounded bg-indigo-900/40 px-1.5 py-0.5 text-indigo-300">package · {model.package?.variants?.length || 0} variant{model.package?.variants?.length === 1 ? '' : 's'}</span>{/if}{model.filename}</p>
    <div class="flex items-center justify-between text-xs text-gray-500">
      <span>{formatSize(model.size)}</span>
      <div class="flex items-center gap-2">
        {#if model.source?.url}
          <svg class="w-3.5 h-3.5 text-gray-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <title>Has source URL</title>
            <path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71" />
            <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71" />
          </svg>
        {/if}
        {#if model.group_id}
          <svg class="w-3.5 h-3.5 text-blue-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <title>Grouped with other models</title>
            <rect x="3" y="3" width="7" height="7" /><rect x="14" y="3" width="7" height="7" /><rect x="3" y="14" width="7" height="7" /><rect x="14" y="14" width="7" height="7" />
          </svg>
        {/if}
        {#if hostCount > 0}
          <span class="flex items-center gap-0.5 text-emerald-400" title="Synced to {hostCount} host{hostCount !== 1 ? 's' : ''}">
            <svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
              <rect x="2" y="3" width="20" height="14" rx="2" /><line x1="8" y1="21" x2="16" y2="21" /><line x1="12" y1="17" x2="12" y2="21" />
            </svg>
            <span class="text-[10px] font-medium">{hostCount}</span>
          </span>
        {/if}
        {#if isDuplicate}
          <span class="text-yellow-500" title="Duplicate hash detected">DUP</span>
        {/if}
        {#if model.hash?.sha256}
          <span class="text-green-500" title="Hash verified">&#x2713;</span>
        {/if}
        {#if extBadge}
          <span class="px-1.5 py-0.5 rounded {extColor} font-mono text-[10px]">{extBadge}</span>
        {/if}
      </div>
    </div>
  </div>
</button>

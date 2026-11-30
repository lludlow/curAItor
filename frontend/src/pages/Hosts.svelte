<script>
  import { onMount, onDestroy } from 'svelte';
  import { api } from '../lib/api.js';
  import { formatSize, formatHostName } from '../lib/utils.js';
  import ModelCard from '../components/ModelCard.svelte';
  import ModelDetail from '../components/ModelDetail.svelte';
  import HostLayout from '../components/HostLayout.svelte';
  import HostScanResults from '../components/HostScanResults.svelte';

  let { onBack, onResetRef } = $props();

  let hosts = $state([]);
  let selectedHost = $state(null);
  let syncStatus = $state([]);
  let categories = $state([]);
  let loading = $state(true);
  let syncing = $state({});
  let error = $state(null);
  let search = $state('');
  let activeCategory = $state(null);
  let confirmRemove = $state(null);
  let scanning = $state(false);
  let scanResults = $state(null);
  let scanKey = $state(0);
  let linking = $state({});
  let selectedModel = $state(null);
  let selectedHostItem = $state(null);
  let showIgnoreList = $state(false);
  let ignorePatterns = $state([]);
  let showImportModal = $state(false);
  let importPreview = $state(null);
  let importSelections = $state({});
  let importIgnorePatterns = $state(true);
  let importing = $state(false);
  let validating = $state(false);
  let validationResults = $state(null);
  let showResultsModal = $state(false);
  let taskResults = $state(null);

  function usagePercent(total, free) {
    if (!total) return 0;
    return Math.round(((total - free) / total) * 100);
  }

  function handleTaskComplete() {
    syncing = {};
    refreshHost();
  }

  function handleSelectHostEvent(e) {
    const hostId = e.detail;
    const host = hosts.find(h => h.id === hostId);
    if (host) selectHost(host);
  }

  function resetToList(reselect = false) {
    selectedHost = null;
    selectedModel = null;
    selectedHostItem = null;
    scanResults = null;
    showIgnoreList = false;
    ignorePatterns = [];
    // Re-apply auto-select for single host when triggered from navbar
    if (reselect && hosts.length === 1 && hosts[0].health?.status !== 'offline' && hosts[0].health?.status !== 'error') {
      selectHost(hosts[0]);
    }
  }

  // Expose reset function to parent via callback ref
  $effect(() => {
    if (onResetRef) onResetRef(resetToList);
  });

  onMount(async () => {
    try {
      const [hostData, catsData] = await Promise.all([
        api.listHosts(),
        api.getCategories(),
      ]);
      hosts = hostData.hosts || [];
      categories = catsData.categories || [];
      // Auto-select if only one host
      if (hosts.length === 1 && hosts[0].health?.status !== 'offline' && hosts[0].health?.status !== 'error') {
        selectHost(hosts[0]);
      }
    } catch (err) {
      error = err.message;
    }
    loading = false;
    window.addEventListener('curaitor:task-complete', handleTaskComplete);
    window.addEventListener('curaitor:select-host', handleSelectHostEvent);
    window.addEventListener('curaitor:task-results', handleTaskResults);
  });

  onDestroy(() => {
    window.removeEventListener('curaitor:task-complete', handleTaskComplete);
    window.removeEventListener('curaitor:select-host', handleSelectHostEvent);
    window.removeEventListener('curaitor:task-results', handleTaskResults);
  });

  function handleTaskResults(e) {
    const task = e.detail;
    if (task.metadata) {
      taskResults = task.metadata;
      showResultsModal = true;
    }
  }

  async function selectHost(host) {
    selectedHost = host;
    loading = true;
    search = '';
    activeCategory = null;
    showIgnoreList = false;
    try {
      const data = await api.getHostSyncStatus(host.id);
      syncStatus = data.status || [];
    } catch (err) {
      error = err.message;
      syncStatus = [];
    }
    loading = false;
    // Load ignore count in background
    api.getIgnorePatterns(host.id).then(r => { ignorePatterns = r.patterns || []; }).catch(() => {});
  }

  // Reload the current host's sync status after an action, preserving the
  // active category filter and search query (#10).
  async function refreshHost() {
    if (!selectedHost) return;
    try {
      const data = await api.getHostSyncStatus(selectedHost.id);
      syncStatus = data.status || [];
    } catch (err) {
      error = err.message;
    }
  }

  async function syncModel(modelId) {
    syncing = { ...syncing, [modelId]: true };
    error = null;
    try {
      await api.syncModelToHost(selectedHost.id, modelId);
    } catch (err) {
      error = err.message;
      syncing = { ...syncing, [modelId]: false };
    }
  }

  async function removeModel(modelId) {
    syncing = { ...syncing, [modelId]: true };
    try {
      await api.removeFromHost(selectedHost.id, modelId);
      await refreshHost();
    } catch (err) {
      error = err.message;
    }
    syncing = { ...syncing, [modelId]: false };
  }

  async function applyRename(modelId) {
    syncing = { ...syncing, [modelId]: true };
    try {
      await api.applyRenameOnHost(selectedHost.id, modelId);
      await refreshHost();
    } catch (err) {
      error = err.message;
    }
    syncing = { ...syncing, [modelId]: false };
  }

  async function restoreToLibrary(item) {
    if (!item.host_relative_path) {
      error = 'Cannot restore: file path unknown for this orphaned model.';
      return;
    }
    syncing = { ...syncing, [item.model_id]: true };
    error = null;
    try {
      await api.importFromHost(selectedHost.id, {
        relative_path: item.host_relative_path,
        name: item.model_name,
        category: item.category || 'other',
      });
      await refreshHost();
    } catch (err) {
      error = err.message;
    }
    syncing = { ...syncing, [item.model_id]: false };
  }

  async function handleHostScan() {
    scanning = true;
    error = null;
    try {
      const result = await api.scanHost(selectedHost.id);
      scanResults = result;
      scanKey += 1;
    } catch (err) {
      error = err.message;
    }
    scanning = false;
  }

  async function linkModel(relativePath, libraryModelId) {
    linking = { ...linking, [relativePath]: true };
    error = null;
    try {
      await api.linkHostModel(selectedHost.id, relativePath, libraryModelId);
      linking = { ...linking, [relativePath]: false };
      return true;
    } catch (err) {
      error = err.message;
      linking = { ...linking, [relativePath]: false };
      return false;
    }
  }

  async function bulkLinkMatched() {
    if (!scanResults) return 0;
    const matched = scanResults.unmanaged.filter(u => u.match && u.match.confidence === 'high');
    if (matched.length === 0) return 0;
    error = null;
    linking = { ...linking, _bulk: true };
    try {
      const links = matched.map(u => ({
        relative_path: u.relative_path,
        library_model_id: u.match.library_model_id,
      }));
      await api.bulkLinkHostModels(selectedHost.id, links);
      linking = { ...linking, _bulk: false };
      return matched.length;
    } catch (err) {
      error = err.message;
      linking = { ...linking, _bulk: false };
      return 0;
    }
  }

  async function importModel(item, importName, importCategory) {
    linking = { ...linking, [item.relative_path]: true };
    error = null;
    try {
      await api.importFromHost(selectedHost.id, {
        relative_path: item.relative_path,
        name: importName,
        category: importCategory,
      });
      linking = { ...linking, [item.relative_path]: false };
      return true;
    } catch (err) {
      error = err.message;
      linking = { ...linking, [item.relative_path]: false };
      return false;
    }
  }

  function dismissScan() {
    scanResults = null;
    refreshHost();
  }

  async function ignoreFile(item) {
    error = null;
    try {
      await api.addIgnorePattern(selectedHost.id, item.relative_path);
      return true;
    } catch (err) {
      error = err.message;
      return false;
    }
  }

  async function deleteUnmanagedFile(item) {
    error = null;
    try {
      await api.deleteUnmanagedFile(selectedHost.id, item.relative_path);
      return true;
    } catch (err) {
      error = err.message;
      return false;
    }
  }

  async function openModelDetail(item) {
    if (item.status === 'orphaned') {
      error = 'This model no longer exists in the library.';
      return;
    }
    try {
      const model = await api.getModel(item.model_id);
      selectedModel = model;
      selectedHostItem = item;
    } catch {
      error = 'Could not load model details from the library.';
    }
  }

  async function loadIgnorePatterns() {
    if (!selectedHost) return;
    try {
      const result = await api.getIgnorePatterns(selectedHost.id);
      ignorePatterns = result.patterns || [];
    } catch (err) {
      error = err.message;
    }
  }

  async function toggleIgnoreList() {
    if (showIgnoreList) {
      showIgnoreList = false;
      refreshHost();
    } else {
      showIgnoreList = true;
      await loadIgnorePatterns();
    }
  }

  async function removeIgnorePattern(pattern) {
    try {
      await api.removeIgnorePattern(selectedHost.id, pattern);
      ignorePatterns = ignorePatterns.filter(p => p !== pattern);
    } catch (err) {
      error = err.message;
    }
  }

  function handleModelUpdated() {
    refreshHost();
  }

  async function exportProfile() {
    if (!selectedHost) return;
    try {
      const profile = await api.exportHostProfile(selectedHost.id);
      const now = new Date();
      const ts = now.getFullYear().toString()
        + String(now.getMonth() + 1).padStart(2, '0')
        + String(now.getDate()).padStart(2, '0')
        + String(now.getHours()).padStart(2, '0')
        + String(now.getMinutes()).padStart(2, '0')
        + String(now.getSeconds()).padStart(2, '0');
      const filename = `${selectedHost.id}_${ts}_curaitor_export.json`;
      const blob = new Blob([JSON.stringify(profile, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      a.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      error = err.message;
    }
  }

  function handleImportFile() {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.json';
    input.onchange = async (e) => {
      const file = e.target.files[0];
      if (!file) return;
      try {
        const text = await file.text();
        const profile = JSON.parse(text);
        if (!profile.curaitor_profile_version || !Array.isArray(profile.models)) {
          error = 'Invalid profile file';
          return;
        }
        const preview = await api.previewProfileImport(selectedHost.id, profile);
        importPreview = preview;
        importSelections = {};
        preview.items.forEach(item => {
          // Default-check only models that need syncing (not already synced, not missing)
          if (item.status === 'available') {
            importSelections[item.library_model_id] = true;
          }
        });
        importIgnorePatterns = (preview.ignore_patterns?.length || 0) > 0;
        showImportModal = true;
      } catch (err) {
        error = err.message || 'Failed to read profile file';
      }
    };
    input.click();
  }

  async function validateImport() {
    if (!importPreview || !selectedHost) return;
    validating = true;
    try {
      const modelIds = Object.entries(importSelections)
        .filter(([, checked]) => checked)
        .map(([id]) => id);
      if (modelIds.length === 0) {
        error = 'No models selected to validate';
        validating = false;
        return;
      }
      const result = await api.validateProfileImport(selectedHost.id, modelIds);
      validationResults = result;
    } catch (err) {
      error = err.message;
    } finally {
      validating = false;
    }
  }

  async function executeImport() {
    if (!selectedHost) return;
    importing = true;
    try {
      // Use validated ready/exists models, or fall back to selections
      let modelIds;
      if (validationResults) {
        modelIds = validationResults.results
          .filter(r => r.status === 'ready' || r.status === 'exists')
          .map(r => r.model_id);
      } else {
        modelIds = Object.entries(importSelections)
          .filter(([, checked]) => checked)
          .map(([id]) => id);
      }
      const patterns = importIgnorePatterns ? (importPreview?.ignore_patterns || []) : [];
      await api.importHostProfile(selectedHost.id, modelIds, patterns);
      showImportModal = false;
      importPreview = null;
      validationResults = null;
    } catch (err) {
      error = err.message;
    } finally {
      importing = false;
    }
  }

  const statusColors = {
    synced: 'bg-green-900/30 text-green-400 border-green-800',
    not_synced: 'bg-gray-700/50 text-gray-400 border-gray-600',
    outdated: 'bg-yellow-900/30 text-yellow-400 border-yellow-800',
    rename_pending: 'bg-blue-900/30 text-blue-400 border-blue-800',
    orphaned: 'bg-red-900/30 text-red-400 border-red-800',
  };
  const statusLabels = {
    synced: 'Synced',
    not_synced: 'Not synced',
    outdated: 'Out of sync',
    rename_pending: 'Rename pending',
    orphaned: 'Orphaned',
  };

  // Only show models that are actually on the host (not "not_synced")
  let hostModels = $derived(syncStatus.filter(s => s.status !== 'not_synced'));

  let filteredItems = $derived.by(() => {
    let result = hostModels;
    if (activeCategory) {
      result = result.filter((s) => s.category === activeCategory);
    }
    if (search) {
      const q = search.toLowerCase();
      result = result.filter(
        (s) => s.model_name.toLowerCase().includes(q) || (s.filename && s.filename.toLowerCase().includes(q))
      );
    }
    return result;
  });

  let categoryCountMap = $derived.by(() => {
    const map = {};
    for (const s of hostModels) {
      if (s.category) {
        map[s.category] = (map[s.category] || 0) + 1;
      }
    }
    return map;
  });

  let syncSummary = $derived.by(() => {
    const counts = { synced: 0, outdated: 0, rename_pending: 0, orphaned: 0 };
    for (const s of hostModels) {
      if (counts[s.status] !== undefined) counts[s.status]++;
    }
    return counts;
  });
</script>

<div>
  {#if error}
    <div class="bg-red-900/30 border border-red-700 rounded-md px-4 py-2 mb-4 text-red-300 text-sm">
      {error}
      <button class="ml-2 underline" onclick={() => error = null}>dismiss</button>
    </div>
  {/if}

  {#if !selectedHost}
    <!-- Host list -->
    <div class="flex items-center justify-between mb-4">
      <h2 class="text-lg font-semibold text-gray-200">Hosts</h2>
    </div>

    {#if loading}
      <div class="text-center py-20 text-gray-500">Loading...</div>
    {:else if hosts.length === 0}
      <div class="text-center py-20">
        <h3 class="text-xl font-medium text-gray-300 mb-2">No hosts found</h3>
        <p class="text-gray-500 max-w-md mx-auto">
          Mount host directories as Docker volumes under <code class="bg-gray-800 px-1 rounded">/hosts/</code> to manage them here.
        </p>
      </div>
    {:else}
      <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
        {#each hosts as host}
          {@const isHealthy = host.health?.status === 'healthy'}
          {@const isDegraded = host.health?.status === 'degraded'}
          {@const isOffline = host.health?.status === 'offline' || host.health?.status === 'error'}
          <button
            class="bg-gray-800 rounded-lg border border-gray-700 p-5 hover:border-green-600/50 transition-colors text-left w-full {isOffline ? 'opacity-60' : ''}"
            onclick={() => selectHost(host)}
            disabled={isOffline}
          >
            <div class="flex items-center justify-between mb-2">
              <h3 class="font-medium text-gray-100">{formatHostName(host.name)}</h3>
              <span class="text-xs px-2 py-0.5 rounded-full {isHealthy ? 'bg-green-900/40 text-green-400' : isDegraded ? 'bg-yellow-900/40 text-yellow-400' : 'bg-red-900/40 text-red-400'}">
                {isHealthy ? 'Healthy' : isDegraded ? 'Read-only' : 'Offline'}
              </span>
            </div>
            <p class="text-xs text-gray-500 font-mono mb-3">{host.path}</p>
            {#if isOffline || isDegraded}
              <p class="text-xs text-yellow-500 mb-2">{host.health?.message}</p>
            {/if}
            {#if host.model_count > 0}
              <p class="text-xs text-gray-400 mb-2">{host.model_count} model{host.model_count !== 1 ? 's' : ''} synced</p>
            {:else if !isOffline}
              <p class="text-xs text-gray-600 mb-2">No models synced</p>
            {/if}
            {#if host.disk_total}
              <div class="w-full bg-gray-700 rounded-full h-2 mb-1">
                <div
                  class="bg-jade h-2 rounded-full"
                  style="width: {usagePercent(host.disk_total, host.disk_free)}%"
                ></div>
              </div>
              <p class="text-xs text-gray-500">
                {formatSize(host.disk_free)} free of {formatSize(host.disk_total)}
              </p>
            {/if}
          </button>
        {/each}
      </div>
    {/if}
  {:else}
    <!-- Host detail - Library-style layout -->
    <div class="flex gap-6">
      <!-- Category sidebar -->
      <aside class="w-48 shrink-0">
        <button class="text-gray-400 hover:text-gray-200 text-sm mb-4 flex items-center gap-1" onclick={() => selectedHost = null}>
          &#x2190; All Hosts
        </button>

        <h3 class="text-xs uppercase tracking-wider text-gray-500 mb-2 font-semibold">Categories</h3>
        <button
          class="w-full text-left px-3 py-1.5 rounded text-sm transition-colors mb-1 {activeCategory === null ? 'bg-gray-700 text-white' : 'text-gray-400 hover:text-gray-200 hover:bg-gray-800'}"
          onclick={() => activeCategory = null}
        >
          All Models
          <span class="text-xs text-gray-500 ml-1">({hostModels.length})</span>
        </button>
        {#each categories as cat}
          {@const count = categoryCountMap[cat.id] || 0}
          {#if count > 0}
            <button
              class="w-full text-left px-3 py-1.5 rounded text-sm transition-colors mb-0.5 {activeCategory === cat.id ? 'bg-gray-700 text-white' : 'text-gray-400 hover:text-gray-200 hover:bg-gray-800'}"
              onclick={() => activeCategory = cat.id}
            >
              {cat.label}
              <span class="text-xs text-gray-500 ml-1">({count})</span>
            </button>
          {/if}
        {/each}

        <!-- Status -->
        <div class="mt-6 pt-4 border-t border-gray-700">
          <h3 class="text-xs uppercase tracking-wider text-gray-500 mb-2 font-semibold">Status</h3>
          <p class="text-sm text-gray-300 mb-2">{hostModels.length} model{hostModels.length !== 1 ? 's' : ''}</p>
          <div class="space-y-1.5 text-xs">
            {#if syncSummary.synced > 0}
              <div class="flex items-center gap-2">
                <span class="w-2 h-2 rounded-full bg-green-400 shrink-0"></span>
                <span class="text-gray-300">{syncSummary.synced} synced</span>
              </div>
            {/if}
            {#if syncSummary.outdated > 0}
              <div class="flex items-center gap-2">
                <span class="w-2 h-2 rounded-full bg-yellow-400 shrink-0"></span>
                <span class="text-gray-300">{syncSummary.outdated} out of sync</span>
              </div>
            {/if}
            {#if syncSummary.rename_pending > 0}
              <div class="flex items-center gap-2">
                <span class="w-2 h-2 rounded-full bg-blue-400 shrink-0"></span>
                <span class="text-gray-300">{syncSummary.rename_pending} rename pending</span>
              </div>
            {/if}
            {#if syncSummary.orphaned > 0}
              <div class="flex items-center gap-2">
                <span class="w-2 h-2 rounded-full bg-red-400 shrink-0"></span>
                <span class="text-gray-300">{syncSummary.orphaned} orphaned</span>
              </div>
            {/if}
            {#if ignorePatterns.length > 0}
              <button
                class="flex items-center gap-2 w-full text-left group"
                onclick={toggleIgnoreList}
              >
                <span class="w-2 h-2 rounded-full bg-gray-500 shrink-0"></span>
                <span class="text-gray-400 group-hover:text-gray-200 underline decoration-gray-600 group-hover:decoration-gray-400 transition-colors">{ignorePatterns.length} ignored</span>
              </button>
            {/if}
          </div>
        </div>

        <!-- Disk usage -->
        {#if selectedHost.disk_total}
          <div class="mt-4 pt-4 border-t border-gray-700">
            <h3 class="text-xs uppercase tracking-wider text-gray-500 mb-2 font-semibold">Disk Usage</h3>
            <div class="w-full bg-gray-700 rounded-full h-2 mb-1">
              <div
                class="bg-jade h-2 rounded-full"
                style="width: {usagePercent(selectedHost.disk_total, selectedHost.disk_free)}%"
              ></div>
            </div>
            <p class="text-xs text-gray-500">{formatSize(selectedHost.disk_free)} free</p>
          </div>
        {/if}
      </aside>

      <!-- Main content -->
      <div class="flex-1 min-w-0">
        {#key selectedHost.id}
          <HostLayout hostId={selectedHost.id} {categories} onSaved={refreshHost} />
        {/key}
        <!-- Controls bar -->
        <div class="flex items-center justify-between mb-4">
          <div class="flex items-center gap-3">
            <h2 class="text-lg font-semibold text-gray-200">{formatHostName(selectedHost.name)}</h2>
            <span class="text-xs px-2 py-0.5 rounded-full bg-gray-700 text-gray-400">
              {hostModels.length} model{hostModels.length !== 1 ? 's' : ''} on host
            </span>
            <button
              class="px-3 py-1.5 text-sm rounded-md bg-yellow-600 hover:bg-yellow-500 text-white disabled:opacity-50"
              onclick={handleHostScan}
              disabled={scanning}
            >
              {scanning ? 'Scanning...' : 'Scan Host'}
            </button>
            <button
              class="px-3 py-1.5 text-sm rounded-md bg-gray-600 hover:bg-gray-500 text-gray-200"
              onclick={exportProfile}
              title="Export host profile"
            >Export</button>
            <button
              class="px-3 py-1.5 text-sm rounded-md bg-gray-600 hover:bg-gray-500 text-gray-200"
              onclick={handleImportFile}
              title="Import host profile"
            >Import</button>
          </div>
          <div class="flex items-center gap-2">
            <div class="relative">
              <input
                type="text"
                bind:value={search}
                placeholder="Search models..."
                class="bg-gray-800 border border-gray-600 rounded-md px-3 py-1.5 text-sm text-gray-200 placeholder-gray-500 focus:outline-none focus:border-green-500 w-56 pr-7"
              />
              {#if search}
                <button
                  class="absolute right-2 top-1/2 -translate-y-1/2 text-gray-500 hover:text-gray-300 text-xs"
                  onclick={() => search = ''}
                >&#x2715;</button>
              {/if}
            </div>
          </div>
        </div>

        <!-- Ignore list (replaces main content when open) -->
        {#if showIgnoreList}
          <div class="bg-gray-800 border border-gray-700 rounded-lg mb-4">
            <div class="px-4 py-3 border-b border-gray-700 flex items-center justify-between">
              <span class="text-sm font-medium text-gray-200">{ignorePatterns.length} ignored pattern{ignorePatterns.length !== 1 ? 's' : ''}</span>
              <button class="text-gray-400 hover:text-gray-200 text-sm" onclick={() => toggleIgnoreList()}>&#x2715;</button>
            </div>
            {#if ignorePatterns.length === 0}
              <div class="px-4 py-3 text-sm text-gray-500">No ignored patterns configured for this host.</div>
            {:else}
              <div class="divide-y divide-gray-700 max-h-[60vh] overflow-y-auto">
                {#each ignorePatterns as pattern}
                  <div class="px-4 py-2.5 flex items-center gap-3">
                    <div class="flex-1 min-w-0">
                      <p class="text-sm text-gray-300 truncate">
                        {pattern.replace(/.*\//, '').replace(/\.[^.]+$/, '').replace(/[_-]/g, ' ')}
                      </p>
                      <p class="text-xs text-gray-500 font-mono truncate">{pattern}</p>
                    </div>
                    <button
                      class="px-3 py-1 text-xs rounded bg-gray-700 hover:bg-gray-600 text-gray-400 hover:text-gray-200 shrink-0"
                      onclick={() => removeIgnorePattern(pattern)}
                      title="Unignore — file will appear in future scans"
                    >Unignore</button>
                  </div>
                {/each}
              </div>
            {/if}
          </div>
        {:else}

        <!-- Host scan results -->
        {#if scanResults && scanResults.count > 0}
          {#key scanKey}
            <HostScanResults
              results={scanResults}
              {categories}
              {linking}
              onLink={linkModel}
              onBulkLink={bulkLinkMatched}
              onImport={importModel}
              onIgnore={ignoreFile}
              onDelete={deleteUnmanagedFile}
              onDismiss={dismissScan}
            />
          {/key}
        {:else if scanResults && scanResults.count === 0}
          <div class="bg-gray-800 border border-gray-700 rounded-md px-4 py-3 mb-4 text-gray-400 text-sm">
            No unmanaged models found. All model files on this host are already managed.
            {#if scanResults.already_managed > 0}
              ({scanResults.already_managed} managed files detected)
            {/if}
            <button class="ml-2 underline text-gray-500" onclick={dismissScan}>dismiss</button>
          </div>
        {/if}

        {#if !(scanResults && scanResults.count > 0)}
        {#if loading}
          <div class="text-center py-10 text-gray-500">Loading...</div>
        {:else if filteredItems.length > 0}
          <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-4">
            {#each filteredItems as item (item.model_id)}
              <div class="relative bg-gray-800 rounded-lg border border-gray-700 overflow-hidden">
                <ModelCard
                  hostMode={true}
                  model={{
                    id: item.model_id,
                    name: item.model_name,
                    filename: item.filename,
                    category: item.category || 'other',
                    size: item.size,
                    thumbnail: item.thumbnail || null,
                    thumbnail_video: item.thumbnail_video || null,
                    hash: item.hash || null,
                    base_model: item.base_model || null,
                  }}
                  {formatSize}
                  onSelect={() => openModelDetail(item)}
                />
                <!-- Status overlay -->
                <div class="absolute top-2 right-2 flex items-center gap-1">
                  <span class="text-xs px-2 py-0.5 rounded border backdrop-blur-sm {statusColors[item.status] || 'bg-gray-700 text-gray-400 border-gray-600'}">
                    {statusLabels[item.status] || item.status}
                  </span>
                </div>
                <!-- Action bar -->
                <div class="bg-gray-900/90 backdrop-blur-sm px-3 py-2 flex items-center justify-between border-t border-gray-700">
                  {#if item.status === 'rename_pending'}
                    <span class="text-xs text-blue-400 truncate mr-2">Host: {item.host_filename}</span>
                    <button
                      class="px-2 py-1 text-xs rounded bg-blue-700 hover:bg-blue-600 text-white disabled:opacity-50 shrink-0"
                      onclick={() => applyRename(item.model_id)}
                      disabled={syncing[item.model_id]}
                    >
                      Apply Rename
                    </button>
                  {:else if item.status === 'outdated'}
                    <span class="text-xs text-yellow-500">Hash mismatch</span>
                    <button
                      class="px-2 py-1 text-xs rounded bg-yellow-700 hover:bg-yellow-600 text-white disabled:opacity-50 shrink-0"
                      onclick={() => syncModel(item.model_id)}
                      disabled={syncing[item.model_id]}
                    >
                      {syncing[item.model_id] ? 'Syncing...' : 'Re-sync'}
                    </button>
                  {:else if item.status === 'orphaned'}
                    <span class="text-xs text-red-400 truncate mr-2">Not in library</span>
                    <div class="flex gap-1">
                      {#if confirmRemove === item.model_id}
                        <button class="px-2 py-1 text-xs rounded bg-red-700 text-white" onclick={() => { confirmRemove = null; removeModel(item.model_id); }}>Confirm</button>
                        <button class="px-2 py-1 text-xs rounded bg-gray-700 text-gray-300" onclick={() => confirmRemove = null}>Cancel</button>
                      {:else}
                        <button
                          class="px-2 py-1 text-xs rounded bg-jade hover:bg-jade-hover text-ink disabled:opacity-50 shrink-0"
                          onclick={() => restoreToLibrary(item)}
                          disabled={syncing[item.model_id]}
                        >
                          {syncing[item.model_id] ? 'Restoring...' : 'Restore'}
                        </button>
                        <button
                          class="px-2 py-1 text-xs rounded bg-gray-700 hover:bg-red-800 text-gray-400 hover:text-red-300 disabled:opacity-50 shrink-0"
                          onclick={() => confirmRemove = item.model_id}
                          disabled={syncing[item.model_id]}
                        >
                          Remove
                        </button>
                      {/if}
                    </div>
                  {:else if item.status === 'synced'}
                    <span class="text-xs text-gray-500">{item.synced_at ? new Date(item.synced_at).toLocaleDateString() : ''}</span>
                    {#if confirmRemove === item.model_id}
                      <div class="flex gap-1">
                        <button class="px-2 py-1 text-xs rounded bg-red-700 text-white" onclick={() => { confirmRemove = null; removeModel(item.model_id); }}>Confirm</button>
                        <button class="px-2 py-1 text-xs rounded bg-gray-700 text-gray-300" onclick={() => confirmRemove = null}>Cancel</button>
                      </div>
                    {:else}
                      <button
                        class="px-2 py-1 text-xs rounded bg-gray-700 hover:bg-red-800 text-gray-400 hover:text-red-300 disabled:opacity-50 shrink-0"
                        onclick={() => confirmRemove = item.model_id}
                        disabled={syncing[item.model_id]}
                      >
                        Remove
                      </button>
                    {/if}
                  {/if}
                </div>
              </div>
            {/each}
          </div>
        {:else}
          <div class="text-center py-20">
            <h3 class="text-xl font-medium text-gray-300 mb-2">No models on this host</h3>
            <p class="text-gray-500 max-w-md mx-auto">
              {#if search || activeCategory}
                No models match your current filters.
              {:else}
                Sync models from the Library to add them to this host. Open a model in the Library and use the Hosts section to sync.
              {/if}
            </p>
          </div>
        {/if}
        {/if}
        {/if}
      </div>
    </div>
  {/if}
</div>

{#if selectedModel}
  <ModelDetail
    model={selectedModel}
    {categories}
    {formatSize}
    onClose={() => { selectedModel = null; selectedHostItem = null; }}
    onUpdated={handleModelUpdated}
    onDelete={() => { selectedModel = null; selectedHostItem = null; refreshHost(); }}
    onSelectModel={(id) => { api.getModel(id).then(m => { selectedModel = m; selectedHostItem = syncStatus.find(s => s.model_id === id) || selectedHostItem; }).catch(() => { error = 'Could not load model details.'; }); }}
    onViewInLibrary={(modelId) => {
      selectedModel = null;
      selectedHostItem = null;
      onBack();
      window.dispatchEvent(new CustomEvent('curaitor:select-library-model', { detail: modelId }));
    }}
    hostContext={selectedHostItem ? {
      host_id: selectedHost.id,
      host_name: selectedHost.name,
      status: selectedHostItem.status,
      synced_at: selectedHostItem.synced_at,
      host_filename: selectedHostItem.host_filename,
      host_relative_path: selectedHostItem.host_relative_path,
      onRemove: async () => {
        await removeModel(selectedHostItem.model_id);
        selectedModel = null;
        selectedHostItem = null;
      },
      onApplyRename: async () => {
        await applyRename(selectedHostItem.model_id);
        selectedModel = null;
        selectedHostItem = null;
      },
      onResync: async () => {
        await syncModel(selectedHostItem.model_id);
        selectedModel = null;
        selectedHostItem = null;
      },
    } : undefined}
  />
{/if}

{#if showImportModal && importPreview}
  <!-- svelte-ignore a11y_no_static_element_interactions -->
  <div class="fixed inset-0 bg-black/70 z-50 flex items-center justify-center p-4" onclick={(e) => { if (e.target === e.currentTarget) { showImportModal = false; validationResults = null; } }}>
    <div class="bg-gray-800 rounded-lg border border-gray-700 max-w-2xl w-full max-h-[80vh] flex flex-col">
      <div class="p-4 border-b border-gray-700">
        <h3 class="text-lg font-semibold text-gray-200">
          {validationResults ? 'Validation Results' : 'Import Host Profile'}
        </h3>
        <p class="text-sm text-gray-400 mt-1">
          {#if importPreview.profile_host_id && importPreview.profile_host_id !== selectedHost?.id}
            From: <span class="text-gray-300">{importPreview.profile_host_id}</span> &rarr;
          {/if}
          {importPreview.exported_at ? new Date(importPreview.exported_at).toLocaleString() : ''}
        </p>
        {#if validationResults}
          <div class="flex gap-4 mt-2 text-xs">
            {#if validationResults.summary.ready > 0}
              <span class="text-green-400">✓ {validationResults.summary.ready} ready</span>
            {/if}
            {#if validationResults.summary.exists > 0}
              <span class="text-yellow-400">⚠ {validationResults.summary.exists} already exist</span>
            {/if}
            {#if validationResults.summary.error > 0}
              <span class="text-red-400">✗ {validationResults.summary.error} errors</span>
            {/if}
          </div>
        {:else}
          <div class="flex gap-4 mt-2 text-xs">
            {#if importPreview.available_count > 0}
              <span class="text-yellow-400">{importPreview.available_count} needs sync</span>
            {/if}
            {#if importPreview.synced_count > 0}
              <span class="text-green-400">{importPreview.synced_count} already synced</span>
            {/if}
            {#if importPreview.missing_count > 0}
              <span class="text-red-400">{importPreview.missing_count} missing from library</span>
            {/if}
            {#if importPreview.ignore_patterns?.length > 0}
              <span class="text-gray-400">{importPreview.ignore_patterns.length} ignore pattern{importPreview.ignore_patterns.length !== 1 ? 's' : ''}</span>
            {/if}
          </div>
        {/if}
      </div>

      <div class="flex-1 overflow-y-auto p-4 space-y-1">
        {#if validationResults}
          <!-- Validation results view -->
          {#each validationResults.results as item}
            <div class="flex items-center gap-3 px-3 py-2 rounded-md {item.status === 'error' ? 'bg-red-900/20' : item.status === 'exists' ? 'bg-yellow-900/20' : 'bg-green-900/20'}">
              <span class="shrink-0 text-sm">
                {#if item.status === 'ready'}
                  <span class="text-green-400">✓</span>
                {:else if item.status === 'exists'}
                  <span class="text-yellow-400">⚠</span>
                {:else}
                  <span class="text-red-400">✗</span>
                {/if}
              </span>
              <div class="flex-1 min-w-0">
                <p class="text-sm text-gray-200 truncate">{item.name}</p>
                {#if item.dest_path}
                  <p class="text-xs text-gray-500 truncate">{item.dest_path}</p>
                {/if}
              </div>
              {#if item.status === 'ready'}
                <span class="text-xs text-green-400 shrink-0">Ready{item.size ? ` (${formatSize(item.size)})` : ''}</span>
              {:else if item.status === 'exists'}
                <span class="text-xs text-yellow-400 shrink-0">Will overwrite{item.size ? ` (${formatSize(item.size)})` : ''}</span>
              {:else}
                <span class="text-xs text-red-400 shrink-0">{item.error}</span>
              {/if}
            </div>
          {/each}
        {:else}
          <!-- Preview selection view -->
          {#each importPreview.items as item}
            <label class="flex items-center gap-3 px-3 py-2 rounded-md {item.status === 'missing' ? 'opacity-50' : 'hover:bg-gray-700/50 cursor-pointer'}">
              <input
                type="checkbox"
                bind:checked={importSelections[item.library_model_id]}
                disabled={item.status === 'missing'}
                class="rounded border-gray-600 bg-gray-900 text-green-500 focus:ring-green-500 focus:ring-offset-0 shrink-0"
              />
              <div class="flex-1 min-w-0">
                <p class="text-sm text-gray-200 truncate">{item.current_name || item.profile_name}</p>
                <p class="text-xs text-gray-500 truncate">{item.profile_path}</p>
              </div>
              {#if item.status === 'missing'}
                <span class="text-xs text-red-400 shrink-0">Missing from library</span>
              {:else if item.status === 'synced'}
                <span class="text-xs text-green-400 shrink-0">Already synced</span>
              {:else}
                <span class="text-xs text-yellow-400 shrink-0">Needs sync{item.size ? ` (${formatSize(item.size)})` : ''}</span>
              {/if}
            </label>
          {/each}
        {/if}

        {#if !validationResults && importPreview.ignore_patterns?.length > 0}
          <div class="border-t border-gray-700 mt-3 pt-3">
            <label class="flex items-center gap-3 px-3 py-2 rounded-md hover:bg-gray-700/50 cursor-pointer">
              <input
                type="checkbox"
                bind:checked={importIgnorePatterns}
                class="rounded border-gray-600 bg-gray-900 text-green-500 focus:ring-green-500 focus:ring-offset-0 shrink-0"
              />
              <div>
                <p class="text-sm text-gray-200">Restore ignore patterns</p>
                <p class="text-xs text-gray-500">{importPreview.ignore_patterns.join(', ')}</p>
              </div>
            </label>
          </div>
        {/if}
      </div>

      <div class="p-4 border-t border-gray-700 flex items-center justify-between">
        {#if !validationResults}
          <div class="flex gap-2">
            <button
              class="text-xs text-gray-400 hover:text-gray-200"
              onclick={() => {
                const selectable = importPreview.items.filter(i => i.status !== 'missing');
                const allChecked = selectable.every(i => importSelections[i.library_model_id]);
                selectable.forEach(i => { importSelections[i.library_model_id] = !allChecked; });
              }}
            >{importPreview.items.filter(i => i.status !== 'missing').every(i => importSelections[i.library_model_id]) ? 'Deselect all' : 'Select all'}</button>
          </div>
        {:else}
          <button
            class="text-xs text-gray-400 hover:text-gray-200"
            onclick={() => { validationResults = null; }}
          >← Back to selection</button>
        {/if}
        <div class="flex gap-2">
          <button
            class="px-4 py-2 text-sm rounded-md bg-gray-700 hover:bg-gray-600 text-gray-300"
            onclick={() => { showImportModal = false; validationResults = null; }}
          >Cancel</button>
          {#if validationResults}
            {@const importableCount = validationResults.results.filter(r => r.status === 'ready' || r.status === 'exists').length}
            <button
              class="px-4 py-2 text-sm rounded-md bg-jade hover:bg-jade-hover text-ink disabled:opacity-50"
              onclick={executeImport}
              disabled={importing || importableCount === 0}
            >
              {importing ? 'Importing...' : `Import ${importableCount} models`}
            </button>
          {:else}
            <button
              class="px-4 py-2 text-sm rounded-md bg-blue-600 hover:bg-blue-500 text-white disabled:opacity-50"
              onclick={validateImport}
              disabled={validating || Object.values(importSelections).filter(Boolean).length === 0}
            >
              {validating ? 'Validating...' : `Validate ${Object.values(importSelections).filter(Boolean).length} models`}
            </button>
          {/if}
        </div>
      </div>
    </div>
  </div>
{/if}

{#if showResultsModal && taskResults}
  <!-- svelte-ignore a11y_no_static_element_interactions -->
  <div class="fixed inset-0 bg-black/70 z-50 flex items-center justify-center p-4" onclick={(e) => { if (e.target === e.currentTarget) { showResultsModal = false; taskResults = null; } }}>
    <div class="bg-gray-800 rounded-lg border border-gray-700 max-w-2xl w-full max-h-[80vh] flex flex-col">
      <div class="p-4 border-b border-gray-700">
        <h3 class="text-lg font-semibold text-gray-200">Sync Results</h3>
        <div class="flex gap-4 mt-2 text-xs">
          {#if taskResults.succeeded?.length > 0}
            <span class="text-green-400">✓ {taskResults.succeeded.length} synced</span>
          {/if}
          {#if taskResults.failed?.length > 0}
            <span class="text-red-400">✗ {taskResults.failed.length} failed</span>
          {/if}
        </div>
      </div>

      <div class="flex-1 overflow-y-auto p-4 space-y-1">
        {#if taskResults.failed?.length > 0}
          {@const grouped = Object.entries(taskResults.failed.reduce((acc, f) => {
            const key = f.error || 'Unknown error';
            if (!acc[key]) acc[key] = [];
            acc[key].push(f);
            return acc;
          }, {}))}
          {#if grouped.length === 1 && taskResults.failed.length > 3}
            <!-- All failures share same error — show grouped -->
            <div class="bg-red-900/20 rounded-md px-3 py-2">
              <p class="text-sm text-red-400 font-medium">{taskResults.failed.length} models failed: {grouped[0][0]}</p>
              <p class="text-xs text-gray-500 mt-1">{taskResults.failed.map(f => f.name).join(', ')}</p>
            </div>
          {:else}
            <!-- Show individual failures -->
            {#each taskResults.failed as item}
              <div class="flex items-center gap-3 px-3 py-2 rounded-md bg-red-900/20">
                <span class="text-red-400 text-sm shrink-0">✗</span>
                <div class="flex-1 min-w-0">
                  <p class="text-sm text-gray-200 truncate">{item.name}</p>
                </div>
                <span class="text-xs text-red-400 shrink-0">{item.error}</span>
              </div>
            {/each}
          {/if}
        {/if}

        {#if taskResults.succeeded?.length > 0}
          {#if taskResults.failed?.length > 0}
            <div class="border-t border-gray-700 my-2"></div>
          {/if}
          {#each taskResults.succeeded as item}
            <div class="flex items-center gap-3 px-3 py-2 rounded-md bg-green-900/20">
              <span class="text-green-400 text-sm shrink-0">✓</span>
              <div class="flex-1 min-w-0">
                <p class="text-sm text-gray-200 truncate">{item.name}</p>
              </div>
              <span class="text-xs text-green-400 shrink-0">Synced</span>
            </div>
          {/each}
        {/if}
      </div>

      <div class="p-4 border-t border-gray-700 flex justify-end">
        <button
          class="px-4 py-2 text-sm rounded-md bg-gray-700 hover:bg-gray-600 text-gray-300"
          onclick={() => { showResultsModal = false; taskResults = null; }}
        >Close</button>
      </div>
    </div>
  </div>
{/if}

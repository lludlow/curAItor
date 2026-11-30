<script>
  import ToastContainer from './ToastContainer.svelte';
  import logoUrl from '../assets/curaitor-logo.png';

  let { children: content, currentPage, navigate } = $props();
</script>

<div class="min-h-screen bg-ink text-parchment">
  <!-- Header -->
  <header class="bg-evergreen border-b border-gray-700 px-6 py-3 flex items-center justify-between">
    <button class="flex items-center gap-3 hover:opacity-80 transition-opacity" onclick={() => navigate('library')}>
      <img src={logoUrl} alt="" class="h-10 w-10" />
      <h1 class="font-serif text-2xl font-semibold tracking-tight text-parchment">cur<span class="text-brass">AI</span>tor</h1>
    </button>
    <nav class="flex items-center gap-4">
      <button
        class="px-3 py-1.5 text-sm border-b-2 transition-colors {currentPage === 'library' ? 'border-brass text-parchment' : 'border-transparent text-sage hover:text-parchment'}"
        onclick={() => navigate('library')}
      >
        Library
      </button>
      <button
        class="px-3 py-1.5 text-sm border-b-2 transition-colors {currentPage === 'hosts' ? 'border-brass text-parchment' : 'border-transparent text-sage hover:text-parchment'}"
        onclick={() => navigate('hosts')}
      >
        Hosts
      </button>
      <button
        class="px-3 py-1.5 text-sm border-b-2 transition-colors {currentPage === 'bookmarks' ? 'border-brass text-parchment' : 'border-transparent text-sage hover:text-parchment'}"
        onclick={() => navigate('bookmarks')}
      >
        Bookmarks
      </button>
      <div class="w-px h-6 bg-gray-600"></div>
      <button
        class="p-1.5 rounded-md transition-colors {currentPage === 'settings' ? 'text-brass' : 'text-sage hover:text-parchment'}"
        title="Settings"
        aria-label="Settings"
        onclick={() => navigate('settings')}
      >
        <svg xmlns="http://www.w3.org/2000/svg" class="w-5 h-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
          <path stroke-linecap="round" stroke-linejoin="round" d="M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 002.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 001.066 2.573c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 00-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 00-2.573 1.066c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 00-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 00-1.066-2.573c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 001.066-2.573c-.94-1.543.826-3.31 2.37-2.37.996.608 2.296.07 2.572-1.065z" />
          <path stroke-linecap="round" stroke-linejoin="round" d="M15 12a3 3 0 11-6 0 3 3 0 016 0z" />
        </svg>
      </button>
    </nav>
  </header>

  <!-- Main content -->
  <main class="p-6">
    {@render content()}
  </main>

  <ToastContainer />
</div>

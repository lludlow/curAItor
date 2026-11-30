<script>
  import { renderDescription } from '../lib/description.js';
  let { content } = $props();
  let html = $derived(renderDescription(content));
</script>

<div class="description text-sm text-gray-300">{@html html}</div>

<style>
  .description { overflow-wrap: anywhere; line-height: 1.6; }
  .description :global(p), .description :global(ul), .description :global(ol),
  .description :global(pre), .description :global(blockquote), .description :global(table) { margin: 0.75rem 0; }
  .description :global(h1), .description :global(h2), .description :global(h3),
  .description :global(h4), .description :global(h5), .description :global(h6) { font-size: 1rem; font-weight: 600; color: #e5e7eb; margin: 1.5rem 0 0.5rem; }
  .description :global(:first-child) { margin-top: 0; }
  .description :global(ul) { list-style: disc; padding-left: 1.5rem; }
  .description :global(ol) { list-style: decimal; padding-left: 1.5rem; }
  .description :global(li) { margin: 0.25rem 0; }
  .description :global(a) { color: #4ade80; text-decoration: underline; text-underline-offset: 2px; }
  .description :global(pre) { overflow-x: auto; padding: 0.75rem; background: #111827; border-radius: 0.25rem; }
  .description :global(code) { font-size: 0.875rem; }
  .description :global(blockquote) { border-left: 2px solid #4b5563; padding-left: 1rem; color: #9ca3af; }
  .description :global(table) { display: block; overflow-x: auto; }
  .description :global(td), .description :global(th) { padding: 0.5rem 0.75rem; text-align: left; }
</style>

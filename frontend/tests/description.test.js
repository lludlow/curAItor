import test from 'node:test';
import assert from 'node:assert/strict';
import { renderDescription } from '../src/lib/description.js';

test('renders readable headings, lists, paragraphs, and code', () => {
  const html = renderDescription('## Activation\n\nUse **exact trigger**.\n\n- First step\n- Second step\n\n`code`');
  assert.match(html, /<h2>Activation<\/h2>/);
  assert.match(html, /<strong>exact trigger<\/strong>/);
  assert.match(html, /<li>First step<\/li>/);
  assert.match(html, /<code>code<\/code>/);
});

test('escapes publisher HTML and rejects script links', () => {
  const html = renderDescription('<script>alert(1)</script>\n<img src=x onerror=alert(1)>\n[click](javascript:alert(1))');
  assert.doesNotMatch(html, /<script|<img|href="javascript:/);
  assert.match(html, /&lt;script&gt;/);
});

test('external links are isolated from the application window', () => {
  const html = renderDescription('[Guide](https://example.com/guide)');
  assert.match(html, /href="https:\/\/example.com\/guide"/);
  assert.match(html, /target="_blank"/);
  assert.match(html, /rel="noopener noreferrer"/);
});

test('description images cannot fetch remote content', () => {
  const html = renderDescription('![Example](https://example.com/tracker.png)');
  assert.doesNotMatch(html, /<img|src=/);
  assert.match(html, /Example/);
});

test('literal activation syntax survives Markdown rendering', () => {
  const html = renderDescription('- \\<lora:my\\_model:1\\>\n- a\\_b');
  assert.match(html, /&lt;lora:my_model:1&gt;/);
  assert.match(html, /a_b/);
});

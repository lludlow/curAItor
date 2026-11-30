import test from 'node:test';
import assert from 'node:assert/strict';
import { isVideoUrl } from '../src/lib/utils.js';

test('published video type wins over the URL', () => {
  assert.equal(isVideoUrl('https://image.civitai.com/a/b/original=true/1.jpeg', 'video'), true);
});

test('mp4 and webm URLs are videos, ignoring query and fragment', () => {
  assert.equal(isVideoUrl('https://image.civitai.com/a/b/original=true/150302144.mp4'), true);
  assert.equal(isVideoUrl('https://example.com/clip.WEBM?x=1#t=2'), true);
});

test('images and blanks are not videos', () => {
  assert.equal(isVideoUrl('https://image.civitai.com/a/b/width=450/1.jpeg'), false);
  assert.equal(isVideoUrl('https://example.com/mp4/preview.png'), false);
  assert.equal(isVideoUrl(''), false);
  assert.equal(isVideoUrl(null, 'image'), false);
});

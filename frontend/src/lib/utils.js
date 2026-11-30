/**
 * Shared utility functions for curAItor frontend.
 */

/**
 * Format byte sizes into human-readable strings.
 */
export function formatSize(bytes) {
  if (bytes == null || bytes < 0) return '-';
  if (bytes === 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  let size = bytes;
  while (size >= 1024 && i < units.length - 1) { size /= 1024; i++; }
  return `${size.toFixed(1)} ${units[i]}`;
}

/**
 * Validate that a URL uses a safe protocol (http/https only).
 */
export function isSafeUrl(url) {
  if (!url || typeof url !== 'string') return false;
  return /^https?:\/\//i.test(url);
}

/**
 * Format a host directory name for display.
 * Underscores become spaces, each word and segment after hyphens is capitalized.
 * e.g. "serv_ai" → "Serv AI", "serv-ai" → "Serv-Ai", "servai" → "Servai"
 */
export function formatHostName(id) {
  if (!id) return '';
  return id
    .replace(/_/g, ' ')
    .replace(/(^|[ -])\w/g, c => c.toUpperCase());
}


/** File type for badges and filters: a package reports its variants' file format. */
export function modelFileType(model) {
  if (model?.kind === 'package') {
    const formats = new Set((model.package?.variants || []).map((v) => v.format?.file_format).filter(Boolean));
    return formats.size === 1 ? [...formats][0] : 'package';
  }
  return (model?.filename || '').split('.').pop()?.toLowerCase() || '';
}

/**
 * Whether a preview is a video: its published media type, or an mp4/webm URL.
 */
export function isVideoUrl(url, type = null) {
  if (type === 'video') return true;
  if (!url || typeof url !== 'string') return false;
  return /\.(mp4|webm)$/i.test(url.split(/[?#]/)[0]);
}

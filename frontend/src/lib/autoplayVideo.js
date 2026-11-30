/**
 * Svelte action for looping card clips: the clip loads the first time it scrolls
 * into view, then plays while visible and pauses offscreen, so a grid of video
 * LoRAs never decodes clips nobody can see.
 *
 * Usage: <video use:autoplayVideo={src} muted loop playsinline poster={...}></video>
 */
export function autoplayVideo(video, src) {
  let current = src;
  let loaded = false;
  video.muted = true; // required for autoplay; set as a property, not only an attribute

  const load = () => {
    if (!loaded && current) {
      video.src = current;
      loaded = true;
    }
  };
  const play = () => video.play().catch(() => {});

  if (typeof IntersectionObserver === 'undefined') {
    load();
    play();
    return { update(next) { current = next; loaded = false; load(); play(); } };
  }

  let visible = false;
  const observer = new IntersectionObserver((entries) => {
    visible = entries.some((entry) => entry.isIntersecting);
    if (visible) {
      load();
      play();
    } else {
      video.pause();
    }
  }, { rootMargin: '200px' });
  observer.observe(video);

  return {
    update(next) {
      if (next === current) return;
      current = next;
      loaded = false;
      if (visible) {
        load();
        play();
      }
    },
    destroy() {
      observer.disconnect();
    },
  };
}

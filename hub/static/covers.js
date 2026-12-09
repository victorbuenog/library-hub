// Only opaque same-origin handles; never contact a third party from the browser.
(() => {
  const images = document.querySelectorAll('img[data-cover-url]');
  const unresolved = new Set(images);
  const objectUrls = new Set();
  let closed = false, generation = 0, active = 0, observer;
  const waiting = [], queued = new Set();
  const current = token => !closed && token === generation;
  const revoke = url => { if (objectUrls.delete(url)) URL.revokeObjectURL(url); };
  window.addEventListener('pagehide', () => {
    closed = true;
    generation++;
    observer?.disconnect?.();
    waiting.length = 0;
    queued.clear();
    active = 0;
    for (const url of objectUrls) revoke(url);
  });
  const setLoaded = (img, loaded) => {
    img.classList.toggle('cover-loaded', loaded);
    const art = img.closest('.media-art');
    if (art) art.classList.toggle('cover-loaded', loaded);
  };
  images.forEach(img => {
    img.addEventListener('load', () => setLoaded(img, img.naturalWidth > 0));
    img.addEventListener('error', () => setLoaded(img, false));
  });
  const load = async (img, token) => {
    const url = img.dataset.coverUrl;
    if (!/^\/covers\/[A-Za-z0-9_-]{32}$/.test(url)) { unresolved.delete(img); return; }
    let delay = 1000;
    for (let attempt = 0; attempt < 28 && current(token); attempt++) {
      try {
        const response = await fetch(url, {credentials: 'same-origin', cache: 'no-store'});
        if (!current(token)) return;
        if (response.status === 200) {
          const blob = await response.blob();
          if (!current(token)) return;
          if (blob.type !== 'image/jpeg') { unresolved.delete(img); return; }
          const digest = response.headers.get('x-cover-digest');
          const csrf = document.querySelector('input[name="csrf_token"]')?.value;
          const objectUrl = URL.createObjectURL(blob);
          objectUrls.add(objectUrl);
          img.addEventListener('load', () => {
            revoke(objectUrl);
            if (current(token)) unresolved.delete(img);
          }, {once: true});
          img.addEventListener('error', () => {
            revoke(objectUrl);
            if (!current(token)) return;
            unresolved.delete(img);
            // Report once; never retry a broken image in a tight fetch loop.
            if (csrf && /^[0-9a-f]{64}$/.test(digest || '')) {
              (async () => {
                for (let retry = 0; retry < 3 && current(token); retry++) {
                  try {
                    const result = await fetch(url + '/decode-error', {
                      method: 'POST', credentials: 'same-origin', cache: 'no-store',
                      headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                      body: new URLSearchParams({csrf_token: csrf, digest})
                    });
                    if (!current(token)) return;
                    if (result.status !== 503 && result.status !== 429) return;
                  } catch (_) { if (!current(token)) return; }
                  if (retry < 2 && current(token)) {
                    await new Promise(resolve => setTimeout(resolve, 1000 * (retry + 1)));
                    if (!current(token)) return;
                  }
                }
              })();
            }
          }, {once: true});
          img.src = objectUrl;
          return;
        }
        if (response.status !== 204 && response.status !== 429) { unresolved.delete(img); return; }
      } catch (_) { if (current(token)) unresolved.delete(img); return; }
      await new Promise(resolve => setTimeout(resolve, delay));
      if (!current(token)) return;
      delay = Math.min(delay * 1.5, 10000);
    }
    if (current(token)) unresolved.delete(img);
  };
  const pump = token => {
    while (current(token) && active < 8 && waiting.length) {
      const img = waiting.shift();
      active++;
      load(img, token).finally(() => {
        if (!current(token)) return;
        active--;
        pump(token);
      });
    }
  };
  const observeUnresolved = () => {
    const token = generation;
    const instance = new IntersectionObserver(entries => entries.forEach(entry => {
      if (current(token) && entry.isIntersecting && unresolved.has(entry.target) && !queued.has(entry.target)) {
        instance.unobserve(entry.target);
        queued.add(entry.target);
        waiting.push(entry.target);
        pump(token);
      }
    }), {rootMargin: '200px'});
    observer = instance;
    unresolved.forEach(img => observer.observe(img));
  };
  window.addEventListener('pageshow', event => {
    if (event.persisted && closed) {
      closed = false;
      observeUnresolved();
    }
  });
  observeUnresolved();
})();
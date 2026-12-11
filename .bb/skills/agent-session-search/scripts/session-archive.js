// Evaluate this function in the authenticated dashboard tab, then call it there.
function sessionArchive() {
  const collection = new URLSearchParams(location.hash.split('?')[1]).get('collection');
  if (!collection) throw new Error('Open the registered conversation search URL first.');

  async function post(endpoint, fields) {
    const response = await fetch(endpoint, {
      method: 'POST', mode: 'same-origin', redirect: 'error',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({...fields, collection}),
    });
    if (!response.ok) throw new Error('Archive request failed: ' + response.status);
    return response;
  }
  async function browse(fields) {
    const response = await post('/api/backups/browse', fields);
    const value = await response.json();
    if (value.error) throw new Error(value.error);
    return {value, fullRead: response.headers.get('x-session-read') === '1'};
  }
  async function search(query, path = '/', offset = 0) {
    const {value, fullRead} = await browse({op: 'collection-search', path, query, offset});
    return {entries: value.entries, total: value.total, fullRead};
  }
  async function readText(hit, fullRead) {
    const {path, pin} = hit;
    if (!path || !/^[0-9a-f]{64}$/.test(pin)) throw new Error('Expected a pinned result.');
    let bytes;
    if (fullRead) {
      const response = await post('/api/backups/session', {path, pin});
      bytes = new Uint8Array(await response.arrayBuffer());
    } else {
      const parts = [];
      let page;
      do {
        ({value: page} = await browse({op: 'collection-preview', path, pin, chunk: parts.length}));
        if (page.kind !== 'text' || typeof page.text !== 'string') throw new Error('Text unavailable.');
        parts.push(page.text);
      } while (page.more);
      bytes = new TextEncoder().encode(parts.join(''));
    }
    const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes));
    const hex = Array.from(digest, b => b.toString(16).padStart(2, '0')).join('');
    if (hex !== pin) throw new Error('Session digest mismatch.');
    return new TextDecoder('utf-8', {fatal: true, ignoreBOM: true}).decode(bytes);
  }
  return {search, readText};
}

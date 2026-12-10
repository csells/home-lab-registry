---
name: agent-session-search
description: Search retained home-lab agent conversations in the registry dashboard index and open an exact transcript version from the encrypted backup.
---

Use this for historical conversation search in this project, including conversations deleted from their original agents.

1. For a request such as `$agent-session-search allocator`, look up the `agent-session-search` service using the home-lab skill's `registry.py get agent-session-search`. Open the full URL from `spec.resources.dashboard_search.url` in the SSO-authenticated browser, including its fragment. Use `environment` for the dashboard and `index_environment` for the search backend when present. A review dashboard can query the production index. Follow the registered route on every invocation so saved host assumptions do not outlive a migration. If the route is missing, report that discovery failed. A user-supplied search review link can also be used.
2. Search from the archive root for all machines and agents, or enter a folder to narrow the scope. Recoll searches the latest retained text of each transcript, including the final retained version of a deleted thread. Open an older version directly by its saved path and pin or browse snapshot history. Use double quotes for a phrase and search several aliases separately. Large text files can be indexed in pages. Try project names, aliases and tool names separately. Binary attachments can be opened by path. A miss establishes only that the selected index and scope returned zero results.
3. Open a result and follow **Next text page** through the full file when necessary. The service resolves the pinned version and asks the authorized Backrest reader to decrypt that snapshot member. The browser uses the existing SSO session. Never request the repository password or pass it through a URL, command, or chat.
4. For agent access from a signed-in dashboard page, call the same-origin JSON API below using the browser's existing session. Follow the returned path and pin exactly. For search, increment offset by the number of returned entries until you reach total. For text, increment chunk by one while more is true. An error or an unavailable binary preview is a read failure, never an empty transcript.
5. Report search terms, scope, and the result link with its version. Distinguish a partial or stale index from an empty result. Use multiple queries when the user asks for a survey. Keep transcript contents private. Searchable terms and filenames are sensitive even with document-text storage disabled.

```js
// Run in the authenticated registry dashboard tab. Use the collection in its URL.
const collection = new URLSearchParams(location.hash.split('?')[1]).get('collection');
if (!collection) throw new Error('Open the registered conversation search URL first.');
async function archive(op, fields) {
  const response = await fetch('/api/backups/browse', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({op, collection, ...fields})
  });
  if (!response.ok) throw new Error('Archive request failed: ' + response.status);
  const value = await response.json();
  if (value.error) throw new Error(value.error);
  return value;
}
const page = await archive('collection-search', {path: '/', query: 'allocator', offset: 0});
const hit = page.entries[0];
if (hit?.pin) {
  const first = await archive('collection-preview', {path: hit.path, pin: hit.pin, chunk: 0});
  const link = new URL(location.href);
  link.hash = 'backups?' + new URLSearchParams({collection, path: hit.path, file: '1', pin: hit.pin});
  // Give the user link.href to reopen this exact result through SSO.
}
```

If results lack a version pin, that endpoint is serving the older file browser. Use the registered index endpoint for verified archive search. Local CASS and native-agent history have different coverage.

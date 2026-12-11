---
name: agent-session-search
description: Search retained home-lab agent conversations in the registry dashboard index and open an exact transcript version from the encrypted backup.
---

Use this for historical conversation search in this project, including conversations deleted from their original agents.

1. For a request such as `$agent-session-search allocator`, look up the `agent-session-search` service using the home-lab skill's `registry.py get agent-session-search`. Open the full URL from `spec.resources.dashboard_search.url` in the SSO-authenticated browser, including its fragment. Use `environment` for the dashboard and `index_environment` for the search backend when present. A review dashboard can query the production index. Follow the registered route on every invocation so saved host assumptions do not outlive a migration. If the route is missing, report that discovery failed. A user-supplied search review link can also be used.
2. Search from the archive root for all machines and agents, or enter a folder to narrow the scope. Recoll searches the latest retained text of each transcript, including the final retained version of a deleted thread. Open an older version directly by its saved path and pin or browse snapshot history. Use double quotes for a phrase and search several aliases separately. Large text files can be indexed in pages. Try project names, aliases and tool names separately. Binary attachments can be opened by path. A miss establishes only that the selected index and scope returned zero results.
3. Open a result and follow **Next text page** through the full file when necessary. The service resolves the pinned version and asks the authorized Backrest reader to decrypt that snapshot member. The browser uses the existing SSO session. Never request the repository password or pass it through a URL, command, or chat.
4. For agent access, evaluate the bundled [session reader](scripts/session-archive.js) in the authenticated dashboard tab. It uses the same origin and the collection in the registered URL. Search first, then open only relevant hits. The search response advertises single-request reads when the dashboard supports them. Older dashboards use paged previews. Both paths verify the complete SHA-256 digest before returning text. Treat a denied request, unreadable result or digest mismatch as a failed read.
5. Report search terms, scope and a pinned result link. Distinguish a partial or stale index from an empty result. Use multiple queries for a survey. Keep query terms, result paths and transcript text out of logs.

```js
const archive = sessionArchive();
const page = await archive.search('allocator', '/'); // optional third argument is the offset
const hit = page.entries[0];
if (hit?.pin) {
  const text = await archive.readText(hit, page.fullRead);
  // Inspect the relevant passage privately. Return only the requested details.
  const link = new URL(location.href);
  const params = new URLSearchParams(link.hash.split('?')[1]);
  params.set('path', hit.path);
  params.set('file', '1');
  params.set('pin', hit.pin);
  link.hash = 'backups?' + params;
}
```

For additional hits, advance the offset by the number of entries returned until you reach the reported total. Stop if a page is empty. A saved path and pin can also be passed to `readText` using the read capability from a search on the same dashboard.

If results lack a version pin, that endpoint is serving the older file browser. Use the registered index endpoint for verified archive search.

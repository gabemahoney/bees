Fixes:

- Percent-decode MCP roots' local file URIs so folders with spaces, percent signs or non-ASCII names resolve correctly, including with a real-path `repo_root`. Non-local or invalid roots use the existing no-client-root fallback. A hand-written percent-encoded scope key (for example, `.../my%20project`) will stop matching; use the decoded path instead (b.dau).

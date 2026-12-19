"""First half of the dashboard page ``hstack_frontend._INDEX_HTML`` (split for the size cap, #1489)."""

_INDEX_HTML_HEAD = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>hstack daemons</title>
<style>
:root {
  color-scheme: dark;
  font-family: ui-monospace, 'SF Mono', Menlo, monospace;
  font-size: 13px;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 16px;
  background: #0f1115;
  color: #d6d8df;
}
h1 { font-size: 18px; margin: 0 0 12px; color: #fff; }
header.bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 16px;
  border-bottom: 1px solid #20232a;
  padding-bottom: 8px;
}
header.bar small { color: #6b7280; }
section.decisions {
  background: #2a0c0c;
  border: 1px solid #5b1c1c;
  border-radius: 6px;
  padding: 12px 14px;
  margin-bottom: 16px;
}
section.decisions.empty {
  background: #102018;
  border-color: #1f3a2a;
}
section.decisions h2 {
  font-size: 14px;
  margin: 0 0 8px;
  color: #ffb4b4;
}
section.decisions.empty h2 { color: #9be4a4; }
ul.decision-list {
  list-style: none;
  padding-left: 0;
  margin: 0;
}
ul.decision-list li {
  padding: 4px 0;
  border-bottom: 1px solid #401818;
}
ul.decision-list li:last-child { border-bottom: none; }
ul.decision-list a { color: #ffd6d6; }
ul.decision-list li.decision-group-row {
  color: #ffb4b4;
  display: flex;
  gap: 10px;
  align-items: baseline;
  flex-wrap: wrap;
}
.decision-group-label {
  min-width: 210px;
  font-weight: 700;
}
.decision-links {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 10px;
}
details.read-errors {
  display: none;
  background: #24120d;
  border: 1px solid #66301f;
  border-radius: 6px;
  padding: 10px 12px;
  margin-bottom: 16px;
}
details.read-errors.visible { display: block; }
details.read-errors summary {
  cursor: pointer;
  color: #ffc09d;
  margin-bottom: 8px;
}
details.read-errors table {
  width: 100%;
  border-collapse: collapse;
}
details.read-errors td, details.read-errors th {
  text-align: left;
  padding: 4px 8px;
  border-bottom: 1px solid #3a1f18;
  font-size: 11px;
  vertical-align: top;
}
details.read-errors th { color: #b78a78; font-weight: normal; }
details.read-errors td { word-break: break-word; }
.repos { display: flex; flex-direction: column; gap: 12px; }
.repo {
  border: 1px solid #20232a;
  border-radius: 6px;
  background: #161922;
  padding: 12px 14px;
}
.repo header {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  margin-bottom: 6px;
}
.repo h3 { margin: 0; color: #fff; font-size: 14px; }
.repo .meta { color: #6b7280; font-size: 12px; }
.repo .meta .pid-dead { color: #ff6464; }
.repo .meta .pid-ok { color: #6cdf6c; }
table.prs {
  width: 100%;
  border-collapse: collapse;
  margin-top: 6px;
}
table.prs th, table.prs td {
  text-align: left;
  padding: 4px 8px;
  border-bottom: 1px solid #1d2029;
  font-size: 12px;
}
table.prs th { color: #8b8f9b; font-weight: normal; }
table.prs tr.phase-user_decision td { background: #2a0c0c; }
table.prs tr.phase-failing td { background: #2a1a0c; }
table.prs tr.phase-in_progress td { background: #0c2a1a; }
table.prs tr.phase-queued td { background: #15182a; }
table.prs tr.phase-done td { color: #6b7280; }
.log {
  margin-top: 8px;
  padding: 6px 8px;
  background: #0b0d12;
  border: 1px solid #1d2029;
  border-radius: 4px;
  font-size: 11px;
  color: #a0a3ad;
  white-space: pre-wrap;
  word-break: break-all;
}
details.worktrees {
  margin-top: 18px;
  border-top: 1px solid #20232a;
  padding-top: 12px;
}
details.worktrees summary { cursor: pointer; color: #8b8f9b; }
details.worktrees table {
  width: 100%;
  border-collapse: collapse;
  margin-top: 6px;
}
details.worktrees td, details.worktrees th {
  padding: 3px 8px;
  border-bottom: 1px solid #1d2029;
  font-size: 11px;
}
.empty-prs { color: #6b7280; font-style: italic; padding: 6px 0; }
.stamp { color: #6b7280; font-size: 11px; }
.error-banner {
  display: none;
  background: #2a0c0c;
  border: 1px solid #5b1c1c;
  padding: 8px 12px;
  border-radius: 4px;
  margin-bottom: 12px;
  color: #ffb4b4;
}
.error-banner.visible { display: block; }
.summary-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
  margin-bottom: 12px;
}
.metric {
  border: 1px solid #20232a;
  background: #151922;
  border-radius: 6px;
  padding: 9px 10px;
}
.metric strong {
  display: block;
  font-size: 18px;
  color: #fff;
  margin-bottom: 2px;
}
.metric span { color: #8b8f9b; font-size: 11px; }
.toolbar {
  display: grid;
  grid-template-columns: minmax(220px, 1fr) auto auto auto auto auto auto;
  gap: 8px;
  align-items: center;
  margin-bottom: 12px;
}
.toolbar input[type="search"] {
  width: 100%;
  background: #10131a;
  border: 1px solid #2a2f3b;
  color: #eef1f7;
  border-radius: 5px;
  padding: 8px 10px;
  font: inherit;
}
.toolbar button {
  background: #151922;
  border: 1px solid #2a2f3b;
  color: #cfd3dc;
  border-radius: 5px;
  padding: 7px 10px;
  font: inherit;
  cursor: pointer;
}
.toolbar button.active {
  border-color: #6f8cff;
  color: #fff;
  background: #1d2744;
}
.toolbar label {
  color: #9aa1ad;
  white-space: nowrap;
}
.repo.compact-stale { opacity: 0.7; }
.repo-summary {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 8px 0;
}
.pill {
  display: inline-flex;
  gap: 4px;
  align-items: center;
  border: 1px solid #2a2f3b;
  border-radius: 999px;
  padding: 2px 7px;
  color: #cfd3dc;
  font-size: 11px;
}
.pill.user_decision { border-color: #7f2b2b; color: #ffb4b4; }
.pill.failing { border-color: #7a4d1b; color: #ffd096; }
.pill.in_progress { border-color: #23613b; color: #9be4a4; }
.pill.queued { border-color: #39406d; color: #bfc8ff; }
.pill.done { color: #6b7280; }
.repo-root {
  color: #6b7280;
  font-size: 11px;
  word-break: break-all;
}
.reason-cell {
  max-width: 360px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.repo-log {
  margin-top: 8px;
}
.repo-log summary {
  cursor: pointer;
  color: #8b8f9b;
  font-size: 11px;
}
@media (max-width: 900px) {
  .toolbar { grid-template-columns: 1fr 1fr 1fr; }
  .toolbar input[type="search"] { grid-column: 1 / -1; }
}
</style>
</head>
<body>
<header class="bar">
  <h1>hstack daemons <small id="host"></small></h1>
  <small><span id="stamp">connecting</span> &middot; auto-refresh every 10s</small>
</header>
<div id="errbar" class="error-banner"></div>
<div id="summary" class="summary-grid"></div>
<div class="toolbar">
  <input id="query" type="search" placeholder="filter PR, repo, phase, path">
  <button type="button" data-phase="active" class="active">active</button>
  <button type="button" data-phase="user_decision">decisions</button>
  <button type="button" data-phase="failing">failing</button>
  <button type="button" data-phase="queued">queued</button>
  <label><input id="show-done" type="checkbox"> done</label>
  <label><input id="show-stale" type="checkbox"> stale</label>
</div>
<section id="decisions" class="decisions empty">
  <h2 id="decisions-h">DECISIONS PENDING (0)</h2>
  <ul id="decision-list" class="decision-list"></ul>
</section>
<details id="read-errors" class="read-errors">
  <summary id="read-errors-summary">Read errors (0)</summary>
  <table>
    <thead><tr><th>path</th><th>error</th></tr></thead>
    <tbody id="read-errors-body"></tbody>
  </table>
</details>
<div id="repos" class="repos"></div>
<details class="worktrees">
  <summary>Worktree pool</summary>
  <table id="worktree-table">
    <thead><tr><th>pool</th><th>slot</th><th>path</th><th>heartbeat</th></tr></thead>
    <tbody></tbody>
  </table>
</details>
<script>
const REFRESH_MS = 10000;

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined) continue;
      if (k === 'class') node.className = v;
      else if (k === 'html') node.innerHTML = v;
      else node.setAttribute(k, v);
    }
  }
  for (const c of children) {
    if (c === null || c === undefined) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

const ui = {
  phase: 'active',
  query: '',
  showDone: false,
  showStale: false,
};
let latestState = null;

function norm(s) {
  return String(s || '').toLowerCase();
}
"""

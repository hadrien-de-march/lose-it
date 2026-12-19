"""Second half of the dashboard page ``hstack_frontend._INDEX_HTML`` (split for the size cap, #1489)."""

_INDEX_HTML_TAIL = r"""
function countByPhase(prs) {
  const counts = { user_decision: 0, failing: 0, in_progress: 0, queued: 0, done: 0 };
  for (const pr of prs || []) {
    const phase = pr.phase || 'queued';
    counts[phase] = (counts[phase] || 0) + 1;
  }
  return counts;
}

function isDonePr(pr) {
  return (pr.phase || '') === 'done';
}

function isStaleRepo(repo) {
  return !repo.pid_running && Number(repo.last_pulse_age_s || 0) > 86400;
}

function repoSlug(repo) {
  let name = String(repo.repo_prefix || '').replace(/-pr-daemon$/, '');
  const overrides = {
    ['k' + 'llm']: 'Kieu' + 'LLM',
    ['q' + 'tp']: 'QuantTrading' + 'Poule',
    ['d' + 's']: 'Data' + 'sight',
  };
  name = overrides[name.toLowerCase()] || name;
  return 'hadrien-de-march/' + name;
}

function prUrl(repo, pr) {
  return 'https://github.com/' + repoSlug(repo) + '/pull/' + pr.pr_number;
}

function matchesQuery(repo, pr) {
  if (!ui.query) return true;
  const haystack = [
    repo.executor, repo.repo_prefix, repo.instance, repo.repo_root,
    pr.pr_number, pr.phase, pr.state, pr.merge_state, pr.checks_summary,
    pr.blocked_reason, pr.head_ref_oid
  ].map(norm).join(' ');
  return haystack.includes(ui.query);
}

function selectedPhaseMatches(pr) {
  const phase = pr.phase || 'queued';
  if (ui.phase === 'active') return ui.showDone || phase !== 'done';
  return phase === ui.phase;
}

function filteredPrs(repo) {
  return (repo.prs || []).filter((pr) => {
    if (!ui.showDone && isDonePr(pr)) return false;
    if (!selectedPhaseMatches(pr)) return false;
    return matchesQuery(repo, pr);
  });
}

function repoHasVisibleSignal(repo, rows) {
  if (rows.length > 0) return true;
  if (ui.query) {
    const repoText = [repo.executor, repo.repo_prefix, repo.instance, repo.repo_root]
      .map(norm).join(' ');
    return repoText.includes(ui.query);
  }
  return repo.pid_running && ui.phase === 'active';
}

function renderSummary(state) {
  const host = document.getElementById('summary');
  host.replaceChildren();
  const repos = state.repos || [];
  const allPrs = repos.flatMap((r) => r.prs || []);
  const counts = countByPhase(allPrs);
  const live = repos.filter((r) => r.pid_running).length;
  const active = allPrs.filter((p) => !isDonePr(p)).length;
  const stale = repos.filter(isStaleRepo).length;
  const allDecisions = Array.isArray(state.decisions) ? state.decisions : [];
  const visibleDecisions = ui.showStale
    ? allDecisions
    : allDecisions.filter((d) => d.daemon_live);
  const hiddenDecisions = allDecisions.length - visibleDecisions.length;
  const dupes = Number(state.decision_duplicate_count || 0);
  const uniqueLabel = 'unique decisions'
    + (dupes ? ' (' + dupes + ' dupes hidden)' : '')
    + (hiddenDecisions ? ' (' + hiddenDecisions + ' from dead daemons hidden)' : '');
  const metrics = [
    [String(live) + '/' + String(repos.length), 'live daemon lanes'],
    [String(active), 'active PR rows'],
    [String(counts.user_decision || 0), 'raw decisions'],
    [String(visibleDecisions.length), uniqueLabel],
    [String(counts.failing || 0), 'failing rows'],
    [String(stale), 'stale lanes hidden by default'],
  ];
  for (const [value, label] of metrics) {
    host.append(el('div', { class: 'metric' }, el('strong', null, value), el('span', null, label)));
  }
}

function renderDecisions(decisions) {
  const sect = document.getElementById('decisions');
  const head = document.getElementById('decisions-h');
  const list = document.getElementById('decision-list');
  list.replaceChildren();
  const all = Array.isArray(decisions) ? decisions : [];
  // Decisions from dead daemons can never be acted on by the daemon
  // (it's not polling) and the blocked-state record never clears even
  // when the user resolves the PR on GitHub, so a freshly-revived
  // dashboard surfaces 30+ stale "USER DECISION REQUIRED" entries
  // pointing at long-merged PRs. Hide them behind the same "stale"
  // toggle that hides stale daemon lanes.
  const visible = ui.showStale ? all : all.filter((d) => d.daemon_live);
  const hidden = all.length - visible.length;
  if (visible.length === 0) {
    sect.classList.add('empty');
    head.textContent = hidden > 0
      ? 'No decisions pending (' + hidden + ' from dead daemons hidden — toggle "stale" to show)'
      : 'No decisions pending';
    return;
  }
  sect.classList.remove('empty');
  const raw = latestState ? Number(latestState.decision_raw_count || all.length) : all.length;
  const dupes = latestState ? Number(latestState.decision_duplicate_count || 0) : 0;
  let title = 'Decisions pending: ' + visible.length + ' unique';
  if (dupes) title += ' / ' + raw + ' raw';
  if (hidden > 0) title += ' (' + hidden + ' from dead daemons hidden)';
  head.textContent = title;
  const groups = new Map();
  for (const d of visible) {
    const key = d.executor + ' ' + d.repo_prefix;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(d);
  }
  for (const [key, rows] of groups.entries()) {
    const links = el('span', { class: 'decision-links' });
    for (const d of rows) {
      const a = el('a', { href: d.url, target: '_blank', rel: 'noopener' }, '#' + d.pr_number);
      links.append(a);
      if (Number(d.duplicate_count || 1) > 1) {
        links.append(el('span', { class: 'stamp' }, 'x' + d.duplicate_count));
      }
    }
    list.append(el('li', { class: 'decision-group-row' },
      el('span', { class: 'decision-group-label' }, key + ' (' + rows.length + ')'),
      links));
  }
}

function renderReadErrors(errors) {
  const details = document.getElementById('read-errors');
  const summary = document.getElementById('read-errors-summary');
  const body = document.getElementById('read-errors-body');
  body.replaceChildren();
  if (!errors || errors.length === 0) {
    details.classList.remove('visible');
    details.open = false;
    summary.textContent = 'Read errors (0)';
    return;
  }
  details.classList.add('visible');
  summary.textContent = 'Read errors (' + errors.length + ')';
  for (const err of errors) {
    body.append(el('tr', null,
      el('td', null, err.path || ''),
      el('td', null, err.error || 'read failed')));
  }
}

function renderRepoCard(repo, rows) {
  const stale = isStaleRepo(repo);
  const counts = countByPhase(repo.prs || []);
  const card = el('div', { class: 'repo' + (stale ? ' compact-stale' : '') });
  const pidClass = repo.pid_running ? 'pid-ok' : 'pid-dead';
  const pidLabel = repo.pid ? (repo.pid + (repo.pid_running ? ' running' : ' DEAD')) : 'no pid';
  card.append(
    el('header', null,
      el('h3', null, repo.executor + ' · ' + repo.repo_prefix + ' · ' + (repo.instance || 'default')),
      el('span', { class: 'meta' },
        el('span', { class: pidClass }, pidLabel),
        ' · pulse ' + (repo.last_pulse_human || 'unknown'),
        repo.all_open ? ' · all-open' : '',
        (repo.watch_refs && repo.watch_refs.length)
          ? ' · watch=' + repo.watch_refs.join(',') : '')));

  card.append(el('div', { class: 'repo-summary' },
    el('span', { class: 'pill user_decision' }, 'decision ', counts.user_decision || 0),
    el('span', { class: 'pill failing' }, 'failing ', counts.failing || 0),
    el('span', { class: 'pill in_progress' }, 'running ', counts.in_progress || 0),
    el('span', { class: 'pill queued' }, 'queued ', counts.queued || 0),
    el('span', { class: 'pill done' }, 'done ', counts.done || 0)));
  if (repo.repo_root) {
    card.append(el('div', { class: 'repo-root' }, repo.repo_root));
  }

  if (!rows || rows.length === 0) {
    const emptyText = repo.prs && repo.prs.length
      ? 'no rows match current filter'
      : 'no PR state on disk';
    card.append(el('div', { class: 'empty-prs' }, emptyText));
  } else {
    const tbl = el('table', { class: 'prs' });
    tbl.append(el('thead', null,
      el('tr', null,
        el('th', null, '#'),
        el('th', null, 'phase'),
        el('th', null, 'runs'),
        el('th', null, 'fail'),
        el('th', null, 'last_exit'),
        el('th', null, 'state'),
        el('th', null, 'merge'),
        el('th', null, 'head'),
        el('th', null, 'checks'),
        el('th', null, 'reason'))));
    const tb = el('tbody');
    for (const pr of rows) {
      tb.append(el('tr', { class: 'phase-' + (pr.phase || 'queued') },
        el('td', null, el('a', { href: prUrl(repo, pr), target: '_blank', rel: 'noopener' }, '#' + pr.pr_number)),
        el('td', null, el('span', { class: 'pill ' + (pr.phase || 'queued') }, pr.phase || 'queued')),
        el('td', null, pr.run_count),
        el('td', null, pr.failure_count),
        el('td', null, pr.last_exit),
        el('td', null, pr.state || ''),
        el('td', null, pr.merge_state || ''),
        el('td', null, pr.head_ref_oid || ''),
        el('td', null, pr.checks_summary || ''),
        el('td', { class: 'reason-cell', title: pr.blocked_reason || '' }, pr.blocked_reason || '')));
    }
    tbl.append(tb);
    card.append(tbl);
  }

  if (repo.log_lines && repo.log_lines.length) {
    const details = el('details', { class: 'repo-log' },
      el('summary', null, 'recent log'),
      el('pre', { class: 'log' }, repo.log_lines.join('\n')));
    card.append(details);
  }
  return card;
}

function renderRepos(repos) {
  const host = document.getElementById('repos');
  host.replaceChildren();
  if (!repos || repos.length === 0) {
    host.append(el('div', { class: 'empty-prs' }, 'no daemon state directories found under ~/.codex or ~/.claude'));
    return;
  }
  const prepared = repos.map((repo) => ({ repo, rows: filteredPrs(repo) }))
    .filter(({ repo, rows }) => (ui.showStale || !isStaleRepo(repo)) && repoHasVisibleSignal(repo, rows))
    .sort((a, b) => {
      if (a.repo.pid_running !== b.repo.pid_running) return a.repo.pid_running ? -1 : 1;
      const aAge = Number(a.repo.last_pulse_age_s || 999999999);
      const bAge = Number(b.repo.last_pulse_age_s || 999999999);
      if (aAge !== bAge) return aAge - bAge;
      return String(a.repo.repo_prefix || '').localeCompare(String(b.repo.repo_prefix || ''));
    });
  if (prepared.length === 0) {
    host.append(el('div', { class: 'empty-prs' }, 'no daemon lanes match current filters'));
    return;
  }
  for (const item of prepared) host.append(renderRepoCard(item.repo, item.rows));
}

function renderWorktrees(rows) {
  const tb = document.querySelector('#worktree-table tbody');
  tb.replaceChildren();
  if (!rows || rows.length === 0) {
    tb.append(el('tr', null, el('td', { colspan: '4' }, 'no worktrees discovered')));
    return;
  }
  for (const w of rows) {
    tb.append(el('tr', null,
      el('td', null, w.pool),
      el('td', null, w.slot),
      el('td', null, w.path),
      el('td', null, w.heartbeat_human)));
  }
}

function setError(msg) {
  const bar = document.getElementById('errbar');
  if (!msg) { bar.classList.remove('visible'); bar.textContent = ''; return; }
  bar.classList.add('visible');
  bar.textContent = msg;
}

async function tick() {
  try {
    const r = await fetch('/api/state', { cache: 'no-store' });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const state = await r.json();
    latestState = state;
    setError('');
    document.getElementById('host').textContent = state.host ? '· ' + state.host : '';
    document.getElementById('stamp').textContent = state.generated_at || '';
    renderSummary(state);
    renderDecisions(state.decisions);
    renderReadErrors(state.read_errors);
    renderRepos(state.repos);
    renderWorktrees(state.worktree_pool);
  } catch (e) {
    setError('fetch failed: ' + (e && e.message ? e.message : e));
  }
}

function rerender() {
  if (!latestState) return;
  renderSummary(latestState);
  renderDecisions(latestState.decisions);
  renderRepos(latestState.repos);
}

document.getElementById('query').addEventListener('input', (event) => {
  ui.query = norm(event.target.value).trim();
  rerender();
});
document.getElementById('show-done').addEventListener('change', (event) => {
  ui.showDone = event.target.checked;
  rerender();
});
document.getElementById('show-stale').addEventListener('change', (event) => {
  ui.showStale = event.target.checked;
  rerender();
});
for (const button of document.querySelectorAll('[data-phase]')) {
  button.addEventListener('click', () => {
    ui.phase = button.getAttribute('data-phase') || 'active';
    for (const other of document.querySelectorAll('[data-phase]')) {
      other.classList.toggle('active', other === button);
    }
    rerender();
  });
}

tick();
setInterval(tick, REFRESH_MS);
</script>
</body>
</html>
"""

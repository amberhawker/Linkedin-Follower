const byId = id => document.getElementById(id);
const setup = byId('setup');
const companySearch = byId('company-search');
const accountSearch = byId('account-search');
const source = byId('source');
const history = byId('history');
const canvas = byId('chrome');
const clip = byId('clip');
const ctx = canvas.getContext('2d');
const profiles = new Map();
const runProfileUrls = new Set();
const verboseRuns = new Set();
let run = null, active = null, socket = null, login = null, control = false;
let multiUser = false;
let otherRunIds = new Set();
let frame = null, frameVersion = 0, pending = false, previewReady = false, reconnecting = false;
const dirtyInputs = {workbook: false, company: false, accounts: false};
let discovery = null;
let discoveryVerbose = false;
let discoveryLogVisible = false;
let lastRunSelection = null;
let hiddenRunRefresh = null;
let hiddenRunRefreshBusy = false;

function showingDiscoveryLog() {
    return discovery !== null && discoveryLogVisible;
}

async function api(path, options) {
    const response = await fetch(path, options);
    if (response.status === 401) {
        location.href = '/login';
        throw new Error('Sign in first.');
    }
    if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        throw new Error(typeof error.detail === 'string' ? error.detail : 'The request failed.');
    }
    return response.json();
}

function pretty(value) {
    return value ? value.replaceAll('_', ' ') : '—';
}

function hasOwnActiveRun() {
    return (active !== null && !otherRunIds.has(active)) ||
        (run?.owned !== false && (run?.state === 'running' || run?.state === 'stopping'));
}

function hiddenOwnActiveRun() {
    return showingDiscoveryLog() && active !== null && !otherRunIds.has(active);
}

function updateHiddenRunRefresh() {
    if (!hiddenOwnActiveRun()) {
        if (hiddenRunRefresh !== null) {
            clearInterval(hiddenRunRefresh);
            hiddenRunRefresh = null;
        }
        return;
    }
    if (hiddenRunRefresh !== null) return;
    hiddenRunRefresh = setInterval(async () => {
        if (!hiddenOwnActiveRun() || hiddenRunRefreshBusy) return;
        hiddenRunRefreshBusy = true;
        try {
            const result = await api('/api/runs');
            if (!showingDiscoveryLog()) return;
            active = result.active;
            otherRunIds = new Set(result.runs.filter(item => item.owned === false).map(item => item.id));
            render();
        } catch {
        } finally {
            hiddenRunRefreshBusy = false;
        }
    }, 2000);
}

function currentDirty() {
    return dirtyInputs[source.value] === true;
}

function discoverySource(job = discovery) {
    return job?.kind === 'accounts' ? 'accounts' : 'company';
}

function isDiscoveryRun(item = run) {
    return Boolean(item?.options.company_search || item?.options.account_search);
}

function runInputSource(item = run) {
    if (item?.options.account_search) return 'accounts';
    if (item?.options.company_search) return 'company';
    return 'workbook';
}

function render() {
    const isCompany = source.value === 'company';
    const isAccounts = source.value === 'accounts';
    const isSearch = isCompany || isAccounts;
    const finding = discovery?.state === 'searching';
    const inputsDirtied = currentDirty() || Boolean(run && source.value !== runInputSource());
    byId('profiles-empty').hidden = profiles.size > 0;
    byId('log-empty').hidden = byId('log').childElementCount > 0;
    byId('profiles-empty').textContent = finding ? 'Searching for matching profiles…' :
        run ? 'No profile updates for this run yet.' : 'Validate a workbook or run a search to see profiles here.';
    setup.hidden = byId('validate').hidden = isSearch;
    companySearch.hidden = byId('discover').hidden = !isCompany;
    accountSearch.hidden = byId('find-accounts').hidden = !isAccounts;
    byId('validate').disabled = pending;
    byId('discover').disabled = pending || finding || hasOwnActiveRun();
    byId('find-accounts').disabled = pending || finding || hasOwnActiveRun();
    byId('discover').textContent = finding && discoverySource() === 'company' ? 'Searching…' : 'Find people';
    byId('find-accounts').textContent = finding && discoverySource() === 'accounts' ? 'Searching…' : 'Find accounts';
    byId('discover').setAttribute('aria-busy', String(finding && discoverySource() === 'company'));
    byId('find-accounts').setAttribute('aria-busy', String(finding && discoverySource() === 'accounts'));
    byId('cancel-search').hidden = !finding;
    byId('cancel-search').disabled = !discovery?.id || Boolean(discovery.cancelling);
    byId('cancel-search').textContent = discovery?.cancelling ? 'Cancelling…' : 'Cancel search';
    source.disabled = history.disabled = finding;
    for (const input of Object.values(companySearch.elements ?? {})) {
        if (input === byId('discover')) continue;
        if (input && typeof input === 'object' && 'value' in input) {
            input.disabled = finding || (input === companySearch.elements.limit && companySearch.elements.find_all.checked);
        }
    }
    for (const input of Object.values(accountSearch.elements ?? {})) {
        if (input === byId('find-accounts')) continue;
        if (input && typeof input === 'object' && 'value' in input) input.disabled = finding;
    }
    byId('run-code').textContent = run ? `Run ${run.id.slice(0, 4)}` : 'Run —';
    byId('run-platform').textContent = run?.options.platform ?? '—';
    const allProfilesDone = run?.options.platform === 'all'
        ? `${run.completed}${previewReady ? `/${runProfileUrls.size}` : ''} profiles done` : null;
    byId('run-count').textContent = run
        ? allProfilesDone ?? `${run.completed}/${run.people} done`
        : '0 done';
    byId('run-state').textContent = run?.state === 'queued' ? `Queue #${run.queue_position}` :
        run ? pretty(run.state) : 'Idle';
    byId('summary').textContent = run
        ? `Total · ${run.people} people · ${allProfilesDone ?? `${run.completed} done`}` +
          (run.stopped_platforms.length ? ` · stopped: ${run.stopped_platforms.join(', ')}` : '')
        : 'Total · 0 people · 0 done';
    if (showingDiscoveryLog()) {
        const count = `${discovery.searched} searched · ${discovery.profiles.length} found`;
        byId('run-state').textContent = ({searching: 'Searching…', empty: 'No matches',
            failed: 'Search failed', cancelled: 'Search cancelled'})[discovery.state] ?? 'Ready';
        byId('run-platform').textContent = discovery.platform ?? 'linkedin';
        byId('run-count').textContent = count;
        byId('summary').textContent = `Total · ${count}` +
            (discovery.rejected == null ? '' : ` · ${discovery.rejected} rejected`);
    }
    byId('run-state').setAttribute('data-state', showingDiscoveryLog() ? discovery.state : (run?.state ?? 'idle'));
    byId('start').disabled = pending || inputsDirtied || (!multiUser && active !== null) || run?.owned === false ||
        run?.state !== 'ready' ||
        (isDiscoveryRun() && !previewReady);
    byId('discovery-start-note').hidden = inputsDirtied || !isSearch || run?.owned === false ||
        run?.state !== 'ready' || !isDiscoveryRun();
    const queued = run?.state === 'queued';
    byId('stop').hidden = finding;
    byId('stop').textContent = queued ? 'Cancel queue' : 'Stop';
    byId('stop').disabled = pending || (!queued && (active === null || run?.id !== active || run.state !== 'running'));
    byId('export').hidden = !run || run.owned === false || run.state === 'ready' || queued;
    if (run) byId('export').href = `/api/runs/${run.id}/results.csv`;
    const sheet = byId('export-sheet');
    sheet.hidden = !isDiscoveryRun() || run.owned === false;
    if (!sheet.hidden) sheet.href = `/api/runs/${run.id}/results.xlsx`;
    byId('mode').textContent = reconnecting ? 'Reconnecting…' : control ? 'Control active' : 'View only';
    byId('control').disabled = !login || !frame;
    byId('control').textContent = control ? 'Release control' : 'Take control';
    byId('control').setAttribute('aria-pressed', String(control));
    byId('recheck').disabled = !login;
    byId('login-status').hidden = !login;
    byId('login-status').textContent = login ? `${login} login required` : '';
    byId('placeholder').textContent = reconnecting ? 'Connection lost. Reconnecting…' :
        finding ? 'Chrome opens after Start' :
        run?.state === 'failed' ? 'Run failed. See Event log.' : 'Chrome opens when you start a run';
    byId('verbose').disabled = !showingDiscoveryLog() && (!run || run.owned === false);
    byId('verbose').setAttribute('aria-pressed',
        String(showingDiscoveryLog() ? discoveryVerbose : verboseRuns.has(run?.id)));
    updateHiddenRunRefresh();
}

function appendLog(message, verbose = false) {
    const line = document.createElement('li');
    line.textContent = message;
    if (verbose) {
        line.className = 'verbose-line';
        line.hidden = !(showingDiscoveryLog() ? discoveryVerbose : verboseRuns.has(run?.id));
    }
    byId('log').prepend(line);
    const lines = byId('log').querySelectorAll(verbose ? '.verbose-line' : 'li:not(.verbose-line)');
    if (lines.length > (verbose ? 150 : 100)) lines[lines.length - 1].remove();
}

function updateProfile(event, profile) {
    const { name, organization } = event.person;
    const label = pretty(event.status);
    const key = profile || isDiscoveryRun()
        ? JSON.stringify([event.platform, event.url]) : JSON.stringify([name, organization, event.platform]);
    let row = profiles.get(key);
    if (!row) {
        row = byId('profiles').insertRow();
        for (const value of [name, organization, pretty(event.platform), label]) {
            row.insertCell().textContent = value;
        }
        if (profile) {
            const link = document.createElement('a');
            link.href = profile.url;
            link.textContent = profile.name;
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
            row.cells[0].replaceChildren(link);
            const detail = profile.role || profile.info;
            if (detail) row.cells[1].append(` · ${detail}`);
        }
        profiles.set(key, row);
    }
    row.cells[3].textContent = label;
    if (run) appendLog(`${pretty(event.platform)} · ${name} · ${label}`);
}

function clearFrame() {
    frame = null;
    frameVersion++;
    canvas.hidden = true;
    byId('placeholder').hidden = false;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
}

function draw(event) {
    const version = ++frameVersion;
    const img = new Image();
    img.onload = () => {
        if (version !== frameVersion) return;
        frame = event;
        canvas.width = img.naturalWidth;
        canvas.height = img.naturalHeight;
        ctx.drawImage(img, 0, 0);
        byId('placeholder').hidden = true;
        canvas.hidden = false;
        render();
    };
    img.src = `data:image/jpeg;base64,${event.jpeg}`;
}

async function listRuns(selected, refresh = false) {
    const before = run;
    const result = await api('/api/runs');
    if (refresh && (run !== before || pending)) return null;
    active = result.active;
    multiUser = result.multi_user === true;
    otherRunIds = new Set(result.runs.filter(item => item.owned === false).map(item => item.id));
    const id = selected ?? run?.id ?? active ?? result.runs.find(item => item.state !== 'ready')?.id;
    history.replaceChildren(new Option('No run', ''));
    for (const item of result.runs) {
        const owner = item.owned === false ? ` · ${item.owner}` : '';
        history.add(new Option(`${pretty(item.state)} · ${item.options.platform} · ${item.created}${owner}`, item.id));
    }
    history.value = id ?? '';
    history.title = history.selectedOptions?.[0]?.textContent ?? '';
    return result.runs.find(item => item.id === id) ?? null;
}

function select(item) {
    if (socket) socket.close();
    socket = null;
    run = item;
    previewReady = false;
    login = null;
    control = false;
    reconnecting = false;
    clearFrame();
    profiles.clear();
    runProfileUrls.clear();
    byId('profiles').replaceChildren();
    byId('log').replaceChildren();
    discoveryLogVisible = false;
    if (item) lastRunSelection = item;
    render();
    if (!item || item.owned === false) return;
    const url = new URL(`/ws/${item.id}`, location.href);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const connection = new WebSocket(url);
    socket = connection;
    connection.onopen = () => {
        if (socket === connection && verboseRuns.has(item.id)) send({type: 'verbose', enabled: true});
    };
    connection.onmessage = ({ data }) => {
        if (socket !== connection) return;
        const event = JSON.parse(data);
        switch (event.type) {
        case 'run':
            if (run.state !== event.run.state || active !== event.active ||
                run.queue_position !== event.run.queue_position) {
                listRuns(run.id).then(render).catch(() => {});
            }
            run = event.run;
            active = event.active;
            previewReady = true;
            break;
        case 'status':
            if (event.url) runProfileUrls.add(JSON.stringify([event.platform, event.url]));
            updateProfile(event);
            break;
        case 'discovered': {
            const profile = event.profile;
            const platform = profile.platform ?? 'linkedin';
            runProfileUrls.add(JSON.stringify([platform, profile.url]));
            updateProfile({person: profile, url: profile.url, platform, status: 'matched'}, profile);
            break;
        }
        case 'log': appendLog(event.message); break;
        case 'verbose': appendLog(event.message, true); break;
        case 'frame': draw(event); return;
        case 'frame_clear': clearFrame(); break;
        case 'login_required':
            login = event.platform;
            appendLog(`${login} · login required`);
            break;
        case 'login_closed':
            login = null;
            control = false;
            break;
        case 'control':
            control = event.enabled;
            if (control) canvas.focus();
            break;
        case 'clipboard':
            copyLocal(event.text);
            return;
        }
        render();
    };
    connection.onclose = () => {
        if (socket !== connection) return;
        login = null;
        control = false;
        reconnecting = true;
        clearFrame();
        render();
        let delay = 1500;
        const retry = async () => {
            if (socket !== connection) return;
            try {
                const selected = await listRuns(item.id);
                if (socket !== connection) return;
                if (selected) {
                    select(selected);
                    return;
                }
            } catch {
            }
            if (socket !== connection) return;
            delay = Math.min(delay * 2, 5000);
            setTimeout(retry, delay);
        };
        setTimeout(retry, delay);
    };
}

byId('verbose').addEventListener('click', () => {
    if (showingDiscoveryLog()) {
        discoveryVerbose = !discoveryVerbose;
        for (const line of byId('log').querySelectorAll('.verbose-line')) line.hidden = !discoveryVerbose;
        render();
        return;
    }
    if (!run || run.owned === false) return;
    const enabled = !verboseRuns.has(run.id);
    if (enabled) verboseRuns.add(run.id);
    else verboseRuns.delete(run.id);
    for (const line of byId('log').querySelectorAll('.verbose-line')) line.hidden = !enabled;
    send({type: 'verbose', enabled});
    render();
});

async function action(operation) {
    pending = true;
    render();
    byId('notice').textContent = '';
    try {
        await operation();
    } catch (error) {
        byId('notice').textContent = error.message;
    } finally {
        pending = false;
        render();
    }
}

function inputChanged(kind) {
    if (discovery && discovery.state !== 'searching') byId('notice').textContent = '';
    dirtyInputs[kind] = true;
    render();
}

function sourceChanged() {
    if (!discovery || discovery.state === 'searching') {
        byId('notice').textContent = '';
        render();
        return;
    }
    action(async () => {
        if (source.value === 'workbook') {
            const item = lastRunSelection ? await listRuns(lastRunSelection.id) : await listRuns('');
            select(item ?? null);
        } else if (discoverySource() === source.value) {
            select(null);
            history.value = '';
            history.title = '';
            showDiscovery(discovery);
        }
    });
}

let clipboardTimer;
function copiedFeedback(text) {
    byId('mode').textContent = `Copied ${text.length} characters`;
    clearTimeout(clipboardTimer);
    clipboardTimer = setTimeout(render, 1500);
}

async function copyLocal(text) {
    if (window.isSecureContext && navigator.clipboard?.writeText) {
        try {
            await navigator.clipboard.writeText(text);
            copiedFeedback(text);
            return;
        } catch {
        }
    }
    clip.value = text;
    clip.focus();
    clip.select();
    document.execCommand('copy');
    canvas.focus();
    copiedFeedback(text);
}
source.addEventListener('change', sourceChanged);
setup.addEventListener('input', () => inputChanged('workbook'));
companySearch.addEventListener('input', () => inputChanged('company'));
accountSearch.addEventListener('input', () => inputChanged('accounts'));
setup.addEventListener('invalid', event => {
    const disclosure = event.target.closest('details');
    if (disclosure) disclosure.open = true;
}, true);
setup.addEventListener('submit', event => {
    event.preventDefault();
    action(async () => {
        const workbook = byId('workbook').files[0];
        if (!workbook || !workbook.name.toLowerCase().endsWith('.xlsx')) throw new Error('Choose an .xlsx workbook.');
        const params = new URLSearchParams(new FormData(setup));
        const ready = await api(`/api/runs?${params}`, {method: 'POST', body: workbook});
        const item = await listRuns(ready.id);
        dirtyInputs.workbook = false;
        select(item);
        byId('notice').textContent = 'Workbook ready.';
    });
});
function beginDiscovery(options, kind, emptyNotice) {
    discoveryVerbose = false;
    discovery = {state: 'searching', kind, platform: options.platform, searched: 0, rejected: 0, profiles: []};
    select(null);
    history.value = '';
    history.title = '';
    action(async () => {
        try {
            showDiscovery(await api('/api/discovery-jobs', {
                method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(options),
            }));
            while (discovery.state === 'searching') {
                await new Promise(resolve => setTimeout(resolve, 350));
                const before = discovery;
                if (before.state !== 'searching' || before.cancelling) continue;
                const next = await api(`/api/discovery-jobs/${before.id}`);
                if (discovery === before && !before.cancelling) showDiscovery(next);
            }
            if (discovery.state === 'ready') {
                const item = await listRuns(discovery.run.id);
                if (item && discoveryVerbose) verboseRuns.add(item.id);
                discovery = null;
                dirtyInputs[kind] = false;
                select(item);
            } else if (discovery.state === 'empty') {
                byId('notice').textContent = emptyNotice();
            } else if (discovery.state === 'cancelled') {
                byId('notice').textContent = 'Search cancelled.';
            }
        } catch (error) {
            if (discovery) showDiscovery({...discovery, state: 'failed'});
            throw error;
        }
    });
}

companySearch.addEventListener('submit', event => {
    event.preventDefault();
    if (pending || hasOwnActiveRun()) return;
    const fields = new FormData(companySearch);
    const options = {
        company: fields.get('company'),
        roles: fields.get('roles').split(',').map(role => role.trim()).filter(Boolean),
        location: fields.get('location'),
        limit: companySearch.elements.find_all.checked ? null : Number(fields.get('limit')),
        platform: fields.get('platform') || 'linkedin',
    };
    beginDiscovery(options, 'company', () => {
        const platform = companySearch.elements.platform?.selectedOptions?.[0]?.textContent;
        const label = options.platform === 'all' ? '' : `${platform ?? 'LinkedIn'} `;
        return `No matching ${label}profiles found.`;
    });
});

function accountLine(person) {
    if (!person.organization && !person.info && person.name.includes(',')) return `${person.name} |`;
    const parts = [person.name];
    if (person.organization || person.info) {
        parts.push(person.organization || '');
        if (person.info) parts.push(person.info);
    }
    return parts.join(' | ');
}

function parseAccountPeople(text) {
    const people = [];
    const invalid = [];
    text.split(/\r?\n/).forEach((line, index) => {
        line = line.trim();
        if (!line) return;
        const delimiter = line.includes('|') ? '|' : ',';
        const parts = line.split(delimiter).map(part => part.trim());
        const person = {
            name: parts[0] ?? '',
            organization: parts[1] ?? '',
            info: parts.slice(2).join(delimiter === '|' ? ' | ' : ', ').trim(),
        };
        if (person.name) people.push(person);
        else invalid.push(index + 1);
    });
    return {people, invalid};
}

accountSearch.addEventListener('submit', event => {
    event.preventDefault();
    if (pending || hasOwnActiveRun()) return;
    const fields = new FormData(accountSearch);
    const {people, invalid} = parseAccountPeople(fields.get('people') ?? '');
    if (invalid.length) {
        byId('notice').textContent = `Line ${invalid[0]} needs a name before the first comma or pipe.`;
        return;
    }
    if (!people.length) {
        byId('notice').textContent = 'Enter at least one person.';
        return;
    }
    beginDiscovery({people, platform: fields.get('platform') || 'all'}, 'accounts',
        () => 'No matching accounts found.');
});

function showDiscovery(job) {
    const visible = source.value === discoverySource(job);
    const sameJob = discovery?.id === job.id;
    const lastLog = visible && discoveryLogVisible && sameJob ? discovery?.log?.at(-1)?.id ?? 0 : 0;
    discovery = job;
    if (visible) {
        if (!discoveryLogVisible || !sameJob) byId('log').replaceChildren();
        discoveryLogVisible = true;
        for (const line of job.log ?? []) {
            if (line.id > lastLog) appendLog(line.message, line.verbose);
        }
        if (job.state === 'cancelled') {
            profiles.clear();
            byId('profiles').replaceChildren();
        }
        for (const profile of job.profiles) {
            const platform = profile.platform ?? 'linkedin';
            if (!profiles.has(JSON.stringify([platform, profile.url]))) {
                updateProfile({person: profile, url: profile.url, platform, status: 'matched'}, profile);
            }
        }
    }
    if (job.error) byId('notice').textContent = job.error;
    render();
}

byId('cancel-search').onclick = async () => {
    if (discovery?.state !== 'searching' || !discovery.id || discovery.cancelling) return;
    discovery.cancelling = true;
    render();
    try {
        showDiscovery(await api(`/api/discovery-jobs/${discovery.id}/cancel`, {method: 'POST'}));
    } catch (error) {
        discovery.cancelling = false;
        byId('notice').textContent = error.message;
        render();
    }
};
byId('start').onclick = () => action(async () => {
    const id = run.id;
    const started = await api(`/api/runs/${id}/start`, {method: 'POST'});
    if (run?.id === id && run.state === 'ready') {
        run = started;
        if (started.state === 'running') active = id;
    }
});
byId('stop').onclick = () => action(async () => {
    const before = run;
    const stopped = await api(`/api/runs/${before.id}/stop`, {method: 'POST'});
    if (run === before) run = stopped;
});
function restoreSettings(item) {
    if (item && item.owned !== false) {
        const {platform, organization_column, skip_columns, stop_column, company_search, account_search} = item.options;
        byId('workbook').value = '';
        if (!company_search && !account_search) {
            setup.elements.platform.value = platform;
            setup.elements.organization_column.value = organization_column;
            setup.elements.skip_columns.value = skip_columns.join(', ');
            setup.elements.stop_column.value = stop_column;
        }
        source.value = account_search ? 'accounts' : company_search ? 'company' : 'workbook';
        if (company_search) companySearch.elements.platform.value = platform;
        companySearch.elements.company.value = company_search?.company ?? '';
        companySearch.elements.roles.value = company_search?.roles.join(', ') ?? '';
        companySearch.elements.location.value = company_search?.location ?? '';
        companySearch.elements.find_all.checked = company_search?.limit === null;
        companySearch.elements.limit.value = company_search?.limit ?? companySearch.elements.limit.defaultValue;
        if (account_search) {
            accountSearch.elements.platform.value = platform;
            accountSearch.elements.people.value = account_search.people.map(accountLine).join('\n');
        }
        dirtyInputs.company = false;
        dirtyInputs.accounts = false;
        if (!company_search && !account_search) dirtyInputs.workbook = false;
    }
}
history.onchange = () => action(async () => {
    if (!history.value) lastRunSelection = null;
    const item = await listRuns(history.value);
    if (item?.id !== run?.id) restoreSettings(item);
    select(item);
});

function send(event) {
    if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(event));
}

byId('control').onclick = () => send({type: 'control', enabled: !control});
byId('recheck').onclick = () => send({type: 'recheck'});
for (const [dom, kind] of [['pointerdown', 'mousePressed'], ['pointerup', 'mouseReleased'],
    ['pointermove', 'mouseMoved'], ['wheel', 'mouseWheel']]) {
    canvas.addEventListener(dom, event => {
        if (!control || !frame || (dom.startsWith('pointer') && dom !== 'pointermove' && event.button !== 0)) return;
        event.preventDefault();
        if (dom === 'pointerdown') {
            canvas.focus();
            canvas.setPointerCapture(event.pointerId);
        }
        const rect = canvas.getBoundingClientRect();
        send({type: 'mouse', kind, x: (event.clientX - rect.left) * frame.width / rect.width,
            y: (event.clientY - rect.top) * frame.height / rect.height,
            button: event.button, buttons: event.buttons, deltaX: event.deltaX, deltaY: event.deltaY});
    }, {passive: false});
}

const shortcuts = new Set(['a', 'c', 'v', 'x', 'y', 'z']);
const intercepted = new Set();
for (const [dom, kind] of [['keydown', 'keyDown'], ['keyup', 'keyUp']]) {
    canvas.addEventListener(dom, event => {
        if (!control) return;
        const key = event.key.toLowerCase();
        if (event.metaKey || event.ctrlKey) {
            if (event.altKey || !shortcuts.has(key)) return;
            if (dom === 'keyup') {
                if (intercepted.delete(key)) event.preventDefault();
                return;
            }
            if (key === 'v') {
                clip.value = '';
                clip.focus();
                setTimeout(() => {
                    if (document.activeElement === clip) canvas.focus();
                }, 0);
                return;
            }
            event.preventDefault();
            if (key === 'c' || key === 'x') {
                send({type: 'copy', cut: key === 'x'});
                return;
            }
            if (key === 'a' || key === 'z' || key === 'y') {
                intercepted.add(key);
                const down = {type: 'key', kind: 'keyDown', key: event.key, code: event.code,
                    keyCode: event.keyCode, modifiers: 2 | (event.shiftKey ? 8 : 0)};
                send(down);
                send({...down, kind: 'keyUp'});
            }
            return;
        }
        if (dom === 'keyup' && intercepted.delete(key)) {
            event.preventDefault();
            return;
        }
        if (event.key === 'Escape' && dom === 'keydown') {
            event.preventDefault();
            send({type: 'control', enabled: false});
        } else {
            event.preventDefault();
            if (event.key.length === 1 && dom === 'keydown') {
                send({type: 'text', text: event.key});
            } else if (event.key.length !== 1) {
                send({type: 'key', kind, key: event.key, code: event.code, keyCode: event.keyCode,
                    modifiers: (event.altKey ? 1 : 0) | (event.shiftKey ? 8 : 0)});
            }
        }
    });
}
let pastedText = '', pastedAt = 0;
function paste(event) {
    if (!control) return;
    event.preventDefault();
    const text = event.clipboardData.getData('text/plain').slice(0, 1024);
    if (event.target === clip) canvas.focus();
    const now = performance.now();
    if (!text || (text === pastedText && now - pastedAt < 100)) return;
    pastedText = text;
    pastedAt = now;
    send({type: 'text', text});
}
canvas.addEventListener('paste', paste);
clip.addEventListener('paste', paste);

action(async () => {
    const item = await listRuns();
    restoreSettings(item);
    select(item);
    if (multiUser) setInterval(async () => {
        if (pending || run?.owned !== false) return;
        try {
            const updated = await listRuns(run.id, true);
            if (updated) {
                run = updated;
                render();
            }
        } catch (error) {
            byId('notice').textContent = error.message;
        }
    }, 2000);
});

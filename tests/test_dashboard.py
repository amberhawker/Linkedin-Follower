import shutil
import subprocess
from unittest import TestCase, skipUnless

from linkedin_follower.web import ASSETS


@skipUnless(shutil.which("node"), "Node.js is required to run dashboard JavaScript")
class TestDashboard(TestCase):
    def test_company_history_leaves_workbook_platform_default(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = new Map();
            const get = id => {
                if (!nodes.has(id)) nodes.set(id, {
                    addEventListener(type, handler) { this[type] = handler; },
                    setAttribute() {}, replaceChildren() {}, add() {},
                    prepend() {}, querySelectorAll: () => [],
                    insertRow() {
                        return {cells: [], insertCell() {
                            const cell = {replaceChildren() {}, append() {}};
                            this.cells.push(cell);
                            return cell;
                        }};
                    },
                    getContext: () => ({clearRect() {}}),
                });
                return nodes.get(id);
            };
            const fields = names => Object.fromEntries(names.split(' ').map(name => [name, {value: ''}]));
            const setup = get('setup').elements = fields('platform organization_column skip_columns stop_column');
            const company = get('company-search').elements = fields('platform company roles location limit find_all');
            setup.platform.value = 'instagram';
            get('source').value = 'workbook';
            const options = {platform: 'all', organization_column: 'Organization', skip_columns: ['Phone'],
                stop_column: 'Data Confidence', company_search: {company: 'Acme', roles: ['Recruiter'], limit: null}};
            const item = {id: 'acme', state: 'cancelled', options, people: 2, completed: 3, stopped_platforms: []};
            const ready = {...item, id: 'acme-ready', state: 'ready', completed: 0};
            const single = {...item, id: 'acme-linkedin', completed: 1, options: {...options, platform: 'linkedin'}};
            let socket;
            const receive = event => socket.onmessage({data: JSON.stringify(event)});
            vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {
                document: {getElementById: get, createElement: () => ({})}, Option: class {},
                WebSocket: class { constructor() { socket = this; } close() {} }, URL,
                location: {href: 'http://localhost/', protocol: 'http:'},
                fetch: async () => ({ok: true, json: async () => ({active: null, runs: [item, ready, single]})}),
            });
            setImmediate(async () => {
                assert.equal(get('source').value, 'company');
                assert.equal(company.company.value, 'Acme');
                assert.equal(company.platform.value, 'all');
                assert.equal(company.find_all.checked, true);
                assert.equal(company.limit.disabled, true);
                for (const platform of ['linkedin', 'instagram']) {
                    for (const name of ['Amber', 'Todd']) {
                        const profile = {platform, name, organization: 'Acme', role: 'Recruiter',
                            url: `https://${platform}.test/${name}`};
                        receive({type: 'discovered', profile});
                        receive({type: 'status', person: profile, platform, url: profile.url, status: 'queued'});
                    }
                }
                receive({type: 'status', person: {name: 'No match', organization: 'Acme'},
                    platform: 'linkedin', status: 'no_match'});
                receive({type: 'run', run: item, active: null});
                assert.equal(get('summary').textContent, 'Total · 2 people · 3/4 profiles done');
                assert.equal(get('run-count').textContent, '3/4 profiles done');
                assert.equal(get('discovery-start-note').hidden, true);
                get('history').value = ready.id;
                await get('history').onchange();
                assert.equal(get('discovery-start-note').hidden, false);
                assert.equal(get('export-sheet').hidden, false);
                assert.equal(get('export-sheet').href, '/api/runs/acme-ready/results.xlsx');
                get('source').value = 'workbook';
                get('source').change();
                assert.equal(get('setup').hidden, false);
                assert.equal(get('discovery-start-note').hidden, true);
                assert.equal(setup.platform.value, 'instagram');
                get('history').value = single.id;
                await get('history').onchange();
                assert.equal(get('summary').textContent, 'Total · 2 people · 1 done');
                assert.equal(get('run-count').textContent, '1/2 done');
            });
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_people_search_preserves_live_chrome_and_keeps_terminal_search_visible(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const get = id => nodes[id] ??= {
                addEventListener(type, listener) { this[type] = listener; },
                setAttribute() {}, replaceChildren() {}, add() {},
                getContext: () => ({clearRect() {}}),
                elements: {}, value: '',
            };
            get('setup').elements = Object.fromEntries(
                ['platform', 'organization_column', 'skip_columns', 'stop_column'].map(key => [key, {}]));
            get('company-search').elements = Object.fromEntries(
                ['company', 'roles', 'location', 'limit', 'find_all'].map(key => [key, {value: ''}]));
            const previous = {id: 'previous', state: 'running', people: 1, completed: 0, stopped_platforms: [],
                options: {platform: 'linkedin', organization_column: 'Organization', skip_columns: ['Phone'],
                    stop_column: 'Data Confidence'}};
            const sends = [];
            const connections = [];
            let discoveryResponse;
            let searchPlatform = 'linkedin';
            const submittedPlatforms = [];
            const submittedLimits = [];
            const context = vm.createContext({
                document: {getElementById: get}, Option: class {}, URL,
                location: {href: 'http://localhost/', protocol: 'http:'},
                WebSocket: class {
                    constructor() { connections.push(this); }
                    close() { this.closed = true; }
                },
                FormData: class {
                    get(key) { return {company: 'Acme', roles: 'Recruiter', limit: '2', platform: searchPlatform}[key]; }
                },
                fetch: async (path, request) => {
                    sends.push(path);
                    if (path === '/api/discovery-jobs') {
                        submittedPlatforms.push(JSON.parse(request.body).platform);
                        submittedLimits.push(JSON.parse(request.body).limit);
                    }
                    return {ok: true, json: async () => path === '/api/runs'
                        ? {active: previous.state === 'running' ? previous.id : null, runs: [previous]}
                        : discoveryResponse};
                },
            });
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            const submit = () => get('company-search').submit({preventDefault() {}});
            const tick = () => new Promise(resolve => setImmediate(resolve));
            (async () => {
                await tick();
                const live = connections[0];
                get('source').value = 'company';
                get('source').change();
                submit();  // The submit handler must also guard against programmatic submission.
                assert.equal(live.closed, undefined);
                assert.equal(get('discover').disabled, true);
                assert.deepEqual(sends, ['/api/runs']);

                previous.state = 'finished';
                live.onmessage({data: JSON.stringify({type: 'run', run: previous, active: null})});
                await tick();
                for (const [state, notice] of [['empty', 'No matching LinkedIn profiles found.'],
                    ['failed', 'Provider error.'], ['cancelled', 'Search cancelled.']]) {
                    discoveryResponse = {id: 'job', state, searched: 2, profiles: [],
                        error: state === 'failed' ? 'Provider error.' : null};
                    submit();
                    await tick();
                    assert.equal(get('history').value, '');
                    assert.equal(get('run-state').textContent,
                        {empty: 'No matches', failed: 'Search failed', cancelled: 'Search cancelled'}[state]);
                    assert.equal(get('notice').textContent, notice);
                    assert.equal(connections.length, 1);
                }
                searchPlatform = 'all';
                const form = get('company-search');
                form.elements.find_all.checked = true;
                form.input();
                assert.equal(form.elements.limit.disabled, true);
                discoveryResponse = {id: 'job', state: 'empty', searched: 2, profiles: [], platform: 'all'};
                submit();
                await tick();
                assert.equal(submittedPlatforms.at(-1), 'all');
                assert.deepEqual(submittedLimits, [2, 2, 2, null]);
                assert.equal(get('notice').textContent, 'No matching profiles found.');
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_account_search_submits_people_and_restores_account_history(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const get = id => nodes[id] ??= {
                addEventListener(type, listener) { this[type] = listener; },
                setAttribute() {}, replaceChildren() {}, add() {},
                getContext: () => ({clearRect() {}}),
                elements: {}, value: '',
            };
            get('setup').elements = Object.fromEntries(
                ['platform', 'organization_column', 'skip_columns', 'stop_column'].map(key => [key, {}]));
            get('company-search').elements = Object.fromEntries(
                ['platform', 'company', 'roles', 'location', 'limit', 'find_all'].map(key => [key, {}]));
            const accountForm = get('account-search');
            accountForm.elements = {platform: {value: 'all'}, people: {value: ''}};
            const validPeople = ['Todd | Acme | recruiter, Toronto', 'Amber, Example, devrel, robotics', 'Smith, Jane |'].join(String.fromCharCode(10));
            accountForm.values = {platform: 'all', people: validPeople};
            const accountRun = {id: 'accounts', state: 'ready', people: 2, completed: 0, stopped_platforms: [],
                options: {platform: 'all', organization_column: 'Organization', skip_columns: ['Phone'],
                    stop_column: 'Data Confidence', account_search: {platform: 'all', people: [
                        {name: 'Todd', organization: 'Acme', info: 'recruiter'},
                        {name: 'Amber', organization: 'Example', info: ''},
                        {name: 'Smith, Jane', organization: '', info: ''},
                    ]}}};
            const requests = [];
            const bodies = [];
            const connections = [];
            const context = vm.createContext({
                document: {getElementById: get, createElement: () => ({})}, Option: class {}, URL,
                location: {href: 'http://localhost/', protocol: 'http:'},
                WebSocket: class {
                    constructor() { connections.push(this); }
                    close() { this.closed = true; }
                },
                FormData: class {
                    constructor(form) { this.form = form; }
                    get(key) { return this.form.values?.[key]; }
                },
                fetch: async (path, request) => {
                    requests.push(path);
                    if (request?.body) bodies.push(JSON.parse(request.body));
                    return {ok: true, json: async () => path === '/api/runs'
                        ? {active: null, runs: [accountRun]}
                        : {id: 'job', state: 'empty', kind: 'accounts', searched: 2, profiles: [], platform: 'all'}};
                },
            });
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            const tick = () => new Promise(resolve => setImmediate(resolve));
            const flush = async () => { for (let index = 0; index < 5; index++) await tick(); };
            (async () => {
                await flush();
                get('source').value = 'accounts';
                get('source').change();
                accountForm.values.people = '';
                accountForm.submit({preventDefault() {}});
                assert.equal(get('notice').textContent, 'Enter at least one person.');
                assert.equal(bodies.length, 0);
                get('source').value = 'company';
                get('source').change();
                assert.equal(get('notice').textContent, '');
                get('source').value = 'accounts';
                get('source').change();

                accountForm.values.people = validPeople;
                accountForm.submit({preventDefault() {}});
                await flush();
                assert.deepEqual(bodies[0], {
                    people: [
                        {name: 'Todd', organization: 'Acme', info: 'recruiter, Toronto'},
                        {name: 'Amber', organization: 'Example', info: 'devrel, robotics'},
                        {name: 'Smith, Jane', organization: '', info: ''},
                    ],
                    platform: 'all',
                });
                assert.equal(get('notice').textContent, 'No matching accounts found.');
                assert.equal(get('run-state').textContent, 'No matches');
                assert.equal(get('account-search').hidden, false);
                assert.equal(get('find-accounts').hidden, false);
                assert.equal(get('company-search').hidden, true);

                accountForm.values.people = '   ';
                accountForm.submit({preventDefault() {}});
                assert.equal(get('notice').textContent, 'Enter at least one person.');
                assert.equal(bodies.length, 1);

                accountForm.values.people = ['Todd', '| Acme'].join(String.fromCharCode(10));
                accountForm.submit({preventDefault() {}});
                assert.equal(get('notice').textContent, 'Line 2 needs a name before the first comma or pipe.');
                assert.equal(bodies.length, 1);

                get('history').value = accountRun.id;
                await get('history').onchange();
                await flush();
                assert.equal(get('source').value, 'accounts');
                assert.equal(accountForm.elements.people.value,
                    ['Todd | Acme | recruiter', 'Amber | Example', 'Smith, Jane |'].join(String.fromCharCode(10)));
                assert.equal(get('discovery-start-note').hidden, false);
                assert.equal(get('export-sheet').hidden, false);
                assert.equal(get('export-sheet').href, '/api/runs/accounts/results.xlsx');

                connections.at(-1).onmessage({data: JSON.stringify({type: 'run', run: accountRun, active: null})});
                assert.equal(get('start').disabled, false);
                vm.runInContext(`showDiscovery({id: 'company-job', state: 'empty', kind: 'company', platform: 'linkedin',
                    searched: 2, rejected: 0, profiles: [], log: []})`, context);
                get('source').value = 'workbook';
                get('source').change();
                await flush();
                connections.at(-1).onmessage({data: JSON.stringify({type: 'run', run: accountRun, active: null})});
                assert.equal(get('start').disabled, true);
                get('source').value = 'accounts';
                get('source').change();
                await flush();
                assert.equal(get('start').disabled, false);
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_switching_search_kinds_keeps_selected_run_live(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const get = id => nodes[id] ??= {
                addEventListener(type, listener) { this[type] = listener; },
                setAttribute() {}, replaceChildren() {}, add() {},
                getContext: () => ({clearRect() {}}),
                elements: {}, value: '',
            };
            get('setup').elements = Object.fromEntries(
                ['platform', 'organization_column', 'skip_columns', 'stop_column'].map(key => [key, {}]));
            get('company-search').elements = Object.fromEntries(
                ['platform', 'company', 'roles', 'location', 'limit', 'find_all'].map(key => [key, {}]));
            get('account-search').elements = {platform: {value: 'all'}, people: {value: ''}, submit: get('find-accounts')};
            const previous = {id: 'previous', state: 'running', people: 1, completed: 0, stopped_platforms: [],
                options: {platform: 'linkedin', organization_column: 'Organization', skip_columns: ['Phone'],
                    stop_column: 'Data Confidence'}};
            const connections = [];
            const context = vm.createContext({
                document: {getElementById: get, createElement: () => ({})}, Option: class {}, URL,
                location: {href: 'http://localhost/', protocol: 'http:'},
                WebSocket: class {
                    constructor() { connections.push(this); }
                    close() { this.closed = true; }
                },
                fetch: async () => ({ok: true, json: async () => ({
                    active: previous.state === 'running' ? previous.id : null,
                    runs: [previous],
                })}),
            });
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            const tick = () => new Promise(resolve => setImmediate(resolve));
            const flush = async () => { for (let index = 0; index < 5; index++) await tick(); };
            (async () => {
                await flush();
                const live = connections[0];
                assert.equal(get('history').value, previous.id);
                vm.runInContext(`showDiscovery({id: 'job', state: 'empty', kind: 'company', platform: 'linkedin',
                    searched: 2, rejected: 0, profiles: [], log: []})`, context);

                get('source').value = 'accounts';
                get('source').change();
                await flush();
                assert.equal(live.closed, undefined);
                assert.equal(get('history').value, previous.id);
                assert.equal(get('find-accounts').disabled, true);

                previous.state = 'finished';
                live.onmessage({data: JSON.stringify({type: 'run', run: previous, active: null})});
                await flush();
                assert.equal(get('find-accounts').disabled, false);
                assert.equal(connections.length, 1);

                get('source').value = 'company';
                get('source').change();
                await flush();
                assert.equal(live.closed, true);
                assert.equal(get('history').value, '');
                assert.equal(get('run-state').textContent, 'No matches');
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_switching_search_kind_disables_start_for_selected_workbook(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const get = id => nodes[id] ??= {
                addEventListener(type, listener) { this[type] = listener; },
                setAttribute() {}, replaceChildren() {}, add() {},
                getContext: () => ({clearRect() {}}),
                elements: {}, value: '',
            };
            get('setup').elements = Object.fromEntries(
                ['platform', 'organization_column', 'skip_columns', 'stop_column'].map(key => [key, {}]));
            get('company-search').elements = Object.fromEntries(
                ['platform', 'company', 'roles', 'location', 'limit', 'find_all'].map(key => [key, {}]));
            get('account-search').elements = {platform: {value: 'all'}, people: {value: ''}};
            const ready = {id: 'ready', state: 'ready', people: 1, completed: 0, stopped_platforms: [],
                options: {platform: 'linkedin', organization_column: 'Organization', skip_columns: ['Phone'],
                    stop_column: 'Data Confidence'}};
            const connections = [];
            const context = vm.createContext({
                document: {getElementById: get, createElement: () => ({})}, Option: class {}, URL,
                location: {href: 'http://localhost/', protocol: 'http:'},
                WebSocket: class {
                    constructor() { connections.push(this); }
                    close() { this.closed = true; }
                },
                fetch: async () => ({ok: true, json: async () => ({active: null, runs: [ready]})}),
            });
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            const tick = () => new Promise(resolve => setImmediate(resolve));
            const flush = async () => { for (let index = 0; index < 5; index++) await tick(); };
            (async () => {
                await flush();
                vm.runInContext(`showDiscovery({id: 'job', state: 'empty', kind: 'company', platform: 'linkedin',
                    searched: 2, rejected: 0, profiles: [], log: []})`, context);
                get('history').value = ready.id;
                await get('history').onchange();
                await flush();
                assert.equal(get('start').disabled, false);

                get('source').value = 'accounts';
                get('source').change();
                await flush();
                assert.equal(connections[0].closed, undefined);
                assert.equal(get('history').value, ready.id);
                assert.equal(get('start').disabled, true);
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dashboard_discovery_running_status(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const get = id => nodes[id] ??= {
                addEventListener() {}, setAttribute() {}, getContext() {}, replaceChildren() {},
                elements: {}, value: id === 'source' ? 'company' : '',
            };
            const context = vm.createContext({document: {getElementById: get}});
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            vm.runInContext("showDiscovery({id: 'job', state: 'searching', searched: 4, profiles: [], log: []}); pending = true; render();", context);
            assert.equal(get('run-state').textContent, 'Searching…');
            assert.equal(get('run-count').textContent, '4 searched · 0 found');
            assert.equal(get('discover').disabled, true);
            assert.equal(get('start').disabled, true);
            assert.equal(get('cancel-search').hidden, false);
            assert.equal(get('cancel-search').disabled, false);
            vm.runInContext("discovery.state = 'empty'; pending = false; render();", context);
            assert.equal(get('run-state').textContent, 'No matches');
            assert.equal(get('discover').disabled, false);
            assert.equal(get('cancel-search').hidden, true);
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_people_search_shows_progress_and_hides_diagnostics_until_verbose(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const lines = [];
            const get = id => nodes[id] ??= {
                addEventListener(type, listener) { this[type] = listener; },
                setAttribute(name, value) { this[name] = value; }, getContext() {}, replaceChildren() {},
                elements: {}, value: id === 'source' ? 'company' : '',
                prepend(line) { lines.unshift(line); },
                querySelectorAll(selector) {
                    return lines.filter(line => (line.className === 'verbose-line') === (selector === '.verbose-line'));
                },
            };
            const context = vm.createContext({document: {getElementById: get, createElement: () => ({})}});
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            vm.runInContext(`
                const job = {id: 'job', state: 'searching', searched: 4, rejected: 3, profiles: [], log: [
                    {id: 1, message: 'Searching Brave API…', verbose: false},
                    {id: 2, message: 'Brave API · request details', verbose: true},
                ]};
                showDiscovery(job);
                showDiscovery(job);
            `, context);
            assert.equal(get('summary').textContent, 'Total · 4 searched · 0 found · 3 rejected');
            assert.equal(get('verbose').disabled, false);
            assert.equal(lines.length, 2);
            assert.equal(lines[1].textContent, 'Searching Brave API…');
            assert.notEqual(lines[1].hidden, true);
            assert.equal(lines[0].hidden, true);
            get('verbose').click();
            assert.equal(get('verbose')['aria-pressed'], 'true');
            assert.equal(lines[0].hidden, false);
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cancelled_people_search_log_returns_when_leaving_follow_mode(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const get = id => nodes[id] ??= {
                addEventListener(type, listener) { this[type] = listener; },
                setAttribute() {}, add() {}, getContext: () => ({clearRect() {}}),
                elements: {}, value: '', childElementCount: 0,
                prepend(line) { (this.lines ??= []).unshift(line); this.childElementCount = this.lines.length; },
                replaceChildren() { this.lines = []; this.childElementCount = 0; },
                querySelectorAll(selector) {
                    return (this.lines ?? []).filter(line =>
                        (line.className === 'verbose-line') === (selector === '.verbose-line'));
                },
            };
            get('setup').elements = Object.fromEntries(
                ['platform', 'organization_column', 'skip_columns', 'stop_column'].map(key => [key, {}]));
            get('company-search').elements = Object.fromEntries(
                ['platform', 'company', 'roles', 'location', 'limit', 'find_all'].map(key => [key, {}]));
            const previous = {id: 'previous', state: 'finished', people: 1, completed: 1, stopped_platforms: [],
                options: {platform: 'linkedin', organization_column: 'Organization', skip_columns: ['Phone'],
                    stop_column: 'Data Confidence'}};
            const connections = [];
            const context = vm.createContext({
                document: {getElementById: get, createElement: () => ({})}, Option: class {}, URL,
                location: {href: 'http://localhost/', protocol: 'http:'},
                WebSocket: class {
                    constructor() { connections.push(this); }
                    close() { this.closed = true; }
                },
                fetch: async path => ({ok: true, json: async () => ({active: null, runs: [previous]})}),
            });
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            const tick = () => new Promise(resolve => setImmediate(resolve));
            const flush = async () => { for (let index = 0; index < 5; index++) await tick(); };
            const logLines = () => get('log').lines ?? [];
            (async () => {
                await flush();
                assert.equal(get('history').value, previous.id);
                get('source').value = 'company';
                get('source').change();
                vm.runInContext(`showDiscovery({id: 'job', state: 'cancelled', platform: 'linkedin',
                    searched: 2, rejected: 0, profiles: [],
                    log: [{id: 1, message: 'Searching Brave API…', verbose: false}]})`, context);
                assert.deepEqual(logLines().map(line => line.textContent), ['Searching Brave API…']);
                assert.equal(get('run-state').textContent, 'Search cancelled');
                get('company-search').input();
                previous.state = 'ready';

                get('source').value = 'workbook';
                get('source').change();
                await flush();
                assert.equal(get('history').value, previous.id);
                assert.deepEqual(logLines(), []);
                assert.equal(Boolean(get('start').disabled), false);
                get('setup').input();
                assert.equal(get('start').disabled, true);

                get('source').value = 'company';
                get('source').change();
                await flush();
                assert.deepEqual(logLines().map(line => line.textContent), ['Searching Brave API…']);
                get('source').value = 'workbook';
                get('source').change();
                await flush();
                assert.equal(get('start').disabled, true);

                connections.at(-1).onmessage({data: JSON.stringify({type: 'log', message: 'Run log line'})});
                assert.deepEqual(logLines().map(line => line.textContent), ['Run log line']);

                get('source').value = 'company';
                get('source').change();
                await flush();
                assert.deepEqual(logLines().map(line => line.textContent), ['Searching Brave API…']);
                assert.equal(get('run-state').textContent, 'Search cancelled');
                assert.equal(connections.at(-1).closed, true);

                get('history').value = previous.id;
                await get('history').onchange();
                await flush();
                connections.at(-1).onmessage({data: JSON.stringify({type: 'log', message: 'Run log line'})});
                assert.deepEqual(logLines().map(line => line.textContent), ['Run log line']);
                get('source').value = 'company';
                get('source').change();
                await flush();
                assert.deepEqual(logLines().map(line => line.textContent), ['Searching Brave API…']);
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_hidden_active_run_state_refreshes_while_search_log_is_visible(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const get = id => nodes[id] ??= {
                addEventListener(type, listener) { this[type] = listener; },
                setAttribute() {}, add() {}, getContext: () => ({clearRect() {}}),
                elements: {}, value: '', childElementCount: 0,
                prepend(line) { (this.lines ??= []).unshift(line); this.childElementCount = this.lines.length; },
                replaceChildren() { this.lines = []; this.childElementCount = 0; },
                querySelectorAll: () => [],
            };
            get('setup').elements = Object.fromEntries(
                ['platform', 'organization_column', 'skip_columns', 'stop_column'].map(key => [key, {}]));
            get('company-search').elements = Object.fromEntries(
                ['platform', 'company', 'roles', 'location', 'limit', 'find_all'].map(key => [key, {}]));
            get('company-search').elements.discover = get('discover');
            const previous = {id: 'previous', state: 'finished', people: 1, completed: 1, stopped_platforms: [],
                options: {platform: 'linkedin', organization_column: 'Organization', skip_columns: ['Phone'],
                    stop_column: 'Data Confidence'}};
            const connections = [];
            const timers = [];
            const context = vm.createContext({
                document: {getElementById: get, createElement: () => ({})}, Option: class {}, URL,
                location: {href: 'http://localhost/', protocol: 'http:'},
                WebSocket: class {
                    constructor() { connections.push(this); }
                    close() { this.closed = true; }
                },
                setInterval(callback) { timers.push(callback); return timers.length; },
                clearInterval() {},
                fetch: async path => ({ok: true, json: async () => ({
                    active: previous.state === 'running' ? previous.id : null,
                    runs: [previous],
                })}),
            });
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            const tick = () => new Promise(resolve => setImmediate(resolve));
            const flush = async () => { for (let index = 0; index < 5; index++) await tick(); };
            (async () => {
                await flush();
                get('source').value = 'company';
                get('source').change();
                vm.runInContext(`showDiscovery({id: 'job', state: 'cancelled', platform: 'linkedin',
                    searched: 2, rejected: 0, profiles: [],
                    log: [{id: 1, message: 'Searching Brave API…', verbose: false}]})`, context);

                get('source').value = 'workbook';
                get('source').change();
                await flush();
                previous.state = 'running';
                connections.at(-1).onmessage({data: JSON.stringify({type: 'run', run: previous, active: previous.id})});

                get('source').value = 'company';
                get('source').change();
                await flush();
                assert.equal(get('discover').disabled, true);
                assert.equal(timers.length, 1);

                previous.state = 'finished';
                await timers[0]();
                await flush();
                assert.equal(get('discover').disabled, false);
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_admin_can_stop_another_users_active_run(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const get = id => nodes[id] ??= {
                addEventListener(type, listener) { this[type] = listener; },
                setAttribute() {}, replaceChildren() {}, add() {}, prepend() {},
                querySelectorAll: () => [], getContext: () => ({clearRect() {}}),
                elements: {}, value: '', childElementCount: 0,
            };
            const other = {id: 'other', owner: 'other@example.test', owned: false, state: 'running', active: true,
                people: 1, completed: 0, stopped_platforms: [], options: {platform: 'linkedin'}};
            const requests = [];
            const context = vm.createContext({
                document: {getElementById: get}, Option: class {}, setInterval() {},
                location: {href: 'http://localhost/', protocol: 'http:'},
                fetch: async (path, options) => {
                    requests.push([path, options?.method ?? 'GET']);
                    return {ok: true, json: async () => path === '/api/runs'
                        ? {active: null, multi_user: true, runs: [other]}
                        : {...other, state: 'stopping'}};
                },
            });
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            const tick = () => new Promise(resolve => setImmediate(resolve));
            (async () => {
                await tick();
                await tick();
                assert.equal(get('history').value, other.id);
                assert.equal(get('stop').disabled, false);
                get('stop').onclick();
                await tick();
                await tick();
                assert.deepEqual(requests.at(-1), ['/api/runs/other/stop', 'POST']);
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_other_users_active_run_does_not_block_admin_people_search(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const get = id => nodes[id] ??= {
                addEventListener(type, listener) { this[type] = listener; },
                setAttribute() {}, replaceChildren() {}, add() {},
                getContext: () => ({clearRect() {}}),
                elements: {}, value: id === 'source' ? 'company' : '',
            };
            const other = {id: 'other', owner: 'other@example.test', owned: false, state: 'running',
                people: 1, completed: 0, stopped_platforms: [], options: {platform: 'linkedin'}};
            get('company-search').elements = {limit: {}, find_all: {}};
            const requests = [];
            const context = vm.createContext({
                document: {getElementById: get}, Option: class {}, setInterval() {},
                FormData: class { get(key) { return {company: 'Acme', roles: 'Recruiter', limit: '2'}[key]; } },
                fetch: async path => {
                    requests.push(path);
                    return {ok: true, json: async () => path === '/api/runs'
                        ? {active: other.id, multi_user: true, runs: [other]}
                        : {id: 'job', state: 'empty', searched: 0, profiles: []}};
                },
            });
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            const tick = () => new Promise(resolve => setImmediate(resolve));
            (async () => {
                await tick();
                assert.equal(get('history').value, other.id);
                assert.equal(get('discover').disabled, false);
                get('company-search').submit({preventDefault() {}});
                await tick();
                assert.deepEqual(requests, ['/api/runs', '/api/discovery-jobs']);
                assert.equal(get('history').value, '');
                assert.equal(get('run-state').textContent, 'No matches');
                get('source').value = 'workbook';
                get('source').change();
                await tick();
                assert.equal(get('history').value, other.id);
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_websocket_reconnects_until_the_dashboard_returns(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const get = id => nodes[id] ??= {
                addEventListener(type, listener) { this[type] = listener; },
                setAttribute() {}, replaceChildren() {}, add() {}, prepend() {},
                querySelectorAll: () => [], getContext: () => ({clearRect() {}}),
                elements: {}, value: '',
            };
            get('setup').elements = Object.fromEntries(
                ['platform', 'organization_column', 'skip_columns', 'stop_column'].map(key => [key, {}]));
            get('company-search').elements = Object.fromEntries(
                ['platform', 'company', 'roles', 'location', 'limit', 'find_all'].map(key => [key, {}]));
            const item = {id: 'run', state: 'running', people: 1, completed: 0, stopped_platforms: [],
                options: {platform: 'linkedin', organization_column: 'Organization', skip_columns: ['Phone'],
                    stop_column: 'Data Confidence'}};
            const connections = [];
            const timers = [];
            let failures = 0;
            const context = vm.createContext({
                document: {getElementById: get, createElement: () => ({})}, Option: class {}, URL,
                location: {href: 'http://localhost/', protocol: 'http:'},
                WebSocket: class {
                    static OPEN = 1;
                    constructor() { connections.push(this); this.readyState = 1; }
                    close() { this.closed = true; this.readyState = 3; }
                    send() {}
                },
                setTimeout(callback) { timers.push(callback); return timers.length; },
                clearTimeout() {}, setInterval() { return 1; }, clearInterval() {},
                fetch: async path => {
                    assert.equal(path, '/api/runs');
                    if (failures) {
                        failures--;
                        throw new Error('network down');
                    }
                    return {ok: true, json: async () => ({active: item.id, multi_user: false, runs: [item]})};
                },
            });
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            const tick = () => new Promise(resolve => setImmediate(resolve));
            const flush = async () => { for (let index = 0; index < 5; index++) await tick(); };
            (async () => {
                await flush();
                assert.equal(connections.length, 1);
                failures = 2;
                connections[0].onclose();
                assert.equal(get('mode').textContent, 'Reconnecting…');
                assert.equal(get('placeholder').textContent, 'Connection lost. Reconnecting…');
                assert.equal(timers.length, 1);

                await timers.shift()();
                await flush();
                assert.equal(connections.length, 1);
                assert.equal(timers.length, 1);

                await timers.shift()();
                await flush();
                assert.equal(connections.length, 1);
                assert.equal(timers.length, 1);

                await timers.shift()();
                await flush();
                assert.equal(connections.length, 2);
                assert.equal(get('mode').textContent, 'View only');
                assert.notEqual(get('placeholder').textContent, 'Connection lost. Reconnecting…');
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

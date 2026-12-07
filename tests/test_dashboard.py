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
                    getContext: () => ({clearRect() {}}),
                });
                return nodes.get(id);
            };
            const fields = names => Object.fromEntries(names.split(' ').map(name => [name, {value: ''}]));
            const setup = get('setup').elements = fields('platform organization_column skip_columns stop_column');
            const company = get('company-search').elements = fields('company roles location limit');
            setup.platform.value = 'instagram';
            get('source').value = 'workbook';
            const options = {platform: 'linkedin', organization_column: 'Organization', skip_columns: ['Phone'],
                stop_column: 'Data Confidence', company_search: {company: 'Acme', roles: ['Recruiter']}};
            const item = {id: 'acme', state: 'cancelled', options, people: 2, completed: 1, stopped_platforms: []};
            vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {
                document: {getElementById: get}, Option: class {}, WebSocket: class {}, URL,
                location: {href: 'http://localhost/', protocol: 'http:'},
                fetch: async () => ({ok: true, json: async () => ({active: null, runs: [item]})}),
            });
            setImmediate(() => {
                assert.equal(get('source').value, 'company');
                assert.equal(company.company.value, 'Acme');
                get('source').value = 'workbook';
                get('source').change();
                assert.equal(get('setup').hidden, false);
                assert.equal(setup.platform.value, 'instagram');
            });
        """, str(ASSETS / "dashboard.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dashboard_discovery_running_status(self):
        result = subprocess.run(["node", "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const nodes = Object.create(null);
            const get = id => nodes[id] ??= {
                addEventListener() {}, setAttribute() {}, getContext() {},
                elements: {}, value: id === 'source' ? 'company' : '',
            };
            const context = vm.createContext({document: {getElementById: get}});
            vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
            vm.runInContext("discovery = {id: 'job', state: 'searching', searched: 4, profiles: []}; pending = true; render();", context);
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

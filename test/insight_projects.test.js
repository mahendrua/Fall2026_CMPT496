// View Insights after a restart: the Directory Summaries, Business Rules and
// Unit Tests views said "Select a codebase first" because they only knew the
// pipeline's selected folder, which is empty after a restart. They now use
// the project chosen in View Insights' Project list (projects with saved
// results), starting on the pipeline's project.
//
// The renderer functions are the real ones from renderer.js, run in a VM
// with a stub page and electronAPI. No Electron, no backend.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const { listInsightProjects } = require('../insightProjects');

function outputTree(t, layout) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'insights-'));
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    for (const rel of layout) {
        const full = path.join(dir, rel);
        if (rel.endsWith('/')) fs.mkdirSync(full, { recursive: true });
        else { fs.mkdirSync(path.dirname(full), { recursive: true }); fs.writeFileSync(full, '{}'); }
    }
    return dir;
}

test('projects with saved results are listed once, sorted, from every agent folder', t => {
    const dir = outputTree(t, [
        'agent/file_summary_agent_output/BankingTest/a.json',
        'agent/directory_agent_output/BankingTest/root_output/',
        'agent/BR_agent_output/Shop/validated_rules.json',
        'agent/UT_agent_output/Alpha/unit_tests.json',
        'agent/IT_agent_output/BankingTest/integration_tests.json',
        'agent/UT_agent_output/.hidden/',
        'agent/UT_agent_output/stray.json',
        'agent/structured_output/BR_output.py'          // code folder: not a results folder
    ]);
    assert.deepEqual(listInsightProjects(dir), ['Alpha', 'BankingTest', 'Shop']);
});

test('no output folders at all means no projects, not an error', t => {
    assert.deepEqual(listInsightProjects(outputTree(t, ['README.md'])), []);
});

// ---------------------------------------------------------------------------
// The renderer's own functions
// ---------------------------------------------------------------------------

const RENDERER = fs.readFileSync(path.join(__dirname, '..', 'renderer.js'), 'utf8').replace(/\r\n/g, '\n');

function extract(startMarker, endMarker) {
    const start = RENDERER.indexOf(startMarker);
    const end = RENDERER.indexOf(endMarker, start);
    assert.ok(start >= 0 && end > start, `renderer.js no longer has ${startMarker}`);
    return RENDERER.slice(start, end);
}

function element() {
    return {
        innerHTML: '', textContent: '', value: '', disabled: false, children: [],
        classList: { values: new Set(), toggle(name, on) { on ? this.values.add(name) : this.values.delete(name); },
                     add(n) { this.values.add(n); }, remove(n) { this.values.delete(n); } },
        appendChild(child) { this.children.push(child); if (this.children.length === 1 && !this.value) this.value = child.value; }
    };
}

function renderer({ selectedPath = '', projects = [], fail = false } = {}) {
    const page = { insightsProjectSelect: element(), insightsProjectHint: element() };
    const context = {
        console: { warn() {}, log() {} },
        document: {
            getElementById: id => page[id],
            createElement: () => ({ value: '', textContent: '' })
        },
        window: { electronAPI: { listInsightProjects: async () => (fail ? { success: false } : { success: true, projects }) } }
    };
    vm.createContext(context);
    vm.runInContext(`let selectedCodebasePath = ${JSON.stringify(selectedPath)};\n` +
        extract('function pipelineCodebaseName()', '\nfunction enterInsightFolder') +
        '\nthis.api = { getSelectedCodebaseName, refreshInsightProjects, insightsCodebaseArgument, ' +
        'set: (name) => { insightsProjectName = name; }, select: (p) => { selectedCodebasePath = p; } };', context);
    return { api: context.api, page };
}

test('after a restart (no pipeline project) the only saved project is shown', async () => {
    const { api, page } = renderer({ projects: ['BankingTest'] });
    assert.equal(api.getSelectedCodebaseName(), null);           // what made the views say "Select a codebase first"

    await api.refreshInsightProjects();

    assert.equal(api.getSelectedCodebaseName(), 'BankingTest');
    assert.equal(page.insightsProjectSelect.value, 'BankingTest');
    assert.equal(page.insightsProjectSelect.disabled, false);
});

test('the pipeline project is preferred, and listed even before it has results', async () => {
    const { api, page } = renderer({ selectedPath: 'C:\\\\Users\\\\me\\\\Downloads\\\\NewProject', projects: ['Alpha', 'BankingTest'] });

    await api.refreshInsightProjects();

    assert.equal(api.getSelectedCodebaseName(), 'NewProject');
    assert.deepEqual(page.insightsProjectSelect.children.map(o => o.value), ['NewProject', 'Alpha', 'BankingTest']);
});

test('a project chosen in View Insights is kept when there is no pipeline project', async () => {
    const { api } = renderer({ projects: ['Alpha', 'BankingTest'] });
    api.set('BankingTest');

    await api.refreshInsightProjects();

    assert.equal(api.getSelectedCodebaseName(), 'BankingTest');
});

test('choosing a new pipeline project switches insights to it', async () => {
    const { api } = renderer({ projects: ['Alpha', 'BankingTest'] });
    api.set('Alpha');
    api.select('/home/me/BankingTest');

    await api.refreshInsightProjects();

    assert.equal(api.getSelectedCodebaseName(), 'BankingTest');
});

test('with no saved results the list is disabled and says what to do', async () => {
    for (const options of [{ projects: [] }, { fail: true }]) {
        const { api, page } = renderer(options);
        await api.refreshInsightProjects();
        assert.equal(api.getSelectedCodebaseName(), null);
        assert.equal(page.insightsProjectSelect.disabled, true);
        assert.match(page.insightsProjectHint.textContent, /Run an analysis/);
    }
});

test('the three views read the insights project, and Directory Summaries has no stray call', () => {
    const business = extract('document.getElementById("viewDisplayBusinessRulesBtn")', '\n});\n');
    assert.ok(business.includes('const codebasePath = getSelectedCodebaseName();'));
    assert.ok(!business.includes('codebasePath !== selectedCodebasePath'));
    const units = extract('document.getElementById("viewUnitTestsBtn")', '\n});\n');
    assert.ok(units.includes('getSelectedCodebaseName()'));
    const directories = extract('document.getElementById("viewDisplaySourcesBtn")', '\n});\n');
    assert.equal((directories.match(/runPreviewCommand\(/g) || []).length, 2);   // try and catch only
});

test('opening insights refreshes the project list, and the page and preload provide it', () => {
    const open = extract("document.getElementById('mainViewBtn')", '\n    });\n');
    assert.ok(open.includes('refreshInsightProjects()'));
    const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
    assert.ok(html.includes('id="insightsProjectSelect"') && html.includes('id="insightsProjectHint"'));
    const preload = fs.readFileSync(path.join(__dirname, '..', 'preload.js'), 'utf8');
    assert.ok(preload.includes('listInsightProjects: () => ipcRenderer.invoke("list-insight-projects")'));
    const main = fs.readFileSync(path.join(__dirname, '..', 'main.js'), 'utf8');
    assert.ok(main.includes('registerProtectedHandler("list-insight-projects"'));
});

// ---------------------------------------------------------------------------
// Consistency Review, Unit Tests and the run report after a run
// ---------------------------------------------------------------------------

test('Consistency Review gets the pipeline folder for its project, else the saved project name', async () => {
    let { api } = renderer({ selectedPath: 'C:\\Users\\me\\BankingTest', projects: ['BankingTest'] });
    await api.refreshInsightProjects();
    assert.equal(api.insightsCodebaseArgument(), 'C:\\Users\\me\\BankingTest');

    ({ api } = renderer({ projects: ['BankingTest'] }));          // after a restart
    await api.refreshInsightProjects();
    assert.equal(api.insightsCodebaseArgument(), 'BankingTest');

    ({ api } = renderer({ projects: [] }));
    await api.refreshInsightProjects();
    assert.equal(api.insightsCodebaseArgument(), '');
    const handler = extract('document.getElementById("viewConsistencyBtn")', '\n});\n');
    assert.ok(handler.includes('insightsCodebaseArgument()') && !handler.includes('selectedCodebasePath'));
});

test('saved unit tests look like business rules to the generic preview, so the view reads them raw', () => {
    const main = fs.readFileSync(path.join(__dirname, '..', 'main.js'), 'utf8').replace(/\r\n/g, '\n');
    const start = main.indexOf('function detectFileType');
    const detect = new Function(main.slice(start, main.indexOf('\nfunction ', start + 10)) + '\nreturn detectFileType;')();
    const savedTests = [{ id: 1, rule: 'Deposits must be positive.', imports: [], unit_test: 'def test_x(): pass' }];
    assert.equal(detect(savedTests), 'business_rules');            // why the old view showed nothing

    const units = extract('document.getElementById("viewUnitTestsBtn")', '\n});\n');
    assert.ok(units.includes('previewCommand("open_file", { path: file.path, raw: true })'));
    assert.ok(units.includes('JSON.parse(response.content)'));
    const openFile = main.slice(main.indexOf('if (action === "open_file")'));
    const rawAt = openFile.indexOf('if (args.raw === true)');
    assert.ok(rawAt > 0 && rawAt < openFile.indexOf('detectFileType(json)'));   // before any type guessing
});

test('the run report loads the saved file in a sandboxed frame, not an srcdoc copy', () => {
    const view = extract('document.getElementById("viewRunReportBtn")', '\n});\n');
    assert.ok(view.includes('frame.src = response.url;'));
    assert.ok(view.includes('frame.setAttribute("sandbox", "allow-scripts")'));
    assert.ok(!/\.srcdoc\s*=/.test(view));
    assert.ok(!RENDERER.includes('function createEmbeddedRunReportHtml'));
    const main = fs.readFileSync(path.join(__dirname, '..', 'main.js'), 'utf8');
    assert.ok(main.includes('url: pathToFileURL(file).href'));
    const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
    assert.match(html, /frame-src 'self'/);                          // file: frames from the app's own origin
});

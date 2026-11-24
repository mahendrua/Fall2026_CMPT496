// H7: the packaged app tells the Python backend which Node.js runtime and
// Vitest to use for generated JavaScript and TypeScript tests.

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const { backendTestEnvironment, packagedVitestPath } = require('../testRuntime');

test('development mode adds nothing, so PATH node and the repo Vitest are used', () => {
    assert.deepEqual(backendTestEnvironment({ isPackaged: false, resourcesPath: '/r', execPath: '/e' }), {});
});

test('the packaged app runs Electron as Node with the Vitest unpacked from app.asar', () => {
    const resources = path.join('C:', 'Program Files', 'Checkpoint', 'resources');
    const exe = path.join('C:', 'Program Files', 'Checkpoint', 'Checkpoint.exe');
    const env = backendTestEnvironment({ isPackaged: true, resourcesPath: resources, execPath: exe });

    assert.equal(env.CHECKPOINT_NODE, exe);
    assert.equal(env.CHECKPOINT_NODE_IS_ELECTRON, '1');
    assert.equal(env.CHECKPOINT_VITEST, path.join(resources, 'app.asar.unpacked', 'node_modules', 'vitest', 'vitest.mjs'));
    assert.ok(!env.CHECKPOINT_VITEST.includes(`app.asar${path.sep}node_modules`));   // never inside the archive
});

test('missing packaging information never produces a half-configured environment', () => {
    assert.deepEqual(backendTestEnvironment({ isPackaged: true }), {});
    assert.equal(packagedVitestPath('/opt/checkpoint/resources').split(/[\\/]/).slice(-4).join('/'),
        'app.asar.unpacked/node_modules/vitest/vitest.mjs');
});

test('main.js passes the runtime environment to both backend launch paths', () => {
    const main = fs.readFileSync(path.join(__dirname, '..', 'main.js'), 'utf8');
    assert.ok(main.includes('require("./testRuntime")'));
    assert.equal((main.match(/\.\.\.backendTestEnvironment\(/g) || []).length, 2);
});

test('package.json ships Vitest at run time and unpacks node_modules from the archive', () => {
    const pkg = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'package.json'), 'utf8'));
    assert.ok(pkg.dependencies.vitest);
    assert.ok(!(pkg.devDependencies || {}).vitest);
    assert.ok(pkg.build.asarUnpack.includes('node_modules/**/*'));
});

// Step 10: stopping a local GUI app stops every process it started, orphans
// included, and never anything else.
//
// The leak seen in the Step 9 run: an app started as cmd.exe -> npm -> cmd.exe
// -> node server.cjs was stopped with `taskkill /T` while npm was still
// starting its child. taskkill follows parent links at the moment it runs, so
// the process created in that window survived with no parent, kept the app's
// output pipes open, and the test file never finished.
//
// No real servers or app processes: process listing, taskkill and the child
// process are all fakes.

const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { PassThrough } = require('node:stream');
const { ownedProcesses, stopOrphanedDescendants } = require('../guiAppProcess');
const { LocalGuiApp } = require('../guiLocalApp');

const STARTED = 1_000_000;

// The app's tree while intact, and processes that are not the app's.
const ROOT = { pid: 100, ppid: 1, created: STARTED + 10 };          // cmd.exe /c npm run dev
const NPM = { pid: 101, ppid: 100, created: STARTED + 20 };         // node npm-cli.js
const UNRELATED = [
    { pid: 50, ppid: 1, created: STARTED - 60_000 },                // the user's editor
    { pid: 51, ppid: 50, created: STARTED + 500 },                  // started by it after the app
    { pid: 52, ppid: 1, created: STARTED + 30 },                    // another app started at the same time
];
// Created by npm while taskkill was running; npm is gone, so it has no parent.
const RACE_SHELL = { pid: 102, ppid: 101, created: STARTED + 400 }; // cmd.exe /c node server.cjs
const ORPHAN_SERVER = { pid: 103, ppid: 102, created: STARTED + 450 }; // node server.cjs

test('orphans of the app are found through parents that have already exited', () => {
    const known = new Map([[ROOT.pid, ROOT.created]]);
    ownedProcesses(known, [ROOT, NPM, ...UNRELATED], STARTED);

    // After taskkill: root and npm gone, the race-created processes remain.
    const remaining = ownedProcesses(known, [ORPHAN_SERVER, RACE_SHELL, ...UNRELATED], STARTED);

    assert.deepEqual(remaining.sort(), [RACE_SHELL.pid, ORPHAN_SERVER.pid]);
});

test('processes that are not the app\'s are never matched', () => {
    const known = new Map([[ROOT.pid, ROOT.created]]);
    const found = ownedProcesses(known, [ROOT, NPM, ...UNRELATED], STARTED);

    assert.deepEqual(found.sort(), [ROOT.pid, NPM.pid]);
    for (const other of UNRELATED) assert.equal(known.has(other.pid), false);
});

test('a reused PID does not make its new owner\'s children look like the app\'s', () => {
    const known = new Map([[ROOT.pid, ROOT.created], [NPM.pid, NPM.created]]);
    // npm exited and Windows gave PID 101 to an unrelated new process, which
    // started a child of its own. An orphan of the real npm is still ours.
    const reuser = { pid: 101, ppid: 1, created: STARTED + 5_000 };
    const reusersChild = { pid: 200, ppid: 101, created: STARTED + 6_000 };
    const realOrphan = { pid: 103, ppid: 101, created: STARTED + 450 };

    const remaining = ownedProcesses(known, [reuser, reusersChild, realOrphan], STARTED);

    assert.deepEqual(remaining, [realOrphan.pid]);
});

test('processes older than the app are never matched, even with a matching parent PID', () => {
    const known = new Map([[ROOT.pid, ROOT.created]]);
    const older = { pid: 300, ppid: ROOT.pid, created: STARTED - 10 };

    assert.deepEqual(ownedProcesses(known, [older], STARTED), []);
});

test('the sweep stops exactly the orphans taskkill missed, then stops looking', async () => {
    const snapshots = [[RACE_SHELL, ORPHAN_SERVER, ...UNRELATED], [...UNRELATED]];
    const killed = [];

    const stopped = await stopOrphanedDescendants(ROOT.pid, STARTED, [ROOT, NPM, ...UNRELATED], {
        list: async () => snapshots.shift() ?? [...UNRELATED],
        kill: async pid => { killed.push(pid); return 0; },
        delayMs: 0
    });

    assert.deepEqual(stopped.sort(), [RACE_SHELL.pid, ORPHAN_SERVER.pid]);
    assert.deepEqual(killed.sort(), [RACE_SHELL.pid, ORPHAN_SERVER.pid]);
    assert.equal(snapshots.length, 0);   // a clean pass ended the sweep
});

test('the sweep kills nothing when listing processes fails', async () => {
    const killed = [];
    const stopped = await stopOrphanedDescendants(ROOT.pid, STARTED, null, {
        list: async () => { throw new Error('PowerShell unavailable'); },
        kill: async pid => { killed.push(pid); return 0; },
        delayMs: 0
    });
    assert.deepEqual(stopped, []);
    assert.deepEqual(killed, []);
});

// ---------------------------------------------------------------------------
// LocalGuiApp.stopRun with a fake child process
// ---------------------------------------------------------------------------

function fakeRun() {
    const child = new EventEmitter();
    Object.assign(child, {
        pid: ROOT.pid, exitCode: null, signalCode: null,
        stdout: new PassThrough(), stderr: new PassThrough(),
        unrefCalled: false, unref() { this.unrefCalled = true; },
        kill() {}
    });
    let resolveExit;
    const run = {
        child, startedAt: STARTED, stopping: false, abortController: new AbortController(),
        exitPromise: new Promise(resolve => { resolveExit = resolve; })
    };
    const close = () => { child.exitCode = 1; resolveExit({ code: 1 }); };
    return { run, child, close };
}

function appWith(control) {
    const events = [];
    const app = new LocalGuiApp(event => events.push(event), { processControl: control });
    app.stopGraceMs = 20;
    app.stopTimeoutMs = 50;
    return { app, events };
}

test('Windows: the tree is recorded, taskkilled, then swept for orphans', async () => {
    const { run, child, close } = fakeRun();
    const calls = [];
    const { app, events } = appWith({
        platform: 'win32',
        list: async () => { calls.push('list'); return [ROOT, NPM, ...UNRELATED]; },
        killTree: async pid => { calls.push(`taskkill ${pid}`); return 0; },
        stopOrphans: async (pid, startedAt, before) => {
            calls.push(`sweep ${pid} ${startedAt} ${before.length}`);
            close();
            return [ORPHAN_SERVER.pid];
        }
    });
    app.active = run;

    assert.equal(await app.stopRun(run), true);

    assert.deepEqual(calls, ['list', `taskkill ${ROOT.pid}`, `sweep ${ROOT.pid} ${STARTED} ${2 + UNRELATED.length}`]);
    assert.equal(app.active, null);
    assert.ok(events.some(e => /Stopped 1 leftover app process/.test(e.message)));
    assert.equal(child.stdout.destroyed, false);
});

test('Windows: a failed taskkill on a running app is reported, not ignored', async () => {
    const { run } = fakeRun();
    const { app } = appWith({ platform: 'win32', list: async () => [], killTree: async () => 128, stopOrphans: async () => [] });

    await assert.rejects(app.stopRun(run), /taskkill exit code 128/);
});

test('Unix: the app\'s process group gets SIGTERM, then SIGKILL if it does not exit', async () => {
    const { run, close } = fakeRun();
    const signals = [];
    const { app } = appWith({
        platform: 'linux',
        killGroup: (pid, signal) => { signals.push([pid, signal]); if (signal === 'SIGKILL') close(); }
    });
    app.active = run;

    assert.equal(await app.stopRun(run), true);

    assert.deepEqual(signals, [[ROOT.pid, 'SIGTERM'], [ROOT.pid, 'SIGKILL']]);
    assert.equal(app.active, null);
});

test('Unix: an app that exits on SIGTERM is not sent SIGKILL', async () => {
    const { run, close } = fakeRun();
    const signals = [];
    const { app } = appWith({ platform: 'darwin', killGroup: (pid, signal) => { signals.push(signal); close(); } });

    await app.stopRun(run);

    assert.deepEqual(signals, ['SIGTERM']);
});

test('when something still holds the app\'s pipes, the stop times out and lets go of them', async () => {
    const { run, child } = fakeRun();
    const { app } = appWith({ platform: 'linux', killGroup: () => {} });   // never exits

    await assert.rejects(app.stopRun(run), /Timed out while stopping/);

    assert.equal(child.stdout.destroyed, true);
    assert.equal(child.stderr.destroyed, true);
    assert.equal(child.unrefCalled, true);
});

test('an app that already exited is not signalled at all', async () => {
    const { run, child, close } = fakeRun();
    close();
    child.signalCode = null;
    const touched = [];
    const { app } = appWith({
        platform: 'win32',
        list: async () => { touched.push('list'); return []; },
        killTree: async () => { touched.push('taskkill'); return 0; },
        stopOrphans: async () => { touched.push('sweep'); return []; }
    });

    assert.equal(await app.stopRun(run), true);
    assert.deepEqual(touched, []);
});

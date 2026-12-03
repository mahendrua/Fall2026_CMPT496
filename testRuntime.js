// Where the Python backend finds Node.js and Vitest to run generated
// JavaScript tests (audit H7).
//
// Development: nothing is set, so the backend uses `node` on PATH and the
// repository's node_modules/vitest, as before.
//
// Packaged app: an installed Checkpoint cannot count on Node.js being on
// PATH, and its files are inside app.asar. So the backend is told to run
// Electron itself as Node (ELECTRON_RUN_AS_NODE=1) and to use the Vitest
// that electron-builder unpacks from the archive (build.asarUnpack in
// package.json). Nothing here installs or downloads anything.

const path = require('node:path');

function packagedVitestPath(resourcesPath) {
    return path.join(resourcesPath, 'app.asar.unpacked', 'node_modules', 'vitest', 'vitest.mjs');
}

/**
 * Environment variables for the backend process.
 * @param {{isPackaged: boolean, resourcesPath?: string, execPath?: string}} app
 */
function backendTestEnvironment({ isPackaged, resourcesPath, execPath }) {
    if (!isPackaged || !resourcesPath || !execPath) return {};
    return {
        CHECKPOINT_NODE: execPath,
        CHECKPOINT_NODE_IS_ELECTRON: '1',
        CHECKPOINT_VITEST: packagedVitestPath(resourcesPath)
    };
}

module.exports = { backendTestEnvironment, packagedVitestPath };

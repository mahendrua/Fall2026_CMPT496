const { execFile } = require('node:child_process');
const { promisify } = require('node:util');
const exec = promisify(execFile);

async function ownsListeningPort(rootPid, port) {
    if (!Number.isInteger(rootPid) || !Number.isInteger(port)) return false;
    if (process.platform === 'win32') {
        // Numeric-only parameters; never execute project-supplied shell text here.
        // Some Windows builds report live listeners as Closed, so also accept any row with a wildcard remote end.
        const script = `$ErrorActionPreference='Stop'; $owners=@(Get-NetTCPConnection -LocalPort ${port} -ErrorAction SilentlyContinue | Where-Object { $_.State -eq 'Listen' -or $_.RemotePort -eq 0 } | Select-Object -ExpandProperty OwningProcess); if($owners -contains ${rootPid}){Write-Output 'owned';exit}; $parents=@{};Get-CimInstance Win32_Process | ForEach-Object {$parents[[int]$_.ProcessId]=[int]$_.ParentProcessId};foreach($ownerId in $owners){$cursor=[int]$ownerId;for($depth=0;$depth -lt 32;$depth++){if($cursor -eq ${rootPid}){Write-Output 'owned';exit};if(!$parents.ContainsKey($cursor)){break};$cursor=$parents[$cursor]}};Write-Output 'foreign'`;
        const { stdout } = await exec('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', script], { timeout: 8000, windowsHide: true });
        return stdout.trim() === 'owned';
    }
    // lsof/ps report only listener PIDs and process ancestry, never command lines or environments.
    const [{ stdout: listeners }, { stdout: processes }] = await Promise.all([
        exec('lsof', ['-nP', `-iTCP:${port}`, '-sTCP:LISTEN', '-t'], { timeout: 3000 }),
        exec('ps', ['-eo', 'pid=,ppid='], { timeout: 3000 })
    ]);
    const parents = new Map(processes.trim().split('\n').map(line => line.trim().split(/\s+/).map(Number)));
    return listeners.trim().split(/\s+/).map(Number).some(pid => {
        for (let i = 0; i < 32; i++) { if (pid === rootPid) return true; pid = parents.get(pid); if (!pid) return false; }
        return false;
    });
}
// ---------------------------------------------------------------------------
// Stopping a local app's whole process tree
// ---------------------------------------------------------------------------
// On Windows, `taskkill /T` follows parent links at the moment it runs. An
// app started through cmd.exe and npm creates its processes in steps, so a
// process created while taskkill runs, or one whose parent has already
// exited, is missed: it keeps running with no parent (an orphaned
// `node server.cjs`) and keeps the app's output pipes open. So after taskkill
// Checkpoint looks again for processes descended from the ones it started,
// orphans included, and stops exactly those by PID.
//
// A process counts as ours only if its parent is a process already known to
// be ours, it was created after that parent and after the app was started,
// and (when the parent's PID now belongs to a newer process) it is older than
// that newer process. Nothing is matched by name or command line.

const SYSTEM_ROOT = process.env.SystemRoot || 'C:\\Windows';

async function listWindowsProcesses() {
    const script = "Get-CimInstance Win32_Process | ForEach-Object { if ($_.CreationDate) { '{0},{1},{2}' -f $_.ProcessId,$_.ParentProcessId,([DateTimeOffset]$_.CreationDate).ToUnixTimeMilliseconds() } }";
    const { stdout } = await exec('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', script], { timeout: 8000, windowsHide: true, maxBuffer: 8 * 1024 * 1024 });
    return stdout.split(/\r?\n/).map(line => line.trim().split(',').map(Number))
        .filter(parts => parts.length === 3 && parts.every(Number.isFinite))
        .map(([pid, ppid, created]) => ({ pid, ppid, created }));
}

function killWindowsTree(pid) {
    return new Promise(resolve => {
        execFile(`${SYSTEM_ROOT}\\System32\\taskkill.exe`, ['/PID', String(pid), '/T', '/F'], { windowsHide: true, timeout: 15000 },
            error => resolve(error ? (typeof error.code === 'number' ? error.code : 1) : 0));
    });
}

/**
 * Records in `known` (pid -> creation time) every process in `snapshot` that
 * descends from a known process, and returns the PIDs of the known processes
 * still running in it.
 */
function ownedProcesses(known, snapshot, notBefore) {
    const live = new Map(snapshot.map(p => [p.pid, p.created]));
    let grew = true;
    while (grew) {
        grew = false;
        for (const p of snapshot) {
            if (known.has(p.pid)) continue;
            const parentCreated = known.get(p.ppid);
            if (parentCreated === undefined || p.created < notBefore || p.created < parentCreated) continue;
            const liveParent = live.get(p.ppid);
            if (liveParent !== undefined && liveParent !== parentCreated && p.created >= liveParent) continue;
            known.set(p.pid, p.created);
            grew = true;
        }
    }
    return snapshot.filter(p => known.get(p.pid) === p.created).map(p => p.pid);
}

/**
 * Stops processes descended from `rootPid` that `taskkill /T` missed.
 * `before` is a snapshot taken while the tree was intact (may be null).
 * Returns the PIDs it stopped.
 */
async function stopOrphanedDescendants(rootPid, notBefore, before, { list = listWindowsProcesses, kill = killWindowsTree, passes = 3, delayMs = 250 } = {}) {
    const known = new Map();
    const root = before?.find(p => p.pid === rootPid);
    known.set(rootPid, root ? root.created : notBefore);
    if (before) ownedProcesses(known, before, notBefore);
    const stopped = [];
    for (let pass = 0; pass < passes; pass++) {
        await new Promise(resolve => setTimeout(resolve, delayMs));
        let snapshot;
        try { snapshot = await list(); } catch { break; }
        const remaining = ownedProcesses(known, snapshot, notBefore);
        if (!remaining.length) break;
        for (const pid of remaining) { await kill(pid); stopped.push(pid); }
    }
    return stopped;
}

const defaultProcessControl = {
    platform: process.platform,
    list: listWindowsProcesses,
    killTree: killWindowsTree,
    killGroup: (pid, signal) => process.kill(-pid, signal),
    stopOrphans: stopOrphanedDescendants
};

module.exports = { ownsListeningPort, ownedProcesses, stopOrphanedDescendants, defaultProcessControl };

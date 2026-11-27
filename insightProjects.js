// Projects with saved results, for View Insights.
//
// The insights views read each agent's output folder by project name
// (agent/<agent>_output/<project>), so after a restart they can show saved
// results without the pipeline's project folder being chosen again.

const fs = require('node:fs');
const path = require('node:path');

const INSIGHT_OUTPUT_FOLDERS = [
    'file_summary_agent_output', 'directory_agent_output', 'BR_agent_output',
    'UT_agent_output', 'IT_agent_output', 'consistency_output'
];

function listInsightProjects(outputDir) {
    const names = new Set();
    for (const folder of INSIGHT_OUTPUT_FOLDERS) {
        let entries = [];
        try {
            entries = fs.readdirSync(path.join(outputDir, 'agent', folder), { withFileTypes: true });
        } catch {
            continue;
        }
        for (const entry of entries) {
            if (entry.isDirectory() && !entry.name.startsWith('.')) names.add(entry.name);
        }
    }
    return [...names].sort((a, b) => a.localeCompare(b));
}

module.exports = { INSIGHT_OUTPUT_FOLDERS, listInsightProjects };

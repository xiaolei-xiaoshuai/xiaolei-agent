// Launcher so MCP clients can point at one file. Rebuilds on demand if dist is missing.
import { execSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
const here = path.dirname(fileURLToPath(import.meta.url));
if (!existsSync(path.join(here, 'dist', 'index.js'))) {
    execSync('pnpm install && pnpm build', { cwd: here, stdio: 'inherit' });
}
await import(path.join(here, 'dist', 'index.js'));

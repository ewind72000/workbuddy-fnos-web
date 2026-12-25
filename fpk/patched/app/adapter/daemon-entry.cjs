/**
 * workbuddy-fnos-web — standalone daemon launcher for plain Node.js.
 *
 * Original implementation for the workbuddy-fnos-web project, MIT License.
 *
 * The bundled WorkBuddy daemon resolves its assets from
 * `process.resourcesPath`, a property that normally only exists when Electron
 * starts the process.  On fnOS the daemon runs under the system Node.js
 * runtime instead, so this launcher fills `process.resourcesPath` in from
 * `WORKBUDDY_RESOURCES_PATH` (when provided) and then boots the daemon entry
 * module located under `WB_APP_DIR` (default: `<adapter>/../build/app`).
 */
'use strict';

const path = require('node:path');

const appDir = process.env.WB_APP_DIR || path.resolve(__dirname, '..', 'build', 'app');
const entryFile = path.join(appDir, 'main', 'daemon-app-server-entry.js');

process.resourcesPath = process.env.WORKBUDDY_RESOURCES_PATH || process.resourcesPath;

require(entryFile);

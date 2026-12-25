// Generate a self-contained scratch credential-protection bootstrap and a
// fake (mock) authenticated session for an isolated test profile.
// Usage: node make_fake_session.mjs <scratch-out-dir> [uid]
// Writes:
//   <out>/at-rest-logger.json                        (at-rest key material)
//   <out>/data/.workbuddy/keyblob                    (keyblob created by runtime)
//   <out>/home/.local/share/CodeBuddyExtension/Data/Public/auth/workbuddy-desktop.info
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { createRequire } from 'node:module';

const OUT = process.argv[2];
const UID = process.argv[3] || 'mock-user-1';
if (!OUT) { console.error('usage: node make_fake_session.mjs <out-dir> [uid]'); process.exit(2); }
const BASE = process.env.WB_TEST_BASE || '/tmp/wb-callback-bridge';
const APP = process.env.WB_TEST_RUNTIME || path.join(BASE, 'repo/app/runtime');
const require = createRequire(process.env.WB_TEST_RUNTIME_PKG || path.join(APP, 'package.json'));

const materialPath = path.join(OUT, 'at-rest-logger.json');
if (!fs.existsSync(materialPath)) {
  const { publicKey } = crypto.generateKeyPairSync('rsa', { modulusLength: 3072 });
  const der = publicKey.export({ type: 'spki', format: 'der' });
  const id = crypto.createHash('sha256').update(der).digest('hex');
  const material = {
    version: 1,
    atRestSecretKey: crypto.randomBytes(32).toString('base64'),
    atRestDeveloperPublicKey: {
      alg: 'RSA-OAEP-256',
      id,
      key: der.toString('base64'),
    },
  };
  fs.writeFileSync(materialPath, JSON.stringify(material), { mode: 0o600 });
}

const atRest = require('./main/src.js');
if (typeof atRest.t === 'function') atRest.t();
const materialStr = fs.readFileSync(materialPath, 'utf8');
const caps = atRest._(materialStr);
if (!caps.symmetric || caps.symmetric.status !== 'available') {
  console.error('symmetric unavailable', caps.symmetric); process.exit(3);
}
if (!caps.developerPublicKey || caps.developerPublicKey.status !== 'available') {
  console.error('developer key unavailable', caps.developerPublicKey); process.exit(1);
}
const keyblobPath = path.join(OUT, 'data/.workbuddy/keyblob');
fs.mkdirSync(path.dirname(keyblobPath), { recursive: true });
const userKeyRes = atRest.f({ keyblobPath, protectorKey: caps.symmetric.value });
if (userKeyRes.status !== 'available') {
  console.error('user key unavailable', userKeyRes); process.exit(1);
}
const payload = atRest.s({
  policy: 'fields',
  symmetricKey: caps.symmetric.value,
  userKey: userKeyRes.value,
  developerPublicKey: caps.developerPublicKey.value,
});
const check = atRest.a(payload);
if (check.policy !== 'fields' || !check.symmetricKey || !check.userKey || !check.developerPublicKey) {
  console.error('payload self-check failed'); process.exit(1);
}
const cp = require('./main/credential-protection.js');
cp.t();
cp._(check);
if (cp.x().status !== 'ready') { console.error('credential protection not ready', cp.x()); process.exit(1); }

const now = Date.now();
const session = {
  auth: {
    accessToken: 'mock-session-access-token',
    refreshToken: 'mock-session-refresh-token',
    expiresAt: now + 24 * 3600 * 1000,
    domain: 'www.workbuddy.cn',
    tokenType: 'Bearer',
  },
  account: {
    uid: UID,
    type: 'personal',
    nickname: 'Mock User',
    enterpriseId: '',
  },
  accounts: [],
  allAccounts: [],
};
cp._(check);
const filename = 'workbuddy-desktop.info';
const resourceId = `auth/${filename}`;
const codec = cp.v({
  purpose: 'workbuddy-auth-session',
  resourceId,
  onUnavailable: (err, reason) => console.error('codec unavailable:', reason || (err && err.message)),
});
const encoded = codec.encode(session, cp.l);
const authDir = path.join(OUT, 'home/.local/share/CodeBuddyExtension/Data/Public/auth');
fs.mkdirSync(authDir, { recursive: true });
const authPath = path.join(authDir, filename);
fs.writeFileSync(authPath, JSON.stringify(encoded, null, 2), { mode: 0o600 });
console.log(JSON.stringify({
  materialPath,
  keyblobPath,
  authPath,
  authBytes: fs.statSync(authPath).size,
  uid: UID,
  payloadPreview: String(payload).slice(0, 40),
}));

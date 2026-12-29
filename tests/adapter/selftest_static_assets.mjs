#!/usr/bin/env node
// workbuddy-fnos-web 项目原创实现，以 MIT 许可发布。
//
// adapter/server.mjs 静态资源 gzip + ETag/304 处理自测：
// 直接从 server.mjs 提取静态资源处理代码段，在本地 HTTP 服务上验证：
//   - Accept-Encoding: gzip 时返回压缩体且可还原
//   - 带 If-None-Match 时返回 304 且无响应体
//   - 不带 Accept-Encoding 时返回明文体
//   - HEAD 请求只返回头
//
// 用法：node tests/adapter/selftest_static_assets.mjs

import assert from 'node:assert/strict';
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import zlib from 'node:zlib';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const serverFile = path.resolve(here, '../../fpk/patched/app/adapter/server.mjs');
const source = fs.readFileSync(serverFile, 'utf8');
const startMarker = '// 4.x 静态资源内容协商：gzip 压缩 + ETag/304 缓存校验';
// 第二行注释以实际代码为准，用函数名定位更稳。
const codeStart = source.indexOf('const gzipAsync = promisify(zlib.gzip);');
const codeEnd = source.indexOf('const { WebSocketServer } =');
assert.ok(codeStart > 0 && codeEnd > codeStart, '无法在 server.mjs 中定位静态资源处理代码');
assert.ok(source.indexOf(startMarker) > 0, 'server.mjs 缺少静态资源处理注释标记');
const snippet = source.slice(codeStart, codeEnd);
const MIME_TYPES = {
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.png': 'image/png',
};
function writeLog() {}
const helpers = new Function(
  'fs', 'fsp', 'path', 'zlib', 'promisify', 'MIME_TYPES', 'writeLog',
  `${snippet}\nreturn { serveStaticAsset, staticEtagOf };`,
)(fs, fsp, path, zlib, promisify, MIME_TYPES, writeLog);

function request(port, { method = 'GET', headers = {} } = {}) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, path: '/big.js', method, headers }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve({ statusCode: res.statusCode, headers: res.headers, body: Buffer.concat(chunks) }));
    });
    req.on('error', reject);
    req.end();
  });
}

const tmp = await fsp.mkdtemp(path.join(os.tmpdir(), 'wb-static-assets-'));
const target = path.join(tmp, 'big.js');
const content = '/* gzip test */\n' + 'console.log("hello static asset");\n'.repeat(3000);
await fsp.writeFile(target, content);
const fileStat = await fsp.stat(target);
const server = http.createServer(async (req, res) => {
  try {
    await helpers.serveStaticAsset(req, res, target, fileStat, 'test');
  } catch (err) {
    res.writeHead(500);
    res.end(String(err));
  }
});
await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const { port } = server.address();
try {
  const gz = await request(port, { headers: { 'Accept-Encoding': 'gzip, deflate, br', 'If-None-Match': '' } });
  assert.equal(gz.statusCode, 200, 'gzip 请求应返回 200');
  assert.equal(gz.headers['content-encoding'], 'gzip', '应返回 Content-Encoding: gzip');
  assert.equal(gz.headers['vary'], 'Accept-Encoding', '应返回 Vary: Accept-Encoding');
  assert.equal(gz.headers['cache-control'], 'no-cache', '应保留 Cache-Control: no-cache');
  assert.equal(gz.headers['content-type'], 'text/javascript; charset=utf-8', 'Content-Type 应正确');
  const etag = gz.headers.etag;
  assert.ok(etag && /^W\/"[0-9a-f]+-[0-9a-f]+"$/.test(etag), '应返回弱 ETag');
  assert.equal(zlib.gunzipSync(gz.body).toString('utf8'), content, 'gzip 体应能还原原文');
  assert.equal(Number(gz.headers['content-length']), gz.body.length, 'Content-Length 应为压缩后长度');

  const notModified = await request(port, { headers: { 'Accept-Encoding': 'gzip', 'If-None-Match': etag } });
  assert.equal(notModified.statusCode, 304, '带 If-None-Match 应返回 304');
  assert.equal(notModified.body.length, 0, '304 不应有响应体');

  const plain = await request(port);
  assert.equal(plain.statusCode, 200, '无 Accept-Encoding 应返回 200');
  assert.equal(plain.headers['content-encoding'], undefined, '无 Accept-Encoding 不应压缩');
  assert.equal(plain.body.toString('utf8'), content, '明文体应与原文一致');
  assert.equal(Number(plain.headers['content-length']), Buffer.byteLength(content), '明文 Content-Length 应正确');

  const head = await request(port, { method: 'HEAD', headers: { 'Accept-Encoding': 'gzip' } });
  assert.equal(head.statusCode, 200, 'HEAD 应返回 200');
  assert.equal(head.headers['content-encoding'], 'gzip', 'HEAD 应反映压缩头的协商结果');
  assert.equal(head.body.length, 0, 'HEAD 不应有响应体');

  console.log('全部通过（adapter 静态资源 gzip/ETag 自测）');
} finally {
  await new Promise((resolve) => server.close(resolve));
  await fsp.rm(tmp, { recursive: true, force: true });
}

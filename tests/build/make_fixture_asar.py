#!/usr/bin/env python3
"""Build a tiny valid Electron asar fixture for tests (no external deps)."""
import json
import struct
import sys
from pathlib import Path

FILES = {
    "package.json": json.dumps({"name": "workbuddy", "version": "5.11.8"}).encode(),
    "renderer/index.html": b"<!doctype html><title>fixture</title>",
    "renderer/assets/dist-fixture.js": b"export{useInRouterContext as C,MemoryRouter as a};\n",
    "renderer/assets/renderer-fixture.js": (
        b"function createExtensionFederationHost(e){"
        b"class ExtensionErrorBoundary extends e.Component{}"
        b"return a(_.component,d??{})}\n"
        b"let d=g.get(e);if(d){if(d.until>o()){if(!methodsSupport(d.allowedMethods,e,t))"
        b"throw new f(c.METHOD_UNKNOWN,`Extension Local RPC method is unavailable: ${e}/${t}`);"
        b"return s?.(),checkDemand(),invokeHostFallback(e,t,r,d.fallbackToken,d.fallbackResultVersion,"
        b"void 0,n(l?.diagnostics))}g.delete(e)}\n"
    ),
    "renderer/assets/lexiang-fixture.js": (
        b"let t=(await r.getProductConfiguration?.())?.privateHost?.lexiangHost;"
        b"!e&&t&&l(M(t))\n"
    ),
    "renderer/assets/auth-fixture.js": (
        b"(0,g.useEffect)(()=>{let e=c.current;if(!e||!u||!s)return;"
        b"let t=document.createElement(`webview`);return t.setAttribute(`src`,s),"
        b"t.className=`lexiang-auth-webview`,e.appendChild(t),"
        b"()=>{t.parentNode===e&&e.removeChild(t)}},[u,s])\n"
    ),
    "renderer/assets/src-fixture.js": (
        b"St=(0,Q.useCallback)((e,n)=>{if(ut.current.has(e)){mt(r=>{let i=r[e]??3,a=nextVisibleCount(i,n,3);"
        b"return i===a?r:{...r,[e]:a}});return}gt(r=>{\n"
        b"for(let n of e)ut.current.has(n)||r[n]===void 0||(delete r[n],persistGroupVisibleCount(n,5),i=!0)\n"
    ),
    "preload/index.js": b"// fixture preload\n",
    "main/daemon-app-server-entry.js": b"// fixture daemon entry\n",
    "main/daemon-bootstrap.js": b"// fixture bootstrap\n",
    "main/server.js": (
        b"// fixture main server\n"
        b"function resolveMcpOAuthRedirectBase(env = process.env) { return 'fixture'; }\n"
        b"module.exports = { resolveMcpOAuthRedirectBase };\n"
    ),
    "node_modules/@genie/agent-harness/lib/server/agent-harness-server.js": (
        b"// fixture agent-harness server\n"
        b"function validateOutboundMessage(n, e) { const s=Math.min(1e5,e); return s; }\n"
        b"module.exports = { validateOutboundMessage };\n"
    ),
}


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: make_fixture_asar.py <out/app.asar> <unpacked_dir>", file=sys.stderr)
        return 2
    out = Path(sys.argv[1])
    unpacked = Path(sys.argv[2])
    out.parent.mkdir(parents=True, exist_ok=True)
    unpacked.mkdir(parents=True, exist_ok=True)
    (unpacked / "native-fixture.bin").write_bytes(b"fixture unpacked native\x00")

    header = {"files": {}}
    payload = bytearray()
    for rel, data in FILES.items():
        node = header
        parts = rel.split("/")
        for part in parts[:-1]:
            node = node["files"].setdefault(part, {"files": {}})
        node["files"][parts[-1]] = {"size": len(data), "offset": str(len(payload))}
        payload.extend(data)
    header["files"]["native-fixture.bin"] = {"size": 1, "unpacked": True}
    # Mark the unpacked fixture in the header too
    header["files"]["native-fixture.bin"] = {"size": 1, "unpacked": True}
    # Keep header valid JSON (the unpacked file lives beside app.asar.unpacked)
    # Note: asar_extract.py skips unpacked entries; build script copies unpacked dir.
    # Place native entry at root so merge produces runtime/native-fixture.bin.
    # (we don't need a matching raw payload for unpacked)
    json_bytes = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode()
    header_size = 8 + len(json_bytes)
    with out.open("wb") as fh:
        fh.write(struct.pack("<II", 4, header_size))
        fh.write(struct.pack("<II", header_size - 4, len(json_bytes)))
        fh.write(json_bytes)
        fh.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

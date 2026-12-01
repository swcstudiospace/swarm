// Proving test for WB-02 row W-06 (web/serve.mjs: the lexical 403 must carry the isolation headers) and
// drift guards for W-15 (the request keys in component-loader.mjs REQUEST_KEYS against the schema's
// `required` list and the Snapshot interface in gsd-core.d.ts; the schema's `properties` are covered by
// snapshot-schema.test.mjs).
//
// W-06: GET /%2F decodes to "//", which normalize() collapses to "/", so resolve() returns the web/
// directory itself. That fails the `here + sep` containment check and takes the 403 branch. Before the
// fix that branch wrote no isolation headers.
//
// Run: node --test web/quality-L21.test.mjs

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { request as httpRequest } from "node:http";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const { startServer } = await import("./serve.mjs");

// Raw request: the path is sent exactly as given, without client-side URL normalisation.
function rawRequest(base, path, method = "GET") {
  const { hostname, port } = new URL(base);
  return new Promise((resolve, reject) => {
    const req = httpRequest({ host: hostname, port, path, method }, (res) => {
      res.resume();
      res.on("end", () => resolve({ status: res.statusCode, headers: res.headers }));
    });
    req.on("error", reject);
    req.end();
  });
}

async function closeServer(server) {
  await new Promise((resolve) => {
    server.close(resolve);
    server.closeAllConnections?.();
  });
}

test("W-06 isolated 403 from a path that normalizes to the web root carries the isolation headers", async () => {
  const { server, url } = await startServer({ isolated: true, port: 0 });
  try {
    for (const path of ["/%2F", "/..%2F"]) {
      const { status, headers } = await rawRequest(url, path);
      assert.equal(status, 403, `${path} must be refused`);
      assert.equal(headers["cross-origin-opener-policy"], "same-origin", `${path} lacks COOP`);
      assert.equal(headers["cross-origin-embedder-policy"], "require-corp", `${path} lacks COEP`);
      assert.equal(headers["cross-origin-resource-policy"], "same-origin", `${path} lacks CORP`);
    }
  } finally {
    await closeServer(server);
  }
});

// The loader's guest is fetched from file: URLs, which Node 24's fetch does not support.
const originalFetch = globalThis.fetch;
globalThis.fetch = async (input, init) => {
  const href = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
  if (!href.startsWith("file:")) return originalFetch(input, init);
  const bytes = await readFile(fileURLToPath(href));
  return new Response(bytes, { headers: { "content-type": "application/wasm" } });
};

const { REQUEST_KEYS } = await import("./component-loader.mjs");
const schema = JSON.parse(await readFile(new URL("./snapshot-schema.json", import.meta.url), "utf8"));
const dts = await readFile(new URL("./gsd-core.d.ts", import.meta.url), "utf8");

test("W-15 schema required keys are the request keys minus the history key", () => {
  assert.deepEqual(
    [...schema.required].sort(),
    REQUEST_KEYS.filter((key) => key !== "history").sort(),
  );
});

test("W-15 gsd-core.d.ts Snapshot declares exactly the request keys", () => {
  const block = dts.match(/export interface Snapshot \{([\s\S]*?)\n\}/);
  assert.ok(block, "gsd-core.d.ts must declare export interface Snapshot");
  const declared = [...block[1].matchAll(/^\s+([A-Za-z_]\w*)\??:/gm)].map((match) => match[1]).sort();
  assert.ok(declared.includes("history"), "the field parser must see the optional history field");
  assert.deepEqual(declared, [...REQUEST_KEYS].sort());
});

// --- n3 quality bar hardening (SPE-41934): rejected inputs fail closed with
// isolation headers intact (secure default on every error path).
test("W-06 malformed percent-escape fails closed as 400 with isolation headers", async () => {
  const { server, url } = await startServer({ isolated: true, port: 0 });
  try {
    // decodeURIComponent("%E0%A4%A") throws URIError: truncated UTF-8 sequence.
    const { status, headers } = await rawRequest(url, "/%E0%A4%A");
    assert.equal(status, 400, "malformed escape must be refused");
    assert.equal(headers["cross-origin-opener-policy"], "same-origin", "400 lacks COOP");
    assert.equal(headers["cross-origin-embedder-policy"], "require-corp", "400 lacks COEP");
    assert.equal(headers["cross-origin-resource-policy"], "same-origin", "400 lacks CORP");
  } finally {
    await closeServer(server);
  }
});

test("W-06 non-GET method fails closed as 405 with Allow and isolation headers", async () => {
  const { server, url } = await startServer({ isolated: true, port: 0 });
  try {
    const { status, headers } = await rawRequest(url, "/", "POST");
    assert.equal(status, 405, "POST must be refused");
    assert.match(headers.allow ?? "", /GET, HEAD/, "405 must advertise Allow");
    assert.equal(headers["cross-origin-opener-policy"], "same-origin", "405 lacks COOP");
    assert.equal(headers["cross-origin-embedder-policy"], "require-corp", "405 lacks COEP");
    assert.equal(headers["cross-origin-resource-policy"], "same-origin", "405 lacks CORP");
  } finally {
    await closeServer(server);
  }
});

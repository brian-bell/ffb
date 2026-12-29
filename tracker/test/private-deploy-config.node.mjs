import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const script = fileURLToPath(new URL("../scripts/private-deploy-config.mjs", import.meta.url));
const config = {
  name: "example-worker",
  routes: [{ pattern: "tracker.example.test/*", zone_name: "example.test" }],
  kv_namespaces: [{ binding: "BOARD", id: "example-kv-resource" }],
  d1_databases: [{ binding: "DB", database_id: "example-d1-resource" }],
  secrets: { required: ["FFB_YAHOO_LEAGUE_KEY", "TRACKER_API_KEY"] },
};
const privateValues = [
  "tracker.example.test", "example.test", "example-kv-resource", "example-d1-resource",
];

function invoke(t, args, payload, input) {
  const prefix = fileURLToPath(new URL("../node_modules/.deploy-test-", import.meta.url));
  const dir = mkdtempSync(prefix);
  t.after(() => rmSync(dir, { recursive: true }));
  const path = join(dir, "wrangler.json");
  writeFileSync(path, typeof payload === "string" ? payload : JSON.stringify(payload));
  return spawnSync(process.execPath, [script, ...args], {
    env: { FFB_WRANGLER_CONFIG: path }, encoding: "utf8", input,
  });
}

function rejects(result, message) {
  assert.equal(result.status, 1);
  assert.match(result.stderr, message);
  assert.equal(result.stdout, "");
  for (const value of [...privateValues, "example-secret-value"]) {
    assert.ok(!result.stderr.includes(value));
  }
}

test("release registers the route host, zone, KV and D1 values separately", t => {
  const result = invoke(t, ["--mask"], config);
  assert.equal(result.status, 0, result.stderr);
  const lines = result.stdout.trim().split("\n");
  for (const value of privateValues) assert.ok(lines.includes(`::add-mask::${value}`));
});

test("deploy refuses undeclared or plaintext Worker secrets without leaking values", t => {
  for (const name of config.secrets.required) {
    rejects(invoke(t, [], { ...config, secrets: { required: [name] } }), /secrets\.required/);
    rejects(invoke(t, [], { ...config, vars: { [name]: "example-secret-value" } }), /Worker secrets/);
    rejects(invoke(t, ["--check-secrets"], config, JSON.stringify([{ name }])), /must already have/);
  }
  const bindings = config.secrets.required.map(name => ({ name, type: "secret_text" }));
  const valid = invoke(t, ["--check-secrets"], config, JSON.stringify(bindings));
  assert.equal(valid.status, 0, valid.stderr);
  assert.equal(valid.stdout, "");
});

test("invalid private config names the JSON requirement without echoing input", t => {
  rejects(invoke(t, [], `// example-secret-value\n${JSON.stringify(config)}`), /plain JSON/);
});

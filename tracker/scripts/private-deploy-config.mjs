import { readFileSync } from "node:fs";

const required = ["TRACKER_API_KEY", "FFB_YAHOO_LEAGUE_KEY"];

function checkConfig(config) {
  if (!Array.isArray(config?.secrets?.required) ||
      !required.every(name => config.secrets.required.includes(name))) {
    throw new Error("The private deploy config must list TRACKER_API_KEY and FFB_YAHOO_LEAGUE_KEY in secrets.required.");
  }
  if (required.some(name => Object.hasOwn(config.vars ?? {}, name))) {
    throw new Error("Use Worker secrets for the required bindings, not deploy variables.");
  }
}

function maskDeploymentMetadata(config) {
  const values = new Set([config.name, config.account_id]);
  for (const route of [config.route, ...(config.routes ?? [])]) {
    if (typeof route === "string") values.add(route);
    else if (route) {
      for (const name of ["pattern", "zone_id", "zone_name"]) values.add(route[name]);
    }
    const pattern = typeof route === "string" ? route : route?.pattern;
    if (pattern) values.add(pattern.replace(/^https?:\/\//, "").split("/")[0]);
  }
  for (const { id, preview_id } of config.kv_namespaces ?? []) {
    values.add(id).add(preview_id);
  }
  for (const { database_id, preview_database_id, database_name } of config.d1_databases ?? []) {
    values.add(database_id).add(preview_database_id).add(database_name);
  }
  for (const value of values) {
    if (typeof value !== "string" || !value.trim()) continue;
    const escaped = value.trim().replaceAll("%", "%25").replaceAll("\r", "%0D").replaceAll("\n", "%0A");
    process.stdout.write(`::add-mask::${escaped}\n`);
  }
}

try {
  if (process.argv[2] === "--check-secrets") {
    const bindings = JSON.parse(readFileSync(0, "utf8"));
    if (!Array.isArray(bindings) || !required.every(name => bindings.some(binding => binding.name === name))) {
      throw new Error("The target Worker must already have TRACKER_API_KEY and FFB_YAHOO_LEAGUE_KEY.");
    }
  } else {
    const config = JSON.parse(readFileSync(process.env.FFB_WRANGLER_CONFIG, "utf8"));
    checkConfig(config);
    if (process.argv[2] === "--mask") maskDeploymentMetadata(config);
  }
} catch (error) {
  console.error(error.constructor === Error && !error.code ? error.message : "Cannot validate private deployment inputs.");
  process.exitCode = 1;
}

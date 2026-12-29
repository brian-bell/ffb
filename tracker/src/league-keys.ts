// The league dimension of every KV key. Mirrors config.namespaced_league_key on
// the Python side: "<provider>:<the provider's own league id>".
//
// A league key contains a colon, and KV keys are colon-delimited, so the key is
// percent-encoded before it goes into one. Without that,
// inseason:v2:2026:yahoo:470.l.999999:lineup:3 has two readings.

/** Fictional defaults for local tools and fixtures, not the deployed Worker. */
export const DEFAULT_LEAGUE_KEY = "yahoo:470.l.999999";

/** Percent-encode a league key so it occupies exactly one KV key segment. */
export function leagueSlug(leagueKey: string): string {
  return encodeURIComponent(leagueKey);
}

/** The namespaced league key for a bundle's source and its own raw league key. */
export function namespacedLeagueKey(source: string, leagueKey: string): string {
  const provider = source === "yahoo" || source === "fixture" ? "yahoo" : source;
  const key = leagueKey ?? "";
  if (!provider) return key;
  return key.startsWith(`${provider}:`) ? key : `${provider}:${key}`;
}

export interface LeagueDefaultsEnv {
  FFB_YAHOO_LEAGUE_KEY?: string;
}

export function configuredDefaultLeague(env: LeagueDefaultsEnv): string | null {
  const key = env.FFB_YAHOO_LEAGUE_KEY?.trim().replace(/^yahoo:/, "");
  return key && /^\d+\.l\.\d+$/.test(key) ? `yahoo:${key}` : null;
}

/**
 * Resolve a `?league=` query parameter.
 *
 * Absent means the default league, which is what the v1 keys held, so existing
 * callers keep reading their own data. An empty or blank value is a caller
 * mistake rather than an omission, so it is rejected instead of defaulted.
 */
export function leagueFromParam(value: string | null, defaultLeague: string | null = null): string | null {
  if (value === null) return defaultLeague;
  const trimmed = value.trim();
  return trimmed === "" ? null : trimmed;
}

/** True when v1 (single-league) keys may serve this league's reads. */
export function isDefaultLeague(leagueKey: string, defaultLeague: string | null): boolean {
  return leagueKey === defaultLeague;
}

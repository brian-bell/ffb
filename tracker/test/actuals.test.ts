import { describe, expect, it } from "vitest";
import { SELF, env } from "cloudflare:test";
import fixtureJson from "./fixtures/weekly-actuals.json";
import {
  actualsKey,
  actualsKeyV1,
  actualsLeagueKey,
  actualsReadKeys,
  parseActuals,
  type WeeklyActualsBundle,
} from "../src/actuals";
import { DEFAULT_LEAGUE_KEY } from "../src/league-keys";

const KEY = "test-secret-key";
const fixture = fixtureJson as Record<string, unknown>;

function bearer(key: string): HeadersInit {
  return { Authorization: `Bearer ${key}` };
}

describe("parseActuals", () => {
  it("accepts the closed v2 fixture", () => {
    const parsed = parseActuals(fixture, { season: 2024 });
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.bundle.league.week).toBe(1);
    expect(parsed.bundle.players).toHaveLength(1);
  });

  it("rejects an unknown key and a season mismatch", () => {
    expect(parseActuals({ ...fixture, extra: true }, { season: 2024 }).ok).toBe(false);
    expect(parseActuals(fixture, { season: 2026 }).ok).toBe(false);
  });

  function sleeperByeBundle(): Record<string, unknown> {
    return {
      schema_version: 2,
      source: "sleeper",
      synced_at: "2026-12-16T16:00:00Z",
      league: {
        league_id: "1000000000000000042",
        league_key: "sleeper:1000000000000000042",
        name: "Harbor After Hours",
        season: 2026,
        week: 15,
        num_teams: 4,
      },
      matchups: [
        {
          matchup_id: "1",
          week: 15,
          teams: [
            { team_key: "sleeper:1000000000000000042.t.6", points: 132.88 },
            { team_key: "sleeper:1000000000000000042.t.11", points: 111.6 },
          ],
        },
      ],
      players: [
        {
          native_id: "r6",
          native_player_key: "sleeper:r6",
          name: "Paired Starter",
          team_key: "sleeper:1000000000000000042.t.6",
          selected_position: "QB",
          points: 20,
        },
        {
          native_id: "r11",
          native_player_key: "sleeper:r11",
          name: "Paired Opponent",
          team_key: "sleeper:1000000000000000042.t.11",
          selected_position: "QB",
          points: 18,
        },
        {
          native_id: "r1",
          native_player_key: "sleeper:r1",
          name: "Bye Starter",
          team_key: "sleeper:1000000000000000042.t.1",
          selected_position: "QB",
          points: 10,
        },
        {
          native_id: "r7",
          native_player_key: "sleeper:r7",
          name: "Other Bye",
          team_key: "sleeper:1000000000000000042.t.7",
          selected_position: "QB",
          points: 12,
        },
      ],
    };
  }

  it("accepts a Sleeper bye-week bundle", () => {
    const parsed = parseActuals(sleeperByeBundle(), { season: 2026 });
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.bundle.matchups).toHaveLength(1);
    expect(parsed.bundle.players).toHaveLength(4);
  });

  it("accepts a Yahoo or fixture bundle with unpaired teams", () => {
    for (const source of ["yahoo", "fixture"]) {
      const parsed = parseActuals({ ...sleeperByeBundle(), source }, { season: 2026 });
      expect(parsed.ok).toBe(true);
    }
  });

  it("rejects a Sleeper bye-week bundle missing a team, with an extra team, or with no matchups", () => {
    const missing = sleeperByeBundle();
    missing.players = (missing.players as Array<Record<string, unknown>>).filter(
      (row) => row.team_key !== "sleeper:1000000000000000042.t.7",
    );
    expect(parseActuals(missing, { season: 2026 }).ok).toBe(false);

    const extra = sleeperByeBundle();
    (extra.players as Array<Record<string, unknown>>).push({
      native_id: "extra",
      native_player_key: "sleeper:extra",
      name: "Unknown",
      team_key: "sleeper:1000000000000000042.t.99",
      selected_position: "BN",
      points: 0,
    });
    expect(parseActuals(extra, { season: 2026 }).ok).toBe(false);

    const empty = sleeperByeBundle();
    empty.matchups = [];
    expect(parseActuals(empty, { season: 2026 }).ok).toBe(false);
  });

  function yahooWeek16Bundle(): Record<string, unknown> {
    const paired: Array<[string, string, string, number, number]> = [
      ["1", "470.l.999999.t.1", "470.l.999999.t.2", 116.9, 109.3],
      ["2", "470.l.999999.t.3", "470.l.999999.t.4", 101.2, 98.4],
      ["3", "470.l.999999.t.5", "470.l.999999.t.6", 120, 88.1],
      ["4", "470.l.999999.t.7", "470.l.999999.t.8", 95.5, 90],
    ];
    return {
      schema_version: 2,
      source: "yahoo",
      synced_at: "2026-12-23T16:00:00Z",
      league: {
        league_id: "999999",
        league_key: "470.l.999999",
        name: "Harbor League",
        season: 2026,
        week: 16,
        num_teams: 10,
      },
      matchups: paired.map(([matchupId, home, away, homePoints, awayPoints]) => ({
        matchup_id: matchupId,
        week: 16,
        teams: [
          { team_key: home, points: homePoints },
          { team_key: away, points: awayPoints },
        ],
      })),
      players: Array.from({ length: 10 }, (_, index) => ({
        native_id: `p${index + 1}`,
        native_player_key: `470.p.p${index + 1}`,
        name: `Player ${index + 1}`,
        team_key: `470.l.999999.t.${index + 1}`,
        selected_position: "QB",
        points: 10,
      })),
    };
  }

  it("accepts a Yahoo Week 16-style bundle with two unpaired teams", () => {
    const parsed = parseActuals(yahooWeek16Bundle(), { season: 2026 });
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.bundle.matchups).toHaveLength(4);
    expect(parsed.bundle.players).toHaveLength(10);
    const paired = new Set(parsed.bundle.matchups.flatMap((matchup) => matchup.teams.map((team) => team.team_key)));
    const covered = new Set([...paired, ...parsed.bundle.players.map((row) => row.team_key)]);
    expect(paired.size).toBe(8);
    expect(covered.size).toBe(10);
  });

  it("rejects a Yahoo bye-week bundle that is missing a team, has an extra team, duplicates a paired team, has no matchups, or has too many matchups", () => {
    const missing = yahooWeek16Bundle();
    missing.players = (missing.players as Array<Record<string, unknown>>).filter(
      (row) => row.team_key !== "470.l.999999.t.10",
    );
    expect(parseActuals(missing, { season: 2026 }).ok).toBe(false);

    const extra = yahooWeek16Bundle();
    (extra.players as Array<Record<string, unknown>>).push({
      native_id: "extra",
      native_player_key: "470.p.extra",
      name: "Unknown",
      team_key: "470.l.999999.t.99",
      selected_position: "BN",
      points: 0,
    });
    expect(parseActuals(extra, { season: 2026 }).ok).toBe(false);

    const duplicate = yahooWeek16Bundle();
    ((duplicate.matchups as Array<{ teams: Array<{ team_key: string }> }>)[1]!.teams[0]!).team_key =
      "470.l.999999.t.1";
    expect(parseActuals(duplicate, { season: 2026 }).ok).toBe(false);

    const empty = yahooWeek16Bundle();
    empty.matchups = [];
    expect(parseActuals(empty, { season: 2026 }).ok).toBe(false);

    const tooMany = yahooWeek16Bundle();
    (tooMany.matchups as Array<Record<string, unknown>>).push(
      {
        matchup_id: "5",
        week: 16,
        teams: [
          { team_key: "470.l.999999.t.9", points: 80 },
          { team_key: "470.l.999999.t.10", points: 70 },
        ],
      },
      {
        matchup_id: "6",
        week: 16,
        teams: [
          { team_key: "470.l.999999.t.11", points: 60 },
          { team_key: "470.l.999999.t.12", points: 50 },
        ],
      },
    );
    expect(parseActuals(tooMany, { season: 2026 }).ok).toBe(false);
  });
});

describe("Worker /api/actuals", () => {
  it("rejects a missing key (401)", async () => {
    const res = await SELF.fetch("https://x/api/actuals", {
      method: "POST",
      body: JSON.stringify(fixture),
    });
    expect(res.status).toBe(401);
  });

  it("rejects a wrong key (401)", async () => {
    const res = await SELF.fetch("https://x/api/actuals", {
      method: "POST",
      headers: bearer("nope"),
      body: JSON.stringify(fixture),
    });
    expect(res.status).toBe(401);
  });

  it("rejects a closed-schema violation (400)", async () => {
    const res = await SELF.fetch("https://x/api/actuals", {
      method: "POST",
      headers: { ...bearer(KEY), "content-type": "application/json" },
      body: JSON.stringify({ ...fixture, schema_version: 3 }),
    });
    expect(res.status).toBe(400);
    expect(await res.json()).toMatchObject({ error: "invalid_actuals" });
  });

  it("stores a valid bundle in KV and returns it on GET", async () => {
    const posted = await SELF.fetch("https://x/api/actuals", {
      method: "POST",
      headers: { ...bearer(KEY), "content-type": "application/json" },
      body: JSON.stringify(fixture),
    });
    expect(posted.status).toBe(200);
    const league = actualsLeagueKey(fixture as unknown as WeeklyActualsBundle);
    expect(league).toBe("yahoo:1.l.sit");
    expect(await posted.json()).toEqual({
      ok: true,
      season: 2024,
      week: 1,
      players: 1,
      matchups: 1,
      key: actualsKey(2024, 1, league),
    });
    expect(await env.BOARD.get(actualsKeyV1(2024, 1))).toBeNull();

    const missing = await SELF.fetch("https://x/api/actuals?season=2024&week=2", {
      headers: bearer(KEY),
    });
    expect(missing.status).toBe(404);

    const unnamed = await SELF.fetch("https://x/api/actuals?season=2024&week=1", {
      headers: bearer(KEY),
    });
    expect(unnamed.status).toBe(404);

    const loaded = await SELF.fetch(
      `https://x/api/actuals?season=2024&week=1&league=${encodeURIComponent(league)}`,
      { headers: bearer(KEY) },
    );
    expect(loaded.status).toBe(200);
    expect(await loaded.json()).toEqual(fixture);
  });

  it("serves an unpartitioned v1 blob as the default league and prefers a v2 write", async () => {
    await env.BOARD.put(actualsKeyV1(2026, 2), JSON.stringify({ legacy: true }));
    const legacy = await SELF.fetch("https://x/api/actuals?season=2026&week=2", {
      headers: bearer(KEY),
    });
    expect(legacy.status).toBe(200);
    expect(await legacy.json()).toEqual({ legacy: true });

    const sleeperOnly = await SELF.fetch(
      "https://x/api/actuals?season=2026&week=2&league=sleeper%3A1000000000000000042",
      { headers: bearer(KEY) },
    );
    expect(sleeperOnly.status).toBe(404);

    const bundle = structuredClone(fixture) as unknown as WeeklyActualsBundle;
    bundle.source = "yahoo";
    bundle.league = { ...bundle.league, league_id: "999999", league_key: "470.l.999999", season: 2026, week: 2 };
    bundle.matchups = bundle.matchups.map((matchup) => ({ ...matchup, week: 2 }));
    const posted = await SELF.fetch("https://x/api/actuals", {
      method: "POST",
      headers: { ...bearer(KEY), "content-type": "application/json" },
      body: JSON.stringify(bundle),
    });
    expect(posted.status).toBe(200);
    expect(await posted.json()).toMatchObject({ key: actualsKey(2026, 2, DEFAULT_LEAGUE_KEY) });
    const current = await SELF.fetch("https://x/api/actuals?season=2026&week=2", {
      headers: bearer(KEY),
    });
    expect(current.status).toBe(200);
    expect(await current.json()).toMatchObject({ source: "yahoo", league: { week: 2 } });
  });

  it("keeps a Sleeper bundle out of the Yahoo slot", async () => {
    const bundle = structuredClone(fixture) as unknown as WeeklyActualsBundle;
    bundle.source = "sleeper";
    bundle.league = {
      ...bundle.league,
      league_id: "1000000000000000042",
      league_key: "sleeper:1000000000000000042",
    };
    const sleeper = "sleeper:1000000000000000042";
    const posted = await SELF.fetch("https://x/api/actuals", {
      method: "POST",
      headers: { ...bearer(KEY), "content-type": "application/json" },
      body: JSON.stringify(bundle),
    });
    expect(posted.status).toBe(200);
    expect(await posted.json()).toMatchObject({ key: actualsKey(2024, 1, sleeper) });

    const loaded = await SELF.fetch(
      `https://x/api/actuals?season=2024&week=1&league=${encodeURIComponent(sleeper)}`,
      { headers: bearer(KEY) },
    );
    expect(loaded.status).toBe(200);
    expect(await loaded.json()).toMatchObject({ source: "sleeper" });

    const yahoo = await SELF.fetch("https://x/api/actuals?season=2024&week=1", {
      headers: bearer(KEY),
    });
    expect(yahoo.status).toBe(404);
  });

  it("rejects a blank league and a league that disagrees with the bundle", async () => {
    const blank = await SELF.fetch("https://x/api/actuals?season=2024&week=1&league=%20", {
      headers: bearer(KEY),
    });
    expect(blank.status).toBe(400);
    expect(await blank.json()).toMatchObject({ error: "invalid_request" });

    const mismatch = await SELF.fetch(
      "https://x/api/actuals?league=sleeper%3A1000000000000000042",
      {
        method: "POST",
        headers: { ...bearer(KEY), "content-type": "application/json" },
        body: JSON.stringify(fixture),
      },
    );
    expect(mismatch.status).toBe(400);
    expect(await mismatch.json()).toMatchObject({ error: "invalid_actuals" });
  });

  it("makes a non-default Yahoo bundle name its slot, then serves it there", async () => {
    const bundle = structuredClone(fixture) as unknown as WeeklyActualsBundle;
    bundle.source = "yahoo";
    bundle.league = { ...bundle.league, league_id: "999999", league_key: "461.l.999999" };
    const stale = "yahoo:461.l.999999";
    const unnamed = await SELF.fetch("https://x/api/actuals", {
      method: "POST",
      headers: { ...bearer(KEY), "content-type": "application/json" },
      body: JSON.stringify(bundle),
    });
    expect(unnamed.status).toBe(400);
    expect(await unnamed.json()).toMatchObject({ error: "invalid_actuals" });
    expect(await env.BOARD.get(actualsKey(2024, 1, stale))).toBeNull();

    const named = await SELF.fetch(`https://x/api/actuals?league=${encodeURIComponent(stale)}`, {
      method: "POST",
      headers: { ...bearer(KEY), "content-type": "application/json" },
      body: JSON.stringify(bundle),
    });
    expect(named.status).toBe(200);
    expect(await named.json()).toMatchObject({ key: actualsKey(2024, 1, stale) });
  });

  it("serves legacy actuals to their historical Yahoo key but not another league", async () => {
    const historicalKey = "461.l.999999";
    const historical = { ...fixture, source: "yahoo", league: {
      ...fixtureJson.league, league_key: historicalKey, league_id: "999999",
    } };
    await env.BOARD.put(actualsKeyV1(historical.league.season, historical.league.week), JSON.stringify(historical));
    const url = `https://x/api/actuals?season=${historical.league.season}&week=${historical.league.week}`;
    const read = (key: string) => SELF.fetch(`${url}&league=${encodeURIComponent(key)}`, { headers: bearer(KEY) });
    const prior = await read(`yahoo:${historicalKey}`);
    expect(prior.status).toBe(200);
    expect(await prior.json()).toEqual(historical);
    expect((await read("yahoo:470.l.999998")).status).toBe(404);
    expect((await read("sleeper:1000000000000000042")).status).toBe(404);
  });

  it("rejects GET without season and week (400)", async () => {
    const res = await SELF.fetch("https://x/api/actuals", { headers: bearer(KEY) });
    expect(res.status).toBe(400);
  });

  it("rejects an unknown method (405)", async () => {
    const res = await SELF.fetch("https://x/api/actuals", {
      method: "PUT",
      headers: bearer(KEY),
    });
    expect(res.status).toBe(405);
  });
});

describe("actualsReadKeys", () => {
  it("falls back to v1 only for Yahoo leagues", () => {
    expect(actualsReadKeys(2026, 2, DEFAULT_LEAGUE_KEY)).toEqual([
      actualsKey(2026, 2, DEFAULT_LEAGUE_KEY),
      actualsKeyV1(2026, 2),
    ]);
    expect(actualsReadKeys(2025, 2, "yahoo:461.l.999999")).toEqual([
      actualsKey(2025, 2, "yahoo:461.l.999999"),
      actualsKeyV1(2025, 2),
    ]);
    expect(actualsReadKeys(2026, 2, "sleeper:1000000000000000042")).toEqual([
      actualsKey(2026, 2, "sleeper:1000000000000000042"),
    ]);
  });
});

describe("parseActuals schema-v1 back-compat shim", () => {
  function v1Actuals(extra: Record<string, unknown> = {}): Record<string, unknown> {
    const data = structuredClone(fixture);
    data.schema_version = 1;
    data.players = (data.players as Array<Record<string, unknown>>).map((player) => {
      const { native_id, native_player_key, ...rest } = player;
      return { ...rest, yahoo_player_id: native_id, yahoo_player_key: native_player_key, ...extra };
    });
    return data;
  }

  it("upgrades a v1 payload's identity fields to the v2 spelling", () => {
    const parsed = parseActuals(v1Actuals(), { season: 2024 });
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.bundle.schema_version).toBe(2);
    expect(parsed.bundle.players[0]!.native_id).toBeTruthy();
    expect(parsed.bundle.players[0]).not.toHaveProperty("yahoo_player_id");
  });

  it("rejects a payload that mixes v1 and v2 identity fields", () => {
    const parsed = parseActuals(v1Actuals({ native_id: "collide" }), { season: 2024 });
    expect(parsed.ok).toBe(false);
    if (parsed.ok) return;
    expect(parsed.message).toContain("mix schema-v1 and schema-v2");
  });
});

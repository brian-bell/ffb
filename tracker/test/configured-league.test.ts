import { env } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import worker from "../src/index";
import { actualsKeyV1 } from "../src/actuals";
import { freeAgentsKey } from "../src/free-agents";
import { inseasonKeyV1 } from "../src/inseason";
import { LEAGUE_BUNDLE_KEY } from "../src/league-bundle";
import actuals from "./fixtures/weekly-actuals.json";
import bundle from "./fixtures/league-bundle.json";
import freeAgents from "./fixtures/free-agents.json";
import lineup from "./fixtures/inseason/lineup.json";

const key = "yahoo:470.l.999998";
const other = "yahoo:470.l.999999";
const request = (path: string) => worker.fetch(
  new Request(`https://tracker.example.test${path}`, {
    headers: { Authorization: `Bearer ${env.TRACKER_API_KEY}` },
  }),
  { ...env, ASSETS: {} as Fetcher, FFB_YAHOO_LEAGUE_KEY: key },
);
const named = (path: string, league: string) => `${path}${path.includes("?") ? "&" : "?"}league=${encodeURIComponent(league)}`;

// Keep these bindings different from the example so omitting the runtime key
// anywhere in a route changes the observed response.
describe("configured Yahoo partition", () => {
  it("serves the legacy bundle only to the configured default", async () => {
    await env.BOARD.put(LEAGUE_BUNDLE_KEY, JSON.stringify(bundle));
    const path = "/api/league/bundle";
    expect(await (await request(path)).json()).toEqual(bundle);
    expect((await request(named(path, other))).status).toBe(404);
  });

  it("serves legacy actuals to the configured default, not an unrelated league", async () => {
    const { season, week } = actuals.league;
    await env.BOARD.put(actualsKeyV1(season, week), JSON.stringify(actuals));
    const path = `/api/actuals?season=${season}&week=${week}`;
    expect(await (await request(path)).json()).toEqual(actuals);
    expect((await request(named(path, other))).status).toBe(404);
  });

  it("reads free agents from the configured partition", async () => {
    const { season } = freeAgents.league;
    await env.BOARD.put(freeAgentsKey(season, key), JSON.stringify(freeAgents));
    const path = `/api/free-agents?season=${season}`;
    expect(await (await request(path)).json()).toEqual(freeAgents);
    expect((await request(named(path, other))).status).toBe(404);
  });

  it("lists and reads legacy lineup reports only in the configured partition", async () => {
    await env.BOARD.put(inseasonKeyV1(lineup.season, "lineup", lineup.week), JSON.stringify(lineup));
    const path = `/api/inseason?season=${lineup.season}&week=${lineup.week}`;
    expect(await (await request(path)).json()).toMatchObject({
      league_key: key, weeks: [lineup.week], cards: { lineup: { envelope: lineup } },
    });
    expect(await (await request(named(path, other))).json()).toMatchObject({
      league_key: other, weeks: [], cards: { lineup: { envelope: null } },
    });
  });

  it.each([null, "not-a-provider-key"])("rejects league reads without a usable binding (%s)", async (binding) => {
    const response = await worker.fetch(new Request("https://tracker.example.test/api/leagues", {
      headers: { Authorization: `Bearer ${env.TRACKER_API_KEY}` },
    }), { ...env, ASSETS: {} as Fetcher, FFB_YAHOO_LEAGUE_KEY: binding ?? undefined });
    expect(response.status).toBe(503);
    expect(await response.json()).toMatchObject({ error: "league_not_configured" });
  });
});

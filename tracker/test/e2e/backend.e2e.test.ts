import { DEFAULT_LEAGUE_KEY } from "../../src/league-keys";
import { beforeEach, describe, expect, it } from "vitest";
import { env } from "cloudflare:test";
import { BOARD_KEY } from "../../src/board";
import {
  INSEASON_KEY_PREFIX_V2,
  inseasonKey,
  type InseasonKind,
} from "../../src/inseason";
import { cardFreshness } from "../../src/inseason-view";
import { leagueBundleKey } from "../../src/league-bundle";

// The e2e fixture league is the mock one, so its bundle lives under its own key.
const E2E_LEAGUE = "yahoo:1.l.mock-1";
const LEAGUE_BUNDLE_KEY = leagueBundleKey(E2E_LEAGUE);
import { initialBoardView, nextBoardView, type BoardViewState } from "../../src/board-view";
import { mockClockState, mockSuggestions } from "../../src/mock-ui";
import { buildPlayerPool } from "../../src/player-pool";
import { playersEquivalent } from "../../src/player-identity";
import actualsFixture from "../fixtures/weekly-actuals.json";
import { api } from "./api-client";
import { actualsKey, actualsLeagueKey, type WeeklyActualsBundle } from "../../src/actuals";
import leagueBundleFixture from "../fixtures/league-bundle.json";

async function liveTableSnapshot() {
  const [drafts, teams, picks] = await Promise.all([
    env.DB.prepare("SELECT * FROM drafts ORDER BY id").all(),
    env.DB.prepare("SELECT * FROM teams ORDER BY draft_id, draft_slot").all(),
    env.DB.prepare("SELECT * FROM picks ORDER BY draft_id, overall_pick").all(),
  ]);
  return {
    drafts: drafts.results,
    teams: teams.results,
    picks: picks.results,
  };
}

describe("generated backend contract", () => {
  beforeEach(async () => {
    await env.BOARD.put(BOARD_KEY, env.E2E_BOARD_JSON);
    await env.BOARD.delete(LEAGUE_BUNDLE_KEY);
  });

  it("accepts a LeagueBundle into KV without touching the board or live draft", async () => {
    const liveBefore = await liveTableSnapshot();
    const boardBefore = await api.getBoard();
    expect(boardBefore.status).toBe(200);

    const missing = await api.getLeagueBundle(E2E_LEAGUE);
    expect(missing.status).toBe(404);

    const accepted = await api.postLeagueBundle(leagueBundleFixture);
    expect(accepted.status).toBe(200);
    expect(accepted.json).toEqual({
      ok: true,
      season: 2024,
      current_week: 1,
      teams: 1,
      players: 0,
      source: "fixture",
      synced_at: "2026-07-22T12:00:00Z",
    });
    expect(accepted.body).not.toContain("Alex");

    const rejected = await api.postLeagueBundle({ ...leagueBundleFixture, extra: "typo" });
    expect(rejected.status).toBe(400);
    expect(rejected.json).toMatchObject({ error: "invalid_bundle" });

    const fetched = await api.getLeagueBundle(E2E_LEAGUE);
    expect(fetched.status).toBe(200);
    expect(fetched.json).toEqual(leagueBundleFixture);
    expect((await api.getBoard()).body).toBe(boardBefore.body);
    expect(await liveTableSnapshot()).toEqual(liveBefore);
    expect(await env.BOARD.get(BOARD_KEY)).toBe(env.E2E_BOARD_JSON);
  });

  it("drives a draft through the real Worker API", async () => {
    const health = await api.health();
    expect(health.status).toBe(200);

    const boardResponse = await api.getBoard();
    expect(boardResponse.status).toBe(200);
    expect(boardResponse.body).toBe(env.E2E_BOARD_JSON);

    const board = boardResponse.json;
    expect(board).toBeDefined();
    if (!board) throw new Error("generated board did not decode");
    const selected = board.players[0];
    expect(selected).toBeDefined();

    const configured = await api.configureDraft({
      name: "E2E League",
      rounds: 2,
      teams: [
        { name: "A", is_user: true },
        { name: "B", is_user: false },
      ],
    });
    expect(configured.status).toBe(200);

    const recorded = await api.recordBoardPlayer(selected.key, 1);
    expect(recorded.status).toBe(201);

    const draftResponse = await api.getDraft();
    expect(draftResponse.status).toBe(200);
    expect(draftResponse.json).toMatchObject({
      revision: 1,
      picks: [
        {
          player_key: selected.key,
          player_name: selected.name,
          player_pos: selected.pos,
          player_team: selected.team,
        },
      ],
      next: { overall_pick: 2, team_name: "B" },
    });
  });

  it("persists a complete snake draft in derived team order", async () => {
    const board = (await api.getBoard()).json;
    expect(board?.players.length).toBeGreaterThanOrEqual(4);
    if (!board) throw new Error("generated board did not decode");
    const players = board.players.slice(0, 4);

    const configured = await api.configureDraft({
      name: "Snake E2E",
      rounds: 2,
      teams: [
        { name: "A", is_user: true },
        { name: "B", is_user: false },
      ],
    });
    expect(configured.status).toBe(200);

    const latestPicks = [];
    const revisions = [];
    for (const [index, player] of players.entries()) {
      const response = await api.recordBoardPlayer(player.key, index + 1);
      expect(response.status).toBe(201);
      latestPicks.push(response.json?.picks.at(-1));
      revisions.push(response.json?.revision);
    }

    expect(latestPicks).toMatchObject([
      { overall_pick: 1, round: 1, round_pick: 1, team_name: "A" },
      { overall_pick: 2, round: 1, round_pick: 2, team_name: "B" },
      { overall_pick: 3, round: 2, round_pick: 1, team_name: "B" },
      { overall_pick: 4, round: 2, round_pick: 2, team_name: "A" },
    ]);
    expect(revisions).toEqual([1, 2, 3, 4]);
    expect((await api.getDraft()).json).toMatchObject({
      revision: 4,
      complete: true,
      next: null,
    });
  });

  it("accepts exactly one of two concurrent stale writes", async () => {
    const board = (await api.getBoard()).json;
    expect(board?.players.length).toBeGreaterThanOrEqual(2);
    if (!board) throw new Error("generated board did not decode");
    await api.configureDraft({
      name: "Race E2E",
      rounds: 2,
      teams: [
        { name: "A", is_user: true },
        { name: "B", is_user: false },
      ],
    });

    const responses = await Promise.all([
      api.recordBoardPlayer(board.players[0].key, 1),
      api.recordBoardPlayer(board.players[1].key, 1),
    ]);

    expect(responses.map(({ status }) => status).sort()).toEqual([201, 409]);
    expect((await api.getDraft()).json).toMatchObject({
      revision: 1,
      picks: [{ overall_pick: 1 }],
      next: { overall_pick: 2 },
    });
  });

  it("preserves pick history while new picks use a republished board", async () => {
    const board = (await api.getBoard()).json;
    expect(board?.players.length).toBeGreaterThanOrEqual(2);
    if (!board) throw new Error("generated board did not decode");
    const originalA = board.players[0];
    const originalB = board.players[1];
    await api.configureDraft({
      name: "Republish E2E",
      rounds: 2,
      teams: [
        { name: "A", is_user: true },
        { name: "B", is_user: false },
      ],
    });
    expect((await api.recordBoardPlayer(originalA.key, 1)).status).toBe(201);

    const republished = structuredClone(board);
    republished.players[0].name = `${originalA.name} changed after pick`;
    republished.players[1].name = `${originalB.name} republished`;
    republished.players[1].team = "NEW";
    await env.BOARD.put(BOARD_KEY, JSON.stringify(republished));

    expect((await api.getDraft()).json?.picks[0]).toMatchObject({
      player_key: originalA.key,
      player_name: originalA.name,
      player_team: originalA.team,
    });

    const second = await api.recordBoardPlayer(originalB.key, 2);
    expect(second.status).toBe(201);
    expect(second.json?.picks[1]).toMatchObject({
      player_key: originalB.key,
      player_name: republished.players[1].name,
      player_team: "NEW",
    });
  });

  it("resets draft state without removing the generated board", async () => {
    const board = (await api.getBoard()).json;
    if (!board) throw new Error("generated board did not decode");
    await api.configureDraft({
      name: "Reset E2E",
      rounds: 1,
      teams: [
        { name: "A", is_user: true },
        { name: "B", is_user: false },
      ],
    });
    expect((await api.recordBoardPlayer(board.players[0].key, 1)).status).toBe(201);

    const reset = await api.resetDraft();
    expect(reset.status).toBe(200);
    expect(reset.json).toEqual({ configured: false, picks: [], revision: 0 });

    const servedBoard = await api.getBoard();
    expect(servedBoard.status).toBe(200);
    expect(servedBoard.body).toBe(env.E2E_BOARD_JSON);
  });

  it("does not mutate a draft when the current board is unreadable", async () => {
    const board = (await api.getBoard()).json;
    if (!board) throw new Error("generated board did not decode");
    await api.configureDraft({
      name: "Unreadable Board E2E",
      rounds: 1,
      teams: [
        { name: "A", is_user: true },
        { name: "B", is_user: false },
      ],
    });

    await env.BOARD.put(BOARD_KEY, "{not-json");
    const malformed = await api.recordBoardPlayer(board.players[0].key, 1);
    expect(malformed.status).toBe(503);
    expect(malformed.json).toMatchObject({ error: "board_unreadable" });

    await env.BOARD.put(BOARD_KEY, JSON.stringify({ ...board, version: 2 }));
    const unsupported = await api.recordBoardPlayer(board.players[0].key, 1);
    expect(unsupported.status).toBe(503);
    expect(unsupported.json).toMatchObject({ error: "board_unreadable" });

    expect((await api.getDraft()).json).toMatchObject({
      configured: true,
      revision: 0,
      picks: [],
      next: { overall_pick: 1 },
    });
  });

  it("drives a suggestion-led isolated mock to completion without changing live state", async () => {
    const board = (await api.getBoard()).json;
    expect(board?.num_teams).toBe(2);
    expect(board?.players.length).toBeGreaterThanOrEqual(4);
    if (!board) throw new Error("generated board did not decode");
    const mockCapacity = board.num_teams * Object.values(board.roster_slots)
      .reduce((total, count) => total + Math.max(0, count), 0);
    const mockBoard = {
      ...board,
      players: [
        ...board.players,
        ...Array.from({ length: mockCapacity }, (_, index) => ({
          ...board.players[0]!,
          key: `e2e-mock-extra-${index}`,
          name: `E2E Mock Extra ${index}`,
          pos: ["QB", "RB", "WR", "TE", "K", "DEF"][index % 6],
          team: `T${index}`,
          rank: board.players.length + index + 1,
          pos_rank: board.players.length + index + 1,
        })),
      ],
    };
    await env.BOARD.put(BOARD_KEY, JSON.stringify(mockBoard));

    await api.configureDraft({
      name: "Live E2E",
      rounds: 2,
      teams: [
        { name: "Alex", is_user: true },
        { name: "Other", is_user: false },
      ],
    });
    expect((await api.recordBoardPlayer(board.players[0]!.key, 1)).status).toBe(201);
    const liveBefore = await api.getDraft();
    const liveRowsBefore = await liveTableSnapshot();

    const created = await api.createMock(1, 8042);
    expect(created.status).toBe(201);
    expect(created.json).toMatchObject({
      mock: { strategy_version: "market-need-v1", variance_preset: "realistic" },
      revision: 0,
      picks: [],
      next: { overall_pick: 1, team_name: "Your team", is_user: true },
    });
    expect((await api.getDraft()).body).toBe(liveBefore.body);
    expect(await liveTableSnapshot()).toEqual(liveRowsBefore);

    const mockUser = created.json?.teams?.find(team => team.is_user)?.name;
    const mockId = created.json?.mock?.id;
    if (!mockId) throw new Error("created mock did not include an ID");
    const advanced = await api.recordMockPlayer(mockId, mockBoard.players[0]!.key, 0);
    expect(advanced.status).toBe(201);
    expect(advanced.json).toMatchObject({
      revision: 3,
      picks: [
        { overall_pick: 1, round: 1, round_pick: 1, source: "user" },
        { overall_pick: 2, round: 1, round_pick: 2, source: "simulated" },
        { overall_pick: 3, round: 2, round_pick: 1, source: "simulated" },
      ],
      next: {
        overall_pick: 4,
        round: 2,
        round_pick: 2,
        team_name: mockUser,
        is_user: true,
      },
    });
    expect((await api.getDraft()).body).toBe(liveBefore.body);
    expect(await liveTableSnapshot()).toEqual(liveRowsBefore);

    const paused = await api.pauseMock(mockId, advanced.json!.revision);
    expect(paused.status).toBe(200);
    expect(paused.json).toMatchObject({
      lifecycle: "paused",
      revision: advanced.json!.revision + 1,
      picks: advanced.json!.picks,
      next: advanced.json!.next,
    });
    expect((await api.getDraft()).body).toBe(liveBefore.body);
    expect(await liveTableSnapshot()).toEqual(liveRowsBefore);

    const refreshed = await api.getCurrentMock();
    expect(refreshed.json).toMatchObject({
      lifecycle: "paused",
      revision: paused.json!.revision,
      picks: advanced.json!.picks,
      next: advanced.json!.next,
    });
    expect((await api.getDraft()).body).toBe(liveBefore.body);
    expect(await liveTableSnapshot()).toEqual(liveRowsBefore);

    const resumed = await api.resumeMock(mockId, paused.json!.revision);
    expect(resumed.json).toMatchObject({
      lifecycle: "active",
      revision: paused.json!.revision + 1,
    });
    expect((await api.getDraft()).body).toBe(liveBefore.body);
    expect(await liveTableSnapshot()).toEqual(liveRowsBefore);

    const undone = await api.undoMock(mockId, resumed.json!.revision);
    expect(undone.json).toMatchObject({
      lifecycle: "active",
      can_undo: false,
      revision: resumed.json!.revision + 1,
      picks: [],
      next: { overall_pick: 1, team_name: mockUser },
    });
    expect((await api.getDraft()).body).toBe(liveBefore.body);
    expect(await liveTableSnapshot()).toEqual(liveRowsBefore);

    const replayed = await api.recordMockPlayer(
      mockId,
      mockBoard.players[0]!.key,
      undone.json!.revision,
    );
    expect(replayed.json?.appended_picks).toEqual(advanced.json?.appended_picks);
    expect((await api.getDraft()).body).toBe(liveBefore.body);
    expect(await liveTableSnapshot()).toEqual(liveRowsBefore);

    const reset = await api.resetMock(mockId, replayed.json!.revision);
    expect(reset.json).toMatchObject({
      lifecycle: "active",
      can_undo: false,
      revision: replayed.json!.revision + 1,
      picks: [],
      next: { overall_pick: 1, team_name: mockUser },
    });
    expect((await api.getDraft()).body).toBe(liveBefore.body);
    expect(await liveTableSnapshot()).toEqual(liveRowsBefore);

    let state = reset.json!;
    let view: BoardViewState = { ...initialBoardView, position: "RB", searchQuery: "mock", visibleLimit: 100 };
    while (!state.complete) {
      const pool = buildPlayerPool(mockBoard.players, state.picks);
      const choices = mockSuggestions({
        board: mockBoard,
        pool,
        picks: state.picks,
        lifecycle: state.lifecycle!,
        next: state.next ?? null,
        user_slot: state.mock!.user_slot,
      });
      expect(choices).toHaveLength(Math.min(3, choices.length));
      expect(choices[0]).toBeDefined();
      expect(state.next).toMatchObject({ is_user: true });

      view = nextBoardView(view, { type: "playerSelected", key: choices[0]!.key });
      const beforeRevision = state.revision;
      const beforePickCount = state.picks.length;
      const transition = await api.recordMockPlayer(mockId, choices[0]!.key, state.revision);
      expect(transition.status).toBe(201);
      state = transition.json!;
      expect(state.appended_picks?.[0]).toMatchObject({ source: "user", player_key: choices[0]!.key });
      expect(state.appended_picks?.slice(1).every((pick) => pick.source === "simulated")).toBe(true);
      expect(state.picks.length - beforePickCount).toBe(state.appended_picks!.length);
      expect(state.revision - beforeRevision).toBe(state.appended_picks!.length);
      expect(state.board).toEqual(mockBoard);

      view = nextBoardView(view, { type: "pickRecorded" });
      expect(view).toMatchObject({
        position: "RB", searchQuery: "", selectedKey: null, pickToolsExpanded: false, visibleLimit: 100,
      });
      const refreshedPool = buildPlayerPool(mockBoard.players, state.picks);
      expect(refreshedPool.search("mock").every((player) =>
        state.picks.every((pick) => !playersEquivalent(player, {
          key: pick.player_key, name: pick.player_name, pos: pick.player_pos, team: pick.player_team,
        }))
      )).toBe(true);
      const refreshedSuggestions = mockSuggestions({
        board: mockBoard, pool: refreshedPool, picks: state.picks,
        lifecycle: state.lifecycle!, next: state.next ?? null, user_slot: state.mock!.user_slot,
      });
      expect(refreshedSuggestions.every((player) =>
        state.picks.every((pick) => !playersEquivalent(player, {
          key: pick.player_key, name: pick.player_name, pos: pick.player_pos, team: pick.player_team,
        }))
      )).toBe(true);
      const clock = mockClockState(state.lifecycle!, state.teams!, state.mock!.rounds, state.next ?? null);
      if (state.complete) expect(clock.summary).toBe("Draft complete");
      else expect(clock.summary).toContain(`${mockUser} is on the clock`);
      view = { ...view, searchQuery: "mock" };
    }

    expect(state.next).toBeNull();
    expect(state.lifecycle).toBe("complete");
    expect(state.picks).toHaveLength(mockCapacity);
    expect(new Set(state.picks.map((pick) => pick.player_key)).size).toBe(mockCapacity);
    expect(mockSuggestions({
      board: mockBoard, pool: buildPlayerPool(mockBoard.players, state.picks), picks: state.picks,
      lifecycle: state.lifecycle!, next: null, user_slot: state.mock!.user_slot,
    })).toEqual([]);
    expect((await api.getDraft()).body).toBe(liveBefore.body);
    expect(await liveTableSnapshot()).toEqual(liveRowsBefore);

    const discarded = await api.discardMock(mockId, state.revision);
    expect(discarded.status).toBe(200);
    expect(discarded.json).toEqual({ configured: false, picks: [], revision: 0 });
    expect((await api.getDraft()).body).toBe(liveBefore.body);
    expect(await liveTableSnapshot()).toEqual(liveRowsBefore);
  });
});

describe("weekly actuals ingest", () => {
  beforeEach(async () => {
    await env.BOARD.put(BOARD_KEY, env.E2E_BOARD_JSON);
  });

  it("stores a closed WeeklyActualsBundle beside the board key", async () => {
    const bundle = actualsFixture as WeeklyActualsBundle;
    const league = actualsLeagueKey(bundle);
    const posted = await api.postActuals(bundle);
    expect(posted.status).toBe(200);
    expect(posted.json).toMatchObject({
      ok: true,
      season: 2024,
      week: 1,
      key: actualsKey(bundle.league.season, bundle.league.week, league),
    });
    const loaded = await api.getActuals(2024, 1, league);
    expect(loaded.status).toBe(200);
    expect(loaded.json).toEqual(bundle);
    expect((await api.getBoard()).status).toBe(200);
  });
});

describe("in-season report publish", () => {
  const kinds: InseasonKind[] = ["lineup", "digest", "retro", "ros"];

  beforeEach(async () => {
    await env.BOARD.put(BOARD_KEY, env.E2E_BOARD_JSON);
    await env.BOARD.delete(LEAGUE_BUNDLE_KEY);
    const page = await env.BOARD.list({ prefix: INSEASON_KEY_PREFIX_V2 });
    await Promise.all(page.keys.map(({ name }) => env.BOARD.delete(name)));
  });

  it("accepts the envelopes the CLI published and composes the dashboard view", async () => {
    const envelopes = JSON.parse(env.E2E_INSEASON_JSON) as Record<InseasonKind, string>;
    for (const kind of kinds) {
      const posted = await api.publishInseason(kind, envelopes[kind]);
      expect(posted.status, `${kind}: ${posted.body}`).toBe(200);
      expect(posted.json).toMatchObject({ kind, season: 2024, week: 1 });
      expect(await env.BOARD.get(inseasonKey(2024, kind, 1, DEFAULT_LEAGUE_KEY))).toBe(envelopes[kind]);
      const replay = await api.publishInseason(kind, envelopes[kind]);
      expect(replay.status).toBe(200);
    }
    const mismatch = await api.publishInseason("digest", envelopes.lineup);
    expect(mismatch.status).toBe(400);
    expect(mismatch.json).toMatchObject({ error: "invalid_report" });

    const week1 = await api.getInseason(2024, 1);
    expect(week1.status).toBe(200);
    const view1 = week1.json!;
    expect(view1.week).toBe(1);
    expect(view1.weeks).toEqual([1]);
    expect(view1.cards.lineup.envelope?.team_name).toBe("Alex's Team");
    expect(view1.cards.digest.envelope?.kind).toBe("digest");
    expect(view1.cards.retro.envelope).toBeNull();
    expect(view1.cards.ros.envelope?.kind).toBe("ros");
    const now = Date.parse(view1.server_now);
    expect(cardFreshness("lineup", view1, now).state).toBe("degraded");
    expect(cardFreshness("digest", view1, now)).toEqual({ state: "degraded", reason: "LLM skipped — headlines only" });
    expect(cardFreshness("retro", view1, now)).toEqual({ state: "waiting", reason: "No prior week to grade" });
    expect(cardFreshness("ros", view1, now).state).toBe("fresh");
    // Yahoo waivers need the Grok-scraped free-agent pool, which this run never posts.
    expect(view1.cards.waivers.envelope).toBeNull();
    expect(cardFreshness("waivers", view1, now)).toEqual({ state: "missing", reason: "Not published for week 1" });

    const week2 = await api.getInseason(2024, 2);
    expect(week2.status).toBe(200);
    const view2 = week2.json!;
    expect(view2.cards.lineup.envelope).toBeNull();
    expect(view2.cards.retro.envelope?.week).toBe(1);
    expect(view2.cards.ros.envelope?.week).toBe(1);
    expect(view2.actuals_available).toEqual({ "1": false });
    expect(cardFreshness("retro", view2, now).state).toBe("fresh");
    const retroReport = view2.cards.retro.envelope?.report as { hindsight_total?: number; hindsight_delta?: number };
    expect(typeof retroReport.hindsight_total).toBe("number");
    expect(typeof retroReport.hindsight_delta).toBe("number");
    expect((await api.getBoard()).body).toBe(env.E2E_BOARD_JSON);
  });
});

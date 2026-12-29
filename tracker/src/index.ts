// Worker entry: /api/* is handled here (auth-gated data + public health ping);
// everything else falls through to Static Assets (the mobile shell). The board
// blob is streamed from KV verbatim — the pipeline owns its shape (§5).

import { handleActualsApi } from "./actuals-api";
import { requireBearer } from "./auth";
import { getBoardText } from "./board";
import { handleDraftApi } from "./draft-api";
import { handleFreeAgentsApi } from "./free-agents-api";
import { handleInseasonApi } from "./inseason-api";
import { handleLeagueApi } from "./league-api";
import { configuredDefaultLeague, type LeagueDefaultsEnv } from "./league-keys";
import { handleLeaguesApi } from "./leagues-api";
import { handleMockApi } from "./mock-api";

export interface Env extends LeagueDefaultsEnv {
  ASSETS: Fetcher;
  BOARD: KVNamespace;
  DB: D1Database;
  TRACKER_API_KEY: string;
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const { pathname } = url;

    // Public liveness ping — no secrets, no auth.
    if (pathname === "/api/health") {
      return json({ ok: true });
    }

    if (pathname === "/api/board") {
      const denied = requireBearer(request, env);
      if (denied) return denied;
      const text = await getBoardText(env);
      if (text === null) {
        return json({ error: "no board published" }, 404);
      }
      return new Response(text, {
        headers: { "content-type": "application/json" },
      });
    }

    if (pathname === "/api/draft" || pathname === "/api/picks" || pathname === "/api/picks/latest") {
      const denied = requireBearer(request, env);
      if (denied) return denied;
      return handleDraftApi(request, env, pathname);
    }

    if (pathname === "/api/mocks" || pathname.startsWith("/api/mocks/")) {
      const denied = requireBearer(request, env);
      if (denied) return denied;
      return handleMockApi(request, env, pathname);
    }

    if (["/api/actuals", "/api/free-agents", "/api/inseason", "/api/leagues", "/api/league/bundle"].includes(pathname)
      || pathname.startsWith("/api/inseason/")) {
      const denied = requireBearer(request, env);
      if (denied) return denied;
      if (configuredDefaultLeague(env) === null) {
        return json({ error: "league_not_configured", message: "Set the Worker Yahoo league binding." }, 503);
      }
    }

    // Sibling of any LeagueBundle ingest route — actuals only, closed v1 contract.
    if (pathname === "/api/actuals") {
      return handleActualsApi(request, env, url);
    }

    // Yahoo's unrostered pool, scraped by the Grok bot. KV only, closed v1 contract.
    if (pathname === "/api/free-agents") {
      return handleFreeAgentsApi(request, env, url);
    }

    // In-season report envelopes (command center). KV only, closed v1 contract.
    if (pathname === "/api/inseason" || pathname.startsWith("/api/inseason/")) {
      return handleInseasonApi(request, env, url, pathname);
    }

    // Which leagues the Worker holds a bundle for, for the /command picker.
    if (pathname === "/api/leagues") {
      return handleLeaguesApi(request, env);
    }

    // LeagueBundle v2 ingest sink, one key per league. KV only.
    if (pathname === "/api/league/bundle") {
      return handleLeagueApi(request, env, url);
    }

    // Any other /api/* path is a real 404 (never a static asset).
    if (pathname.startsWith("/api/")) {
      return json({ error: "not found" }, 404);
    }

    if ((request.method === "GET" || request.method === "HEAD") && pathname === "/mock") {
      const assetUrl = new URL(request.url);
      assetUrl.pathname = "/mock.html";
      return env.ASSETS.fetch(new Request(assetUrl, request));
    }

    // Read-only in-season command center (desktop dashboard).
    if ((request.method === "GET" || request.method === "HEAD") && pathname === "/command") {
      const assetUrl = new URL(request.url);
      assetUrl.pathname = "/command.html";
      return env.ASSETS.fetch(new Request(assetUrl, request));
    }

    // Static shell + assets (public — the user must load the page to enter a key).
    return env.ASSETS.fetch(request);
  },
} satisfies ExportedHandler<Env>;

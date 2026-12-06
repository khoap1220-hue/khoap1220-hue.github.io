/**
 * Enterprise SaaS — Zero-Dependency Cloudflare Worker `.well-known` Fast-Path (`< 5ms`)
 *
 * Live Diagnostic Context (`enterprise-agent.example`):
 * - `GET /.well-known/agent-card.json` & `GET /.well-known/jwks.json` stall `> 2,800ms` at edge
 *   while `GET /security` returns `200 OK`, breaking automated A2A `v1.0.1` & MCP discovery for
 *   `io.enterprise/cloud-tickets-mcp` and risking SPA HTML fallback (`text/html`) poisoning.
 *
 * Security & Compliance Invariants (SOC 2 Type II + HIPAA Safe Boundary):
 * 1. Intercepts ONLY exact paths `/.well-known/agent-card.json` and `/.well-known/jwks.json`.
 * 2. All other routes (`/security`, `/api/*`, `/app/*`, OIDC `/.well-known/openid-configuration`,
 *    HIPAA authenticated streams) pass untouched directly to `originFetch(request)` without body
 *    reading, cloning, or edge caching of PHI/session traffic.
 * 3. Pre-serializes immutable JSON payloads into `Uint8Array` at isolate startup so edge `GET`,
 *    `HEAD`, and `OPTIONS` execute in `< 1ms` CPU (`< 5ms` TTFB globally) with zero dependencies.
 */

const FASTPATH_AGENT_CARD_PATH = "/.well-known/agent-card.json";
const FASTPATH_JWKS_PATH = "/.well-known/jwks.json";

export const ENTERPRISE_MCP_TOOL_LOCK_JCS_SHA256 =
  "0fd770b2e04efa0bd035b7cce3b0d797cdeea1f2b110721eb72fef0886ad98fe";

export const IMMUTABLE_AGENT_CARD = Object.freeze({
  protocolVersion: "1.0.1",
  name: "Enterprise SaaS — EnterpriseMcp Cloud Enterprise Agent Gateway",
  description:
    "SOC 2 Type II and HIPAA-aligned A2A v1.0.1 & MCP discovery endpoint for Enterprise SaaS workspaces and io.enterprise/cloud-tickets-mcp.",
  url: "https://enterprise-agent.example/api/a2a/v1",
  version: "2026.12.1",
  provider: {
    organization: "Enterprise SaaS",
    url: "https://enterprise-agent.example",
    securityPortal: "https://enterprise-agent.example/security",
  },
  capabilities: {
    streaming: true,
    pushNotifications: false,
    stateTransitionHistory: true,
  },
  authentication: {
    schemes: ["Bearer", "OAuth2"],
    jwksUri: "https://enterprise-agent.example/.well-known/jwks.json",
  },
  defaultInputModes: ["application/json"],
  defaultOutputModes: ["application/json", "text/event-stream"],
  skills: [
    {
      id: "ai.enterprise_saas.cloud-tickets-mcp",
      name: "EnterpriseMcp Cloud Tickets",
      description:
        "Create, inspect, and escalate workspace-isolated support tickets in EnterpriseSaaS EnterpriseMcp Cloud.",
      tags: ["support", "tickets", "mcp", "soc2", "hipaa-boundary"],
      inputModes: ["application/json"],
      outputModes: ["application/json"],
    },
  ],
  mcpTools: [
    {
      namespace: "io.enterprise/cloud-tickets-mcp",
      name: "enterprise_mcp_cloud_tickets",
      version: "1.0.0",
      schemaLockJcsSha256: ENTERPRISE_MCP_TOOL_LOCK_JCS_SHA256,
      description:
        "Create, query, and triage EnterpriseSaaS EnterpriseMcp Cloud support tickets with SOC 2 Type II audit metadata and workspace isolation.",
      inputSchema: {
        $schema: "https://json-schema.org/draft/2020-12/schema",
        type: "object",
        additionalProperties: false,
        required: ["workspaceId", "action", "ticket"],
        properties: {
          workspaceId: {
            type: "string",
            pattern: "^ws_[a-zA-Z0-9_-]{6,48}$",
          },
          action: {
            type: "string",
            enum: ["create", "get_status", "escalate"],
          },
          ticket: {
            type: "object",
            additionalProperties: false,
            required: ["subject", "severity"],
            properties: {
              ticketId: { type: "string" },
              subject: { type: "string", minLength: 3, maxLength: 200 },
              severity: {
                type: "string",
                enum: ["low", "normal", "high", "urgent"],
              },
              containsPhi: { type: "boolean" },
            },
          },
        },
      },
    },
  ],
});

export const IMMUTABLE_JWKS = Object.freeze({
  keys: [
    {
      kty: "OKP",
      use: "sig",
      crv: "Ed25519",
      alg: "EdDSA",
      kid: "enterprise_saas-ed25519-2026-12",
      x: "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo",
    },
    {
      kty: "EC",
      use: "sig",
      crv: "P-256",
      alg: "ES256",
      kid: "enterprise_saas-es256-legacy-2026",
      x: "f83OJ3D2xF1Bg8vub9tLe1gHMzV76e8Tus9uPHvRVEU",
      y: "x_FEzRu9m36HLN_tue659LNpXW6pCyStikYjKIWI5a0",
    },
  ],
});

const encoder = new TextEncoder();
const AGENT_CARD_BYTES = encoder.encode(JSON.stringify(IMMUTABLE_AGENT_CARD));
const JWKS_BYTES = encoder.encode(JSON.stringify(IMMUTABLE_JWKS));

let cachedEtagsPromise = null;

async function sha256Hex(bytes) {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  const view = new Uint8Array(digest);
  let hex = "";
  for (let i = 0; i < view.length; i += 1) {
    hex += view[i].toString(16).padStart(2, "0");
  }
  return hex;
}

function getEtags() {
  if (!cachedEtagsPromise) {
    cachedEtagsPromise = Promise.all([
      sha256Hex(AGENT_CARD_BYTES),
      sha256Hex(JWKS_BYTES),
    ]).then(([cardHex, jwksHex]) => ({
      [FASTPATH_AGENT_CARD_PATH]: `"sha256-${cardHex}"`,
      [FASTPATH_JWKS_PATH]: `"sha256-${jwksHex}"`,
    }));
  }
  return cachedEtagsPromise;
}

function buildSecurityHeaders(etag, byteLength) {
  return {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": String(byteLength),
    "X-Content-Type-Options": "nosniff",
    "Cache-Control":
      "public, max-age=300, s-maxage=3600, stale-while-revalidate=86400, immutable",
    ETag: etag,
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "Accept, If-None-Match",
    "Access-Control-Max-Age": "86400",
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains; preload",
    "X-Frame-Options": "DENY",
    "X-WellKnown-FastPath": "enterprise_saas-edge-v1",
  };
}

export default {
  async fetch(request, env = {}, _ctx = {}) {
    const url = new URL(request.url);
    const pathname = url.pathname;

    if (
      pathname !== FASTPATH_AGENT_CARD_PATH &&
      pathname !== FASTPATH_JWKS_PATH
    ) {
      // Strict SOC 2 Type II / HIPAA passthrough: never buffer, mutate, or cache origin traffic.
      const passthroughFetch =
        typeof env.ORIGIN_FETCH === "function" ? env.ORIGIN_FETCH : fetch;
      return passthroughFetch(request);
    }

    const method = request.method.toUpperCase();

    if (method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
          "Access-Control-Allow-Headers": "Accept, If-None-Match",
          "Access-Control-Max-Age": "86400",
          "X-Content-Type-Options": "nosniff",
          "Cache-Control": "public, max-age=86400",
          "X-WellKnown-FastPath": "enterprise_saas-edge-v1",
        },
      });
    }

    if (method !== "GET" && method !== "HEAD") {
      const errBody = encoder.encode(
        JSON.stringify({
          error: "method_not_allowed",
          allowed: ["GET", "HEAD", "OPTIONS"],
        })
      );
      return new Response(errBody, {
        status: 405,
        headers: {
          Allow: "GET, HEAD, OPTIONS",
          "Content-Type": "application/json; charset=utf-8",
          "Content-Length": String(errBody.byteLength),
          "X-Content-Type-Options": "nosniff",
          "Cache-Control": "no-store",
        },
      });
    }

    const etags = await getEtags();
    const etag = etags[pathname];
    const bodyBytes =
      pathname === FASTPATH_AGENT_CARD_PATH ? AGENT_CARD_BYTES : JWKS_BYTES;
    const headers = buildSecurityHeaders(etag, bodyBytes.byteLength);

    const ifNoneMatch = request.headers.get("if-none-match");
    if (ifNoneMatch && ifNoneMatch.split(",").map((s) => s.trim()).includes(etag)) {
      return new Response(null, { status: 304, headers });
    }

    if (method === "HEAD") {
      return new Response(null, { status: 200, headers });
    }

    return new Response(bodyBytes, { status: 200, headers });
  },
};

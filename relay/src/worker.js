// Herald's push relay. It lets the public iPhone app get alerts from anyone's
// own Herald without giving them the app's Apple signing key. Alert text
// arrives sealed with a key only the phone and its Herald have.
//
// Nothing here logs. Bodies, tokens, handles and addresses must never reach
// console, an error message or an analytics call.

import { TOKEN_USE, base64url, push } from "./apns.js";

export { Device, Gate, Signer } from "./objects.js";

const MAX_BODY = 4096; // the largest send is under 3 KB
const BOXES = new Set([720, 1403, 2768]); // base64url of a 512, 1024 or 2048 byte box
const HANDLE = /^[0-9a-f]{32}$/;
const SECRET = /^[A-Za-z0-9_-]{43}$/;
const utf8 = new TextEncoder();

const hex = (bytes) => Array.from(new Uint8Array(bytes), (b) => b.toString(16).padStart(2, "0")).join("");
const random = (n) => crypto.getRandomValues(new Uint8Array(n));
const digest = async (text) => hex(await crypto.subtle.digest("SHA-256", utf8.encode(text)));
const number = (value, fallback) => (Number(value) > 0 ? Number(value) : fallback);

function reply(status, body, wait) {
  const headers = { "cache-control": "no-store" };
  if (wait) headers["retry-after"] = String(wait);
  return Response.json(body, { status, headers });
}

const REFUSED = {
  401: () => reply(401, { error: "unauthorized" }),
  410: () => reply(410, { gone: true }),
  429: (wait) => reply(429, { error: "too many requests" }, wait),
};

class Bad extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

/** The JSON body, never holding more than MAX_BODY of what a caller sends. */
async function read(request) {
  if (Number(request.headers.get("content-length")) > MAX_BODY) throw new Bad(413, "too large");
  const chunks = [];
  let size = 0;
  for await (const chunk of request.body ?? []) {
    size += chunk.byteLength;
    if (size > MAX_BODY) throw new Bad(413, "too large");
    chunks.push(chunk);
  }
  const whole = new Uint8Array(size);
  let at = 0;
  for (const chunk of chunks) {
    whole.set(chunk, at);
    at += chunk.byteLength;
  }
  let body;
  try {
    body = JSON.parse(new TextDecoder().decode(whole));
  } catch {
    throw new Bad(400, "json");
  }
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new Bad(400, "json");
  return body;
}

function need(ok, field) {
  if (!ok) throw new Bad(400, field);
}

/** The caller's secret, or null when it sent no Authorization header. */
function bearer(request) {
  const header = request.headers.get("authorization");
  if (header === null) return null;
  const secret = header.replace(/^bearer\s+/i, "");
  if (!SECRET.test(secret)) throw new Bad(401, "unauthorized");
  return secret;
}

/** An address as a limit counts it: IPv6 by its /64, which is one customer. */
export function network(ip) {
  if (!ip.includes(":")) return ip;
  const [head, tail] = ip.toLowerCase().split("::");
  const left = head ? head.split(":") : [];
  const right = tail ? tail.split(":") : [];
  const groups = tail === undefined ? left : [...left, ...Array(Math.max(0, 8 - left.length - right.length)).fill("0"), ...right];
  return groups.slice(0, 4).map((g) => g.replace(/^0+(?=.)/, "")).join(":");
}

/**
 * Today's name for an address. Keyed with the Apple key, the one long secret
 * this Worker has, because the few billion IPv4 addresses could otherwise be
 * tried against a stored hash. The date makes yesterday's name useless today.
 */
async function anonymous(env, ip) {
  const key = await crypto.subtle.importKey("raw", utf8.encode(env.APNS_KEY_P8), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const day = new Date().toISOString().slice(0, 10);
  return hex(await crypto.subtle.sign("HMAC", key, utf8.encode(`register|${day}|${network(ip)}`)));
}

const device = (env, handle) => env.DEVICES.get(env.DEVICES.idFromName(handle));

const limits = (env) => ({ minute: number(env.SENDS_PER_MINUTE, 30), day: number(env.SENDS_PER_DAY, 1000) });

async function register(request, env) {
  const secret = bearer(request);
  const body = await read(request);
  need(typeof body.token === "string" && /^[0-9a-f]{32,512}$/.test(body.token), "token");
  need(body.env === "production" || body.env === "sandbox", "env");
  if (secret !== null) {
    need(HANDLE.test(body.handle), "handle");
    const { status, wait } = await device(env, body.handle).update(await digest(secret), body.token, body.env, limits(env));
    return status === 200 ? reply(200, { handle: body.handle, secret }) : REFUSED[status](wait);
  }
  const gate = env.GATES.get(env.GATES.idFromName(await anonymous(env, request.headers.get("cf-connecting-ip") ?? "")));
  if (!(await gate.enter(number(env.REGISTRATIONS_PER_DAY, 20)))) return REFUSED[429](3600);
  const made = { handle: hex(random(16)), secret: base64url(random(32)) };
  await device(env, made.handle).create(await digest(made.secret), body.token, body.env);
  return reply(200, made);
}

async function unregister(request, env) {
  const secret = bearer(request);
  if (secret === null) return REFUSED[401]();
  const body = await read(request);
  need(HANDLE.test(body.handle), "handle");
  const { status } = await device(env, body.handle).remove(await digest(secret));
  return status === 401 ? REFUSED[401]() : reply(200, { ok: true });
}

// This isolate's copy of the provider token, so most sends skip the Signer.
let provider = null;

async function providerToken(env, refused) {
  const now = Math.floor(Date.now() / 1000);
  if (!provider || provider.jwt === refused || now - provider.iat >= TOKEN_USE || provider.kid !== env.APNS_KEY_ID) {
    provider = { ...(await env.SIGNER.get(env.SIGNER.idFromName("signer")).token(refused)), kid: env.APNS_KEY_ID };
  }
  return provider.jwt;
}

async function send(request, env) {
  const secret = bearer(request);
  if (secret === null) return REFUSED[401]();
  const { handle, kind, collapse, quiet, box } = await read(request);
  need(HANDLE.test(handle), "handle");
  need(kind === "alert" || kind === "background", "kind");
  need(collapse === undefined || (typeof collapse === "string" && /^[0-9a-f]{32}$/.test(collapse)), "collapse");
  need(quiet === undefined || typeof quiet === "boolean", "quiet");
  // Only the padded sizes: a sender that forgot to pad would show us how long
  // each alert is.
  need(typeof box === "string" && BOXES.has(box.length) && /^[A-Za-z0-9_-]+$/.test(box), "box");

  const target = device(env, handle);
  const admitted = await target.admit(await digest(secret), limits(env));
  if (admitted.status !== 200) return REFUSED[admitted.status](admitted.wait);

  const message = { kind, collapse, quiet, box };
  let result;
  try {
    const jwt = await providerToken(env);
    result = await push(env, jwt, admitted, message);
    if (result.stale) {
      const newer = await providerToken(env, jwt);
      if (newer !== jwt) result = await push(env, newer, admitted, message);
    }
  } catch {
    result = { failed: "ProviderToken" }; // the signing key is missing or malformed
  }
  if (result.ok) return reply(200, { ok: true });
  if (result.gone) {
    // If the app replaced the token while this was in flight, the registration
    // is alive and only this one push was lost.
    return (await target.dead(admitted.token)) ? REFUSED[410]() : reply(502, { error: "token replaced" });
  }
  if (result.busy) return REFUSED[429](result.busy);
  return reply(502, { error: "apns", reason: result.failed });
}

const ROUTES = {
  "POST /v1/register": register,
  "DELETE /v1/register": unregister,
  "POST /v1/send": send,
};

const stopped = (env) => !["", "0", "off", "false", "no"].includes(String(env.RELAY_STOP ?? "").trim().toLowerCase());

export default {
  async fetch(request, env) {
    if (stopped(env)) return reply(503, { error: "stopped" }, 3600);
    const route = ROUTES[request.method + " " + new URL(request.url).pathname];
    if (!route) return reply(404, { error: "not found" });
    try {
      return await route(request, env);
    } catch (error) {
      if (error instanceof Bad) return reply(error.status, { error: error.message });
      return reply(500, { error: "internal" });
    }
  },
};

// Enough of the Workers runtime to run the relay under plain Node: Durable
// Object storage, alarms and calls between objects, plus a fake Apple.
import { registerHooks } from "node:module";
import { generateKeyPairSync } from "node:crypto";

const STUB = "export class DurableObject { constructor(ctx, env) { this.ctx = ctx; this.env = env; } }";
registerHooks({
  resolve: (name, context, next) =>
    name === "cloudflare:workers"
      ? { url: "data:text/javascript," + encodeURIComponent(STUB), shortCircuit: true }
      : next(name, context),
});

const relay = await import("../src/worker.js");

const pair = generateKeyPairSync("ec", { namedCurve: "P-256" });
export const publicKey = pair.publicKey;
const P8 = pair.privateKey.export({ type: "pkcs8", format: "pem" });

class Storage {
  data = new Map();
  alarm = null;
  writes = 0;
  // Structured clones, as the real one gives: a caller cannot change what is
  // stored by changing what it read.
  async get(key) { return structuredClone(this.data.get(key)); }
  async put(key, value) { this.writes++; this.data.set(key, structuredClone(value)); }
  async deleteAll() { this.data.clear(); this.alarm = null; }
  async setAlarm(at) { this.alarm = at; }
}

class Namespace {
  objects = new Map();
  constructor(kind, env) { this.kind = kind; this.env = env; }
  idFromName(name) { return name; }
  get(name) {
    if (!this.objects.has(name)) {
      const storage = new Storage();
      this.objects.set(name, { storage, object: new this.kind({ storage }, this.env) });
    }
    return this.objects.get(name).object;
  }
  stored() { return [...this.objects].filter(([, o]) => o.storage.data.size); }
  async ring(now) {
    for (const { storage, object } of this.objects.values()) {
      if (storage.alarm !== null && storage.alarm <= now) {
        storage.alarm = null;
        await object.alarm();
      }
    }
  }
}

let keys = 0;

/** A fresh relay. `apple` decides what each push gets: [status, reason]. */
export function relayWith(settings = {}) {
  const env = {
    APNS_KEY_ID: "KEY" + ++keys, APNS_KEY_P8: P8, APNS_TEAM: "TEAM123456", APNS_TOPIC: "com.example.herald",
    RELAY_STOP: "off", ...settings,
  };
  env.DEVICES = new Namespace(relay.Device, env);
  env.GATES = new Namespace(relay.Gate, env);
  env.SIGNER = new Namespace(relay.Signer, env);
  const it = { env, pushes: [], apple: () => [200], ip: "203.0.113.7" };
  globalThis.fetch = async (url, options) => {
    const sent = { url, ...options, payload: JSON.parse(options.body) };
    it.pushes.push(sent);
    const [status, reason] = await it.apple(sent);
    return new Response(status === 200 ? null : JSON.stringify({ reason }), { status });
  };
  it.fetch = (request) => relay.default.fetch(request, env);
  it.call = async (verb, path, body, secret, headers = {}) => {
    const response = await it.fetch(new Request("https://relay.example" + path, {
      method: verb,
      body: typeof body === "string" ? body : body && JSON.stringify(body),
      headers: { "cf-connecting-ip": it.ip, ...(secret ? { authorization: "Bearer " + secret } : {}), ...headers },
    }));
    return { status: response.status, wait: response.headers.get("retry-after"), body: await response.json() };
  };
  it.register = async (token = "ab".repeat(32)) => (await it.call("POST", "/v1/register", { token, env: "production" })).body;
  it.send = (device, more = {}) =>
    it.call("POST", "/v1/send", { handle: device.handle, kind: "alert", collapse: "c".repeat(32), quiet: false, box: "A".repeat(720), ...more }, device.secret);
  return it;
}

export const network = relay.network;

// What the relay remembers. Each object is one Durable Object: a single copy
// that handles its calls in turn, so a counter cannot be raced past its limit.
//
// An object that was never registered writes nothing, so guessing at handles
// leaves nothing behind.

import { DurableObject } from "cloudflare:workers";
import { TOKEN_MIN, TOKEN_USE, sign } from "./apns.js";

const MINUTE = 60_000;
const DAY = 86_400_000;
export const IDLE = 90 * DAY;

function same(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

const seconds = (ms) => Math.max(1, Math.ceil(ms / 1000));

/** One registration, named by its handle. `proof` is the SHA-256 of a secret. */
export class Device extends DurableObject {
  async create(proof, token, env) {
    const now = Date.now();
    await this.ctx.storage.put("device", { proof, token, env, used: now, minute: 0, inMinute: 0, day: 0, inDay: 0 });
    await this.ctx.storage.setAlarm(now + IDLE);
  }

  async #open(proof) {
    const device = await this.ctx.storage.get("device");
    if (!device) return { status: 410 };
    return same(device.proof, proof) ? { status: 200, device } : { status: 401 };
  }

  /** Count one call against the limits; a refused call is not counted. */
  async #spend(device, limits) {
    const now = Date.now();
    const minute = Math.floor(now / MINUTE);
    const day = Math.floor(now / DAY);
    const inMinute = device.minute === minute ? device.inMinute : 0;
    const inDay = device.day === day ? device.inDay : 0;
    if (inDay >= limits.day) return { status: 429, wait: seconds((day + 1) * DAY - now) };
    if (inMinute >= limits.minute) return { status: 429, wait: seconds((minute + 1) * MINUTE - now) };
    Object.assign(device, { used: now, minute, inMinute: inMinute + 1, day, inDay: inDay + 1 });
    await this.ctx.storage.put("device", device);
    return { status: 200, token: device.token, env: device.env };
  }

  /** May this caller send? The address to send to, or why not. */
  async admit(proof, limits) {
    const { status, device } = await this.#open(proof);
    return device ? this.#spend(device, limits) : { status };
  }

  async update(proof, token, env, limits) {
    const { status, device } = await this.#open(proof);
    return device ? this.#spend(Object.assign(device, { token, env }), limits) : { status };
  }

  async remove(proof) {
    const { status } = await this.#open(proof);
    if (status === 200) await this.ctx.storage.deleteAll();
    return { status };
  }

  /** Apple says `token` is dead. Kept if the app has replaced it meanwhile. */
  async dead(token) {
    const device = await this.ctx.storage.get("device");
    if (device?.token !== token) return false;
    await this.ctx.storage.deleteAll();
    return true;
  }

  async alarm() {
    const device = await this.ctx.storage.get("device");
    if (!device) return;
    if (device.used + IDLE <= Date.now()) await this.ctx.storage.deleteAll();
    else await this.ctx.storage.setAlarm(device.used + IDLE);
  }
}

/** Registrations from one address today, named by a hash that changes daily. */
export class Gate extends DurableObject {
  async enter(limit) {
    const count = (await this.ctx.storage.get("count")) ?? 0;
    if (count >= limit) return false;
    await this.ctx.storage.put("count", count + 1);
    if (!count) await this.ctx.storage.setAlarm(Date.now() + DAY);
    return true;
  }

  async alarm() {
    await this.ctx.storage.deleteAll();
  }
}

/**
 * The one provider token everyone uses. Workers run in many places at once, and
 * Apple refuses a sender whose copies each sign their own.
 */
export class Signer extends DurableObject {
  #signing = null;

  /** The current token. `refused` is one Apple would not take. */
  async token(refused) {
    // Two callers must not sign two tokens, so later ones share the first's.
    this.#signing ??= this.#token(refused).finally(() => (this.#signing = null));
    return this.#signing;
  }

  async #token(refused) {
    const now = Math.floor(Date.now() / 1000);
    const key = this.env.APNS_TEAM + "/" + this.env.APNS_KEY_ID;
    const held = await this.ctx.storage.get("token");
    const age = held?.key === key ? now - held.iat : Infinity;
    if (age < TOKEN_USE && (held.jwt !== refused || age < TOKEN_MIN)) return { jwt: held.jwt, iat: held.iat };
    const made = { jwt: await sign(this.env, now), iat: now };
    await this.ctx.storage.put("token", { ...made, key });
    return made;
  }
}

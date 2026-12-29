import assert from "node:assert/strict";
import { createDecipheriv, createHmac, verify } from "node:crypto";
import { readFileSync } from "node:fs";
import { mock, test } from "node:test";
import { network, publicKey, relayWith } from "./runtime.js";

const DAY = 86_400_000;
const NOON = Date.UTC(2026, 11, 29, 12);

function clock(t, now = NOON) {
  mock.timers.enable({ apis: ["Date"], now });
  t.after(() => mock.timers.reset());
}

test("an alert carries fixed words, the box, and nothing the sender chose", async () => {
  const relay = relayWith();
  const device = await relay.register();
  assert.deepEqual((await relay.send(device, { topic: "com.other.app", aps: { alert: "hi" } })).body, { ok: true });
  const [push] = relay.pushes;
  assert.equal(push.url, "https://api.push.apple.com/3/device/" + "ab".repeat(32));
  assert.equal(push.headers["apns-topic"], "com.example.herald");
  assert.equal(push.headers["apns-collapse-id"], "c".repeat(32));
  assert.equal(push.headers["apns-push-type"], "alert");
  assert.deepEqual(push.payload, {
    aps: { alert: { title: "Herald", body: "New message" }, "mutable-content": 1, "content-available": 1, sound: "default" },
    box: "A".repeat(720),
  });
  await relay.send(device, { quiet: true, box: "A".repeat(2768) });
  assert.equal(relay.pushes[1].payload.aps.sound, undefined);
  assert.equal(relay.pushes[1].payload.aps["interruption-level"], "passive");
  assert.ok(relay.pushes[1].body.length <= 4096, "Apple's limit");
});

test("a background push is silent and low priority", async () => {
  const relay = relayWith();
  const device = await relay.register();
  await relay.send(device, { kind: "background" });
  const [push] = relay.pushes;
  assert.deepEqual(push.payload.aps, { "content-available": 1 });
  assert.equal(push.headers["apns-push-type"], "background");
  assert.equal(push.headers["apns-priority"], "5");
});

test("the secret is stored only as a hash, and a wrong one is refused", async () => {
  const relay = relayWith();
  const device = await relay.register();
  const other = await relay.register("cd".repeat(32));
  const [, { storage }] = relay.env.DEVICES.stored()[0];
  assert.ok(!JSON.stringify([...storage.data]).includes(device.secret));
  assert.equal((await relay.send({ handle: device.handle, secret: other.secret })).status, 401);
  assert.equal((await relay.send({ handle: device.handle })).status, 401);
  assert.equal((await relay.send({ handle: device.handle, secret: "short" })).status, 401);
  assert.equal((await relay.call("DELETE", "/v1/register", { handle: device.handle }, other.secret)).status, 401);
  assert.equal(relay.pushes.length, 0);
});

test("a registration can be updated and removed", async () => {
  const relay = relayWith();
  const device = await relay.register();
  const updated = await relay.call("POST", "/v1/register", { handle: device.handle, token: "ef".repeat(32), env: "sandbox" }, device.secret);
  assert.deepEqual(updated.body, device);
  await relay.send(device);
  assert.equal(relay.pushes[0].url, "https://api.sandbox.push.apple.com/3/device/" + "ef".repeat(32));
  assert.equal((await relay.call("DELETE", "/v1/register", { handle: device.handle }, device.secret)).status, 200);
  assert.equal(relay.env.DEVICES.stored().length, 0);
  assert.deepEqual([(await relay.send(device)).status, (await relay.send(device)).body], [410, { gone: true }]);
  assert.equal((await relay.call("DELETE", "/v1/register", { handle: device.handle }, device.secret)).status, 200);
});

for (const [status, reason] of [[410, "Unregistered"], [410, "ExpiredToken"], [400, "BadDeviceToken"], [400, "DeviceTokenNotForTopic"]]) {
  test(`a dead token (${reason}) ends the registration`, async () => {
    const relay = relayWith();
    const device = await relay.register();
    relay.apple = () => [status, reason];
    assert.deepEqual(await relay.send(device), { status: 410, wait: null, body: { gone: true } });
    assert.equal(relay.env.DEVICES.stored().length, 0);
    await relay.send(device);
    assert.equal(relay.pushes.length, 1, "Apple is not asked again");
  });
}

test("a token replaced while a push was failing survives", async () => {
  const relay = relayWith();
  const device = await relay.register();
  relay.apple = async () => {
    await relay.call("POST", "/v1/register", { handle: device.handle, token: "ef".repeat(32), env: "production" }, device.secret);
    return [410, "Unregistered"];
  };
  assert.equal((await relay.send(device)).status, 502);
  relay.apple = () => [200];
  assert.equal((await relay.send(device)).status, 200);
});

test("Apple's other failures are passed on without ending anything", async () => {
  const relay = relayWith();
  const device = await relay.register();
  relay.apple = () => [429, "TooManyRequests"];
  assert.deepEqual([(await relay.send(device)).status, (await relay.send(device)).wait], [429, "60"]);
  relay.apple = () => [500, "InternalServerError"];
  assert.deepEqual((await relay.send(device)).body, { error: "apns", reason: "InternalServerError" });
  relay.apple = () => [400, "token " + "ab".repeat(32)];
  assert.equal((await relay.send(device)).body.reason, "Status400");
  relay.apple = () => { throw new Error("no route"); };
  assert.equal((await relay.send(device)).status, 502);
  assert.equal(relay.env.DEVICES.stored().length, 1);
});

test("one valid provider token is shared, and renewed within Apple's window", async (t) => {
  clock(t);
  const relay = relayWith();
  const device = await relay.register();
  const used = async () => { await relay.send(device); return relay.pushes.at(-1).headers.authorization.slice(7); };
  const first = await used();
  const [head, body, signature] = first.split(".");
  assert.ok(verify("sha256", Buffer.from(head + "." + body), { key: publicKey, dsaEncoding: "ieee-p1363" }, Buffer.from(signature, "base64url")));
  assert.deepEqual(JSON.parse(Buffer.from(head, "base64url")), { alg: "ES256", kid: relay.env.APNS_KEY_ID });
  assert.deepEqual(JSON.parse(Buffer.from(body, "base64url")), { iss: "TEAM123456", iat: NOON / 1000 });
  mock.timers.setTime(NOON + 49 * 60_000);
  assert.equal(await used(), first);
  mock.timers.setTime(NOON + 51 * 60_000);
  assert.notEqual(await used(), first);
  const signer = relay.env.SIGNER.get("signer");
  const [a, b] = await Promise.all([signer.token(), signer.token()]);
  assert.equal(a.jwt, b.jwt);
});

test("a refused provider token is replaced once it is old enough, and only then", async (t) => {
  clock(t);
  const relay = relayWith();
  const device = await relay.register();
  await relay.send(device);
  const old = relay.pushes[0].headers.authorization;
  relay.apple = (push) => (push.headers.authorization === old ? [403, "ExpiredProviderToken"] : [200]);
  mock.timers.setTime(NOON + 10 * 60_000);
  assert.deepEqual((await relay.send(device)).body, { error: "apns", reason: "ExpiredProviderToken" });
  assert.equal(relay.pushes.length, 2);
  mock.timers.setTime(NOON + 21 * 60_000);
  assert.equal((await relay.send(device)).status, 200);
});

test("a broken signing key is a 502, not a crash", async () => {
  const relay = relayWith({ APNS_KEY_P8: "nonsense" });
  assert.deepEqual((await relay.send(await relay.register())).body, { error: "apns", reason: "ProviderToken" });
});

test("sends are limited per minute and per day", async (t) => {
  clock(t);
  const relay = relayWith({ SENDS_PER_MINUTE: "3", SENDS_PER_DAY: "5" });
  const [device, other] = [await relay.register(), await relay.register("cd".repeat(32))];
  const all = await Promise.all(Array.from({ length: 6 }, () => relay.send(device)));
  assert.deepEqual(all.map((r) => r.status).sort(), [200, 200, 200, 429, 429, 429]);
  assert.equal(all.find((r) => r.status === 429).wait, "60");
  assert.equal((await relay.send(other)).status, 200);
  mock.timers.setTime(NOON + 60_000);
  assert.deepEqual([await relay.send(device), await relay.send(device), await relay.send(device)].map((r) => r.status), [200, 200, 429]);
  assert.equal((await relay.send(device)).wait, String(12 * 3600 - 60));
  mock.timers.setTime(NOON + DAY);
  assert.equal((await relay.send(device)).status, 200);
});

test("registrations are limited per network, whose address is not kept", async (t) => {
  clock(t);
  const relay = relayWith({ REGISTRATIONS_PER_DAY: "2" });
  const attempt = async (ip) => { relay.ip = ip; return (await relay.call("POST", "/v1/register", { token: "ab".repeat(32), env: "production" })).status; };
  assert.deepEqual([await attempt("203.0.113.7"), await attempt("203.0.113.7"), await attempt("203.0.113.7")], [200, 200, 429]);
  assert.equal(await attempt("203.0.113.8"), 200);
  assert.deepEqual([await attempt("2001:db8:1:2::1"), await attempt("2001:db8:1:2:9::1"), await attempt("2001:db8:1:2:a:b:c:d")], [200, 200, 429]);
  assert.ok(!JSON.stringify([...relay.env.GATES.objects.keys()]).includes("203.0.113"));
  await relay.env.GATES.ring(NOON + DAY);
  assert.equal(relay.env.GATES.stored().length, 0);
});

test("an IPv6 address counts as its /64", () => {
  assert.equal(network("2001:0db8::1"), "2001:db8:0:0");
  assert.equal(network("2001:db8:0:0:1:2:3:4"), "2001:db8:0:0");
  assert.equal(network("::1"), "0:0:0:0");
  assert.equal(network("198.51.100.4"), "198.51.100.4");
});

test("a registration idle for 90 days is deleted, a used one is not", async (t) => {
  clock(t);
  const relay = relayWith();
  const [idle, used] = [await relay.register(), await relay.register("cd".repeat(32))];
  mock.timers.setTime(NOON + 60 * DAY);
  await relay.send(used);
  mock.timers.setTime(NOON + 90 * DAY);
  await relay.env.DEVICES.ring(Date.now());
  assert.equal((await relay.send(idle)).status, 410);
  assert.equal((await relay.send(used)).status, 200);
  mock.timers.setTime(NOON + 181 * DAY);
  await relay.env.DEVICES.ring(Date.now());
  assert.equal(relay.env.DEVICES.stored().length, 0);
});

test("malformed and oversize requests are refused before anything is stored", async () => {
  const relay = relayWith();
  const device = await relay.register();
  const status = async (...args) => (await relay.call(...args)).status;
  assert.equal(await status("POST", "/v1/send", "x".repeat(5000), device.secret), 413);
  const stream = new ReadableStream({ pull(c) { c.enqueue(new Uint8Array(1000)); } });
  const endless = new Request("https://relay.example/v1/send", { method: "POST", body: stream, duplex: "half", headers: { authorization: "Bearer " + device.secret } });
  assert.equal((await relay.fetch(endless)).status, 413);
  for (const body of ["{", "[]", "null", ""]) assert.equal(await status("POST", "/v1/register", body), 400);
  assert.equal(await status("POST", "/v1/register", { token: "../../x", env: "production" }), 400);
  assert.equal(await status("POST", "/v1/register", { token: "ab".repeat(32), env: "https://evil.example" }), 400);
  for (const more of [{ box: "A".repeat(721) }, { box: "+".repeat(720) }, { kind: "voip" }, { collapse: "topic-4" }, { quiet: 1 }, { handle: "x" }]) {
    assert.equal((await relay.send(device, more)).status, 400, JSON.stringify(more).slice(0, 40));
  }
  assert.equal(await status("GET", "/v1/register"), 404);
  assert.equal(relay.pushes.length, 0);
  await relay.send({ handle: "0".repeat(32), secret: device.secret });
  assert.equal(relay.env.DEVICES.objects.get("0".repeat(32)).storage.writes, 0, "a guess leaves nothing behind");
});

test("the switch stops everything, and a missing one does not", async () => {
  const relay = relayWith();
  const device = await relay.register();
  relay.env.RELAY_STOP = "on";
  assert.deepEqual([(await relay.send(device)).status, (await relay.send(device)).wait], [503, "3600"]);
  assert.equal((await relay.call("POST", "/v1/register", { token: "ab".repeat(32), env: "production" })).status, 503);
  delete relay.env.RELAY_STOP;
  assert.equal((await relay.send(device)).status, 200);
});

test("nothing is written to the log", async (t) => {
  const lines = ["log", "info", "warn", "error", "debug"].map((name) => t.mock.method(console, name, () => {}));
  const relay = relayWith();
  const device = await relay.register();
  relay.apple = () => { throw new Error("no route"); };
  await relay.send(device);
  await relay.send(device, { box: "short" });
  assert.equal(lines.reduce((n, line) => n + line.mock.callCount(), 0), 0);
});

test("the published vector opens here too", () => {
  const v = JSON.parse(readFileSync(new URL("../test-vector.json", import.meta.url)));
  const key = Buffer.from(v.key, "base64url");
  const box = Buffer.from(v.box, "base64url");
  const open = createDecipheriv("aes-256-gcm", key, box.subarray(0, 12));
  open.setAAD(Buffer.from("herald-push-v1|" + v.handle));
  open.setAuthTag(box.subarray(-16));
  const plain = Buffer.concat([open.update(box.subarray(12, -16)), open.final()]);
  assert.equal(plain.length, v.padded);
  assert.equal(plain.subarray(4, 4 + plain.readUInt32BE(0)).toString(), v.plaintext);
  assert.equal(createHmac("sha256", key).update("collapse|" + v.collapse_id).digest("hex").slice(0, 32), v.collapse);
});

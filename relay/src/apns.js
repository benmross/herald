// The Apple side: what a push looks like, and the provider token that signs it.

const HOSTS = {
  production: "https://api.push.apple.com",
  sandbox: "https://api.sandbox.push.apple.com",
};
const TIMEOUT_MS = 6000; // the server gives up after 8 seconds

// Apple refuses a provider token over an hour old, and one replaced more often
// than every 20 minutes.
export const TOKEN_USE = 50 * 60;
export const TOKEN_MIN = 20 * 60;

const utf8 = new TextEncoder();

export function base64url(bytes) {
  let s = "";
  for (const b of new Uint8Array(bytes)) s += String.fromCharCode(b);
  return btoa(s).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
}

/** The whole payload Apple sees. The words are fixed; everything real is in `box`. */
export function payload({ kind, quiet, box }) {
  if (kind === "background") return { aps: { "content-available": 1 }, box };
  const aps = {
    alert: { title: "Herald", body: "New message" },
    "mutable-content": 1, // runs the extension that opens the box
    "content-available": 1, // wakes the app to sync, as a direct alert does
  };
  if (quiet) aps["interruption-level"] = "passive";
  else aps.sound = "default";
  return { aps, box };
}

export async function sign(env, now) {
  const pem = env.APNS_KEY_P8.replaceAll("\\n", "\n").replace(/-----[^-]+-----/g, "").replace(/\s+/g, "");
  const der = Uint8Array.from(atob(pem), (c) => c.charCodeAt(0));
  const key = await crypto.subtle.importKey("pkcs8", der, { name: "ECDSA", namedCurve: "P-256" }, false, ["sign"]);
  const part = (value) => base64url(utf8.encode(JSON.stringify(value)));
  const text = part({ alg: "ES256", kid: env.APNS_KEY_ID }) + "." + part({ iss: env.APNS_TEAM, iat: now });
  const signature = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, key, utf8.encode(text));
  return text + "." + base64url(signature);
}

/**
 * One push. Returns {ok}, {gone}, {busy: seconds}, {stale} (the provider token
 * was refused, so a newer one may work) or {failed: reason}.
 */
export async function push(env, bearer, device, message) {
  const headers = {
    authorization: "bearer " + bearer,
    "apns-topic": env.APNS_TOPIC,
    "apns-push-type": message.kind,
    "apns-priority": message.kind === "background" ? "5" : "10",
    "apns-expiration": String(Math.floor(Date.now() / 1000) + 3600),
    "content-type": "application/json",
  };
  if (message.collapse) headers["apns-collapse-id"] = message.collapse;
  let response, reason;
  try {
    response = await fetch(HOSTS[device.env] + "/3/device/" + device.token, {
      method: "POST",
      headers,
      body: JSON.stringify(payload(message)),
      redirect: "manual",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    if (response.status === 200) {
      await response.body?.cancel();
      return { ok: true };
    }
    reason = (await response.json()).reason;
  } catch {
    if (!response) return { failed: "Unreachable" };
  }
  // Apple's own words for the error, and nothing else, are passed on.
  if (typeof reason !== "string" || !/^[A-Za-z]{1,40}$/.test(reason)) reason = "Status" + response.status;
  // Apple disconnects a sender that keeps using bad tokens, so the first
  // refusal ends a registration.
  if (response.status === 410 || reason === "BadDeviceToken" || reason === "DeviceTokenNotForTopic") return { gone: true };
  if (reason === "ExpiredProviderToken" || reason === "InvalidProviderToken") return { stale: true, failed: reason };
  if (reason === "TooManyRequests") return { busy: 60 };
  return { failed: reason };
}

// Checks a deployed relay: node test/live.js https://relay.example.com
//
// Sends to a push token that does not exist. Apple checks the signing key
// before the token, so "gone" means the relay reached Apple and Apple accepted
// the key. Nobody is alerted, and the registration is deleted by the answer.
const base = process.argv[2]?.replace(/\/$/, "");
if (!base) throw new Error("usage: node test/live.js https://relay.example.com");

async function call(method, path, body, secret) {
  const response = await fetch(base + path, {
    method,
    headers: { "content-type": "application/json", ...(secret && { authorization: "Bearer " + secret }) },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(15_000),
  });
  return [response.status, await response.json().catch(() => ({}))];
}

for (const env of ["production", "sandbox"]) {
  const token = Buffer.from(crypto.getRandomValues(new Uint8Array(32))).toString("hex");
  const [registered, device] = await call("POST", "/v1/register", { token, env });
  if (registered !== 200) {
    console.log(`${env}: FAILED, registration answered ${registered}`, device);
    process.exitCode = 1;
    continue;
  }
  const { handle, secret } = device;
  const box = "A".repeat(720);
  const [status, said] = await call("POST", "/v1/send", { handle, kind: "background", box }, secret);
  if (status === 410 && said.gone) console.log(`${env}: ok, Apple accepted the key and refused the made-up token`);
  else {
    console.log(`${env}: FAILED, ${status}`, said);
    process.exitCode = 1;
    await call("DELETE", "/v1/register", { handle }, secret);
  }
}

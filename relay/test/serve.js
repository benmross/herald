// The relay on a local port with a fake Apple, for tests/test_app_relay.py.
// Prints the port, then one line for each push. A device token of all "d"
// is dead, and one of all "e" is refused as sent too often.
import { createServer } from "node:http";
import { relayWith } from "./runtime.js";

const relay = relayWith();
relay.apple = ({ url, headers, payload }) => {
  console.log(JSON.stringify({ url, headers, payload }));
  if (/\/d+$/.test(url)) return [410, "Unregistered"];
  if (/\/e+$/.test(url)) return [429, "TooManyRequests"];
  return [200];
};
const server = createServer(async (req, res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const response = await relay.fetch(new Request("https://relay.example" + req.url, {
    method: req.method, headers: req.headers, body: chunks.length ? Buffer.concat(chunks) : undefined,
  }));
  res.writeHead(response.status, Object.fromEntries(response.headers));
  res.end(await response.text());
});
server.listen(0, "127.0.0.1", () => console.log(server.address().port));

# Herald's push relay

Apple accepts an iPhone app's alerts only from whoever holds that app's signing
key. If you run your own Herald with the public app, you do not have that key,
so your Herald gives its alerts to this relay, which has it. The alerts are
sealed first. The relay cannot read them.

## What the relay can and cannot see

The app makes a key on the phone and gives it to your Herald over your own
connection. The relay never gets it. Your Herald encrypts each alert with it
(AES-256-GCM), and the app opens it on the phone. Until then, the relay and
Apple have only "Herald: New message".

| | |
|---|---|
| **Cannot see** | the title, the text, which conversation or message it is, the badge count, what you have read |
| **Sees and keeps** | the phone's Apple push token and whether it is a test build, a hash of the send secret, when it was last used, and how many alerts were sent this minute and today |
| **Sees and does not keep** | the network address of your Herald and of the phone, when each alert is sent, whether it makes a sound or only updates the app, whether it is one of three sizes, and a scrambled id that shows when one alert replaces another |

For a day it also keeps a count of registrations from each network, under a
keyed hash of the address that changes at midnight UTC. The Worker writes no logs, and
Cloudflare's request logs are off in the config. Cloudflare still carries the
traffic, and keeps deleted storage recoverable by the account's owner for up to
30 days.

Whoever runs the relay could drop alerts, delay them, send an old one again or
send "Herald: New message". They could not write an alert that says anything
else.

A registration is deleted when the app asks, when Apple says the token is dead,
or after 90 days without an alert or an update.

## Limits

| | |
|---|---|
| Alerts and updates, each registration | 30 a minute, 1,000 a day (UTC) |
| New registrations, each IPv4 address or IPv6 /64 | 20 a day |
| Request body | 4 KB |

The first three numbers are in `cloudflare.config.ts`. Over a limit the answer
is 429 with `Retry-After`.

## Running your own

A relay can only alert an app signed by the same Apple team as its key. Running
one is for people who build the app under their own Apple developer account. The
App Store app needs its publisher's relay.

You need a Cloudflare account, Node 22.18 or later, and an APNs key from
[Apple's developer site](https://developer.apple.com/account/resources/authkeys/list)
that covers both environments.

1. Set `APNS_TOPIC` in `cloudflare.config.ts` to your app's bundle id.
2. Write the secrets to a file outside the repository, readable only by you:

   ```json
   {
     "APNS_KEY_ID": "the key's id",
     "APNS_KEY_P8": "the .p8 file's contents, with \n for line breaks",
     "APNS_TEAM": "your team id",
     "RELAY_STOP": "off"
   }
   ```

3. Deploy, then delete that file. `RELAY_DOMAIN` is a domain on your Cloudflare
   account, or `workers.dev` for a free address. It is needed at every deploy.
   The secrets are only needed at the first.

   ```sh
   npm ci
   npx cf auth login
   RELAY_DOMAIN=relay.example.com npx cf deploy --secrets-file /path/to/secrets.json
   ```

4. Check that Apple accepts the key. This registers a push token that does not
   exist and sends to it:

   ```sh
   node test/live.js https://relay.example.com
   ```

### Stopping it

This makes the relay answer 503 to everything, without a deploy. Set it back to
`off` to resume.

```sh
npx cf workers secrets update RELAY_STOP --worker herald-relay --type secret_text --text on
```

## For changing the code

It is a Cloudflare Worker with no runtime dependencies: `src/worker.js`
(requests), `src/objects.js` (storage and limits) and `src/apns.js` (Apple).
Storage is Durable Objects rather than D1. Each registration is one object that
handles its requests in turn, so requests arriving together cannot all read the
same count and pass a limit.

`npm test` runs the relay in plain Node with a fake Apple. `test-vector.json` is
one fixed sealed alert, for checking another implementation of the encryption.

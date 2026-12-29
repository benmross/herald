import { bindings, defineConfig, exports } from "cf/config";

const NAME = "herald-relay";

// Where the relay answers: a domain on your Cloudflare account, or
// "workers.dev" for the free address. Given at each deploy because it is yours
// and not the program's, and required because a deploy without it would take
// the relay off the address every phone has.
const domain = process.env.RELAY_DOMAIN;
if (!domain) throw new Error("Set RELAY_DOMAIN to the relay's domain, or to workers.dev.");
const own = domain !== "workers.dev";

// Herald's push relay (README.md). Running your own: change APNS_TOPIC.
export default defineConfig({
	worker: {
		name: NAME,
		compatibilityDate: "2026-12-01",
		entrypoint: "src/worker.js",
		...(own && { domains: [domain] }),
		workersDev: !own,
		previewUrls: false,
		// Cloudflare would otherwise keep a log line for every request.
		observability: { enabled: false },
		env: {
			// The app this relay may alert. Never taken from a caller.
			APNS_TOPIC: bindings.text("com.benmross.herald"),
			SENDS_PER_MINUTE: bindings.text("30"),
			SENDS_PER_DAY: bindings.text("1000"),
			REGISTRATIONS_PER_DAY: bindings.text("20"),
			// Set on the Worker, never in this repository.
			APNS_KEY_ID: bindings.secret(),
			APNS_KEY_P8: bindings.secret(),
			APNS_TEAM: bindings.secret(),
			// "off" to run, anything else to answer 503 to everything. A secret
			// only because one command changes it without a deploy.
			RELAY_STOP: bindings.secret(),
			DEVICES: bindings.durableObject({ worker: NAME, exportName: "Device" }),
			GATES: bindings.durableObject({ worker: NAME, exportName: "Gate" }),
			SIGNER: bindings.durableObject({ worker: NAME, exportName: "Signer" }),
		},
		exports: {
			Device: exports.durableObject({ storage: "sqlite" }),
			Gate: exports.durableObject({ storage: "sqlite" }),
			Signer: exports.durableObject({ storage: "sqlite" }),
		},
	},
});

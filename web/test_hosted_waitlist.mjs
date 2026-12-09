import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import test from "node:test";
import { createWorker } from "./waitlist-worker.mjs";

const origin = "https://preview.example.com";
const worker = createWorker({ index: "<!-- signup-status -->", demo: "Pipeline demo" });

test("the hosted waitlist persists a normalized email once across repeat signups", async () => {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("./drizzle/0000_waitlist.sql", import.meta.url), "utf8"));
  const env = { DB: { prepare: (query) => ({
    bind: (value) => ({ run: () => {
      sqlite.prepare(query).run(value);
      return { success: true };
    } }),
  }) } };
  const submit = (email, headers = {}) => worker.fetch(new Request(origin + "/waitlist", {
    method: "POST",
    body: new URLSearchParams({ email }),
    headers: { Origin: origin, ...headers },
  }), env);

  const first = await submit("Beta@EXAMPLE.com");
  assert.equal(first.status, 303);
  assert.equal(first.headers.get("location"), "/?signup=joined#beta");
  assert.equal((await submit("beta@example.com")).headers.get("location"), "/?signup=joined#beta");
  assert.equal((await submit("bad@")).headers.get("location"), "/?signup=invalid#beta");
  assert.equal((await submit("x".repeat(2100))).headers.get("location"), "/?signup=invalid#beta");
  assert.equal((await submit("other@example.com", { Origin: "https://elsewhere.example" })).status, 403);
  const records = sqlite.prepare("SELECT email, joined_at FROM beta_waitlist").all();
  assert.deepEqual(records.map((row) => row.email), ["Beta@example.com"]);
  assert.ok(records[0].joined_at);
  const feedback = await worker.fetch(new Request(origin + "/?signup=joined"));
  assert.match(await feedback.text(), /on the waitlist/);
  assert.equal((await worker.fetch(new Request(origin + "/state/waitlist.sqlite"))).status, 404);
  sqlite.close();
});

test("a failed write never returns a signup confirmation", async () => {
  const req = new Request(origin + "/waitlist", {
    method: "POST",
    body: new URLSearchParams({ email: "test@example.com" }),
    headers: { Origin: origin },
  });
  const result = await worker.fetch(req, {});
  assert.equal(result.headers.get("location"), "/?signup=retry#beta");
});

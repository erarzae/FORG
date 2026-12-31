"use strict";

const assert = require("node:assert");
const test = require("node:test");
const { createServer } = require("../src/server");

test("serves tasks over HTTP", async (t) => {
  const server = createServer();
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => server.close());
  const url = `http://127.0.0.1:${server.address().port}/tasks`;
  const added = await fetch(url, { method: "POST", body: JSON.stringify({ title: "One" }) });
  assert.strictEqual(added.status, 201);
  const listed = await (await fetch(url)).json();
  assert.strictEqual(listed.length, 1);
});

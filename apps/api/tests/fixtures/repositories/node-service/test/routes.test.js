"use strict";

const assert = require("node:assert");
const test = require("node:test");
const { route } = require("../src/routes");
const { TaskStore } = require("../src/store");

test("adds and lists tasks", () => {
  const store = new TaskStore();
  const added = route(store, "POST", "/tasks", { title: " Write tests " });
  assert.strictEqual(added.status, 201);
  assert.deepStrictEqual(added.body, { id: 1, title: "Write tests", done: false });
  assert.deepStrictEqual(route(store, "GET", "/tasks").body, [added.body]);
});

test("requires a title", () => {
  assert.strictEqual(route(new TaskStore(), "POST", "/tasks", { title: "  " }).status, 400);
});

test("answers 404 for an unknown task", () => {
  assert.strictEqual(route(new TaskStore(), "GET", "/tasks/7").status, 404);
});

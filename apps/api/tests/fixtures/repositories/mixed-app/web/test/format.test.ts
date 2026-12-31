import assert from "node:assert";
import test from "node:test";
import { format } from "../src/format.ts";

test("greets in the chosen language", () => {
  assert.strictEqual(format({ name: "Ada", language: "de" }), "Hallo, Ada!");
  assert.strictEqual(format({ name: "Ada", language: "en" }), "Hello, Ada!");
});

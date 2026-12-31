"use strict";

// Copies the sources to dist/ together with a list of them.
const fs = require("node:fs");
const path = require("node:path");

const root = path.join(__dirname, "..");
const target = path.join(root, "dist");
fs.rmSync(target, { recursive: true, force: true });
fs.cpSync(path.join(root, "src"), target, { recursive: true });
fs.writeFileSync(
  path.join(target, "files.json"),
  JSON.stringify(fs.readdirSync(path.join(root, "src")).sort()),
);
console.log("Built dist/");

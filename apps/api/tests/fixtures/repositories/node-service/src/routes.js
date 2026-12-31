"use strict";

const TASK_PATH = /^\/tasks\/(\d+)$/;

/** Decides the answer to one request. Returns the status and the body to send. */
function route(store, method, path, body) {
  if (path === "/tasks" && method === "GET") {
    return { status: 200, body: store.list() };
  }
  if (path === "/tasks" && method === "POST") {
    const title = typeof body?.title === "string" ? body.title.trim() : "";
    if (!title) return { status: 400, body: { error: "A title is required." } };
    return { status: 201, body: store.add(title) };
  }
  const match = TASK_PATH.exec(path);
  if (match && method === "GET") {
    const task = store.get(Number(match[1]));
    if (!task) return { status: 404, body: { error: "Task not found." } };
    return { status: 200, body: task };
  }
  return { status: 404, body: { error: "Not found." } };
}

module.exports = { route };

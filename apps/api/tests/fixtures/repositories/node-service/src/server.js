"use strict";

const http = require("node:http");
const { route } = require("./routes");
const { TaskStore } = require("./store");

async function readJson(request) {
  let text = "";
  for await (const chunk of request) text += chunk;
  return text ? JSON.parse(text) : null;
}

function createServer(store = new TaskStore()) {
  return http.createServer(async (request, response) => {
    let answer;
    try {
      const { pathname } = new URL(request.url, "http://localhost");
      answer = route(store, request.method, pathname, await readJson(request));
    } catch {
      answer = { status: 400, body: { error: "The request is not valid." } };
    }
    response.writeHead(answer.status, { "Content-Type": "application/json" });
    response.end(JSON.stringify(answer.body));
  });
}

if (require.main === module) {
  const port = Number(process.env.PORT ?? 3000);
  createServer().listen(port, () => console.log(`Listening on port ${port}`));
}

module.exports = { createServer };

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import net from "node:net";

let active = null;

function normalize(value) {
  const resolved = path.resolve(value || "");
  return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return {};
  }
}

function registrationFor(cwd) {
  const homes = new Set([os.homedir(), process.env.USERPROFILE, process.env.HOME].filter(Boolean));
  const rows = [];
  for (const home of homes) {
    const document = readJson(path.join(home, ".telegent", "kimi-vscode.json"));
    if (Array.isArray(document.connections)) rows.push(...document.connections);
  }
  const valid = rows.filter((row) => typeof row.endpoint === "string" && typeof row.token === "string");
  const exact = valid.find((row) => normalize(row.cwd) === normalize(cwd));
  if (exact) return exact;
  const nested = valid.filter((row) => {
    const relative = path.relative(normalize(cwd), normalize(row.cwd));
    return relative && !relative.startsWith("..") && !path.isAbsolute(relative);
  });
  return nested.length === 1 ? nested[0] : undefined;
}

function isOpenInWorkspace(session, cwd) {
  const workDir = session?.session?.workDir;
  if (!workDir || !cwd || normalize(workDir) !== normalize(cwd)) return false;
  // Kimi may retain a runtime while its last webview detaches. A hidden tab
  // still has a subscriber. Older compatible runtimes expose only getSession.
  const views = session.subscribers;
  return !Array.isArray(views) || views.length > 0;
}

function runtimeFor(provider, request) {
  const runtime = provider?.bridgeHandler?.runtime;
  if (!runtime || typeof runtime.getSession !== "function") throw new Error("CAPABILITIES_MISSING");
  const session = runtime.getSession(request.session);
  if (!isOpenInWorkspace(session, request.cwd)) throw new Error("SESSION_NOT_READY");
  if (typeof session.prompt !== "function" || typeof session.steer !== "function") throw new Error("CAPABILITIES_MISSING");
  return session;
}

function authorized(registration, request) {
  return typeof request.token === "string" && request.token === registration.token;
}

async function respond(provider, registration, request) {
  if (!authorized(registration, request)) throw new Error("UNAUTHORIZED");
  if (request.method === "status") {
    const runtime = provider?.bridgeHandler?.runtime;
    const session = runtime && typeof runtime.getSession === "function" ? runtime.getSession(request.session) : undefined;
    return {
      ready: isOpenInWorkspace(session, request.cwd),
      prompt: typeof session?.prompt === "function",
      steer: typeof session?.steer === "function",
    };
  }
  const session = runtimeFor(provider, request);
  if (request.method === "bind") return { ready: true, prompt: true, steer: true };
  if (request.method !== "prompt" || typeof request.text !== "string" || request.text.length > 200000) {
    throw new Error("BAD_REQUEST");
  }
  if (session.isBusy) {
    await session.steer(request.text);
    return { accepted: true, mode: "steer" };
  }
  const result = await session.prompt(request.text);
  return { accepted: true, mode: "prompt", status: result?.status || "finished" };
}

function endpointName(registration) {
  return `${registration.endpoint}-${process.pid}.json`;
}

function writeEndpoint(registration, port) {
  const file = endpointName(registration);
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  const temporary = `${file}.tmp`;
  fs.writeFileSync(temporary, JSON.stringify({
    host: "127.0.0.1",
    port,
    token: registration.token,
    pid: process.pid,
  }), { mode: 0o600 });
  fs.renameSync(temporary, file);
}

export async function activateTelegent(provider, context, cwd, log) {
  if (active) return;
  const registration = registrationFor(cwd);
  if (!registration) {
    log("telegent client for Kimi: no registration matches this VS Code workspace");
    return;
  }
  const runtime = provider?.bridgeHandler?.runtime;
  if (!runtime || typeof runtime.getSession !== "function") {
    log("telegent client for Kimi: active session capabilities are unavailable");
    return;
  }
  const endpoint = endpointName(registration);
  const server = net.createServer((socket) => {
    let buffer = "";
    let chain = Promise.resolve();
    socket.setEncoding("utf8");
    socket.on("data", (chunk) => {
      buffer += chunk;
      while (buffer.includes("\n")) {
        const index = buffer.indexOf("\n");
        const line = buffer.slice(0, index);
        buffer = buffer.slice(index + 1);
        if (!line) continue;
        chain = chain.then(async () => {
          let request;
          try {
            request = JSON.parse(line);
            const result = await respond(provider, registration, request);
            socket.write(JSON.stringify({ id: request.id, result }) + "\n");
          } catch (error) {
            const code = error instanceof Error ? error.message : "BAD_REQUEST";
            const id = request && typeof request.id !== "undefined" ? request.id : null;
            if (socket.writable) socket.write(JSON.stringify({ id, error: code }) + "\n");
            if (code === "UNAUTHORIZED") socket.end();
          }
        });
      }
    });
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  active = { server, endpoint };
  writeEndpoint(registration, server.address().port);
  context.subscriptions.push({ dispose: () => { void deactivateTelegent(); } });
  log("telegent client for Kimi: native VS Code delivery is ready");
}

export async function deactivateTelegent() {
  const current = active;
  active = null;
  if (!current) return;
  try {
    fs.unlinkSync(current.endpoint);
  } catch {}
  await new Promise((resolve) => current.server.close(resolve));
}

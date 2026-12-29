import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import net from "node:net";

let active = null;
let watcher = null;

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
  if (request.method === "current") {
    // Only an attached view can identify a missing session. Never expose a list,
    // chat titles, messages, or a retained runtime from another workspace.
    if (!request.cwd || normalize(registration.cwd) !== normalize(request.cwd)) throw new Error("UNAUTHORIZED");
    const runtime = provider?.bridgeHandler?.runtime;
    const views = runtime?.sessions instanceof Map ? runtime.sessions : runtime?.activeSessions;
    if (!(views instanceof Map)) throw new Error("CAPABILITIES_MISSING");
    let session = null;
    for (const [id, view] of views) {
      if (typeof id !== "string" || !id || !Array.isArray(view?.subscribers) || !view.subscribers.length ||
          !isOpenInWorkspace(view, request.cwd) || runtime.getSession(id) !== view ||
          typeof view.prompt !== "function" || typeof view.steer !== "function") continue;
      if (session !== null) return { ambiguous: true };
      session = id;
    }
    return { session };
  }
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

async function reconcile(provider, cwd, log, owner) {
  if (watcher !== owner) return;
  const registration = registrationFor(cwd);
  if (active) {
    if (!registration || registration.token !== active.token || endpointName(registration) !== active.endpoint) {
      await closeBridge();
    } else if (!fs.existsSync(active.endpoint)) {
      writeEndpoint(registration, active.server.address().port);
    }
    return;
  }
  if (!registration) return;
  const runtime = provider?.bridgeHandler?.runtime;
  if (!runtime || typeof runtime.getSession !== "function") return;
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
            if (active?.server !== server) throw new Error("UNAUTHORIZED");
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
  if (watcher !== owner) {
    server.close();
    return;
  }
  active = { server, endpoint, token: registration.token };
  try {
    writeEndpoint(registration, server.address().port);
  } catch (error) {
    await closeBridge();
    throw error;
  }
  log("telegent client for Kimi: native VS Code delivery is ready");
}

export async function activateTelegent(provider, context, cwd, log) {
  if (watcher || !cwd) return;
  // The host can load before a project is connected or the panel is ready.
  const owner = { running: false };
  watcher = owner;
  const check = async () => {
    if (owner.running || watcher !== owner) return;
    owner.running = true;
    try {
      await reconcile(provider, cwd, log, owner);
    } catch {
      log("telegent client for Kimi: retrying the local connection");
    } finally {
      owner.running = false;
    }
  };
  owner.timer = setInterval(check, 5000);
  owner.timer.unref?.();
  context.subscriptions.push({ dispose: () => {
    if (watcher === owner) void deactivateTelegent();
  } });
  await check();
}

async function closeBridge() {
  const current = active;
  active = null;
  if (!current) return;
  try {
    fs.unlinkSync(current.endpoint);
  } catch {}
  await new Promise((resolve) => current.server.close(resolve));
}

export async function deactivateTelegent() {
  if (watcher) clearInterval(watcher.timer);
  watcher = null;
  await closeBridge();
}

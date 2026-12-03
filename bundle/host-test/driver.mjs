import assert from "node:assert/strict";
import { createServer } from "node:http";
import { readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { DeepSeekHarness } from "../../../sdk/client/src/index.ts";

const [stage, root, portText] = process.argv.slice(2);
const profile = process.env.DSH_HOST_PROFILE || "sdk";
const dshHome = process.env.DSH_HOST_HOME || join(root, "dsh-home");
const agentsHome = process.env.DSH_HOST_AGENTS_HOME || join(root, "agents");
const useInstalledBundle = profile !== "sdk";
const directory = import.meta.dirname;
const fixed = "event-inbox-fixed";
const other = "event-inbox-other";
const taskPath = join(root, "task-id");
const receiptReport = join(root, `${stage}-schedule.json`);
const taskId = stage === "setup" ? undefined : (await readFile(taskPath, "utf8")).trim();
const expected = stage === "setup" ? ["schedule_create"] : ["event_inbox_claim", "event_inbox_complete"];
const failures = [];
const evidence = { stage, surfaces: [], calls: [], results: {}, woke: false, history: false };
const seen = new Set();
const tool = (name, id, input = {}) => ({ type: "tool_use", name, id, input });
const ready = { type: "text", text: "ready" };

function decide(request) {
  const blockText = b => b.type === "text" ? b.text : "";
  const tools = request.tools.map(t => t.name).sort();
  assert.deepEqual(tools, [...expected].sort());
  evidence.surfaces.push(tools);
  const latest = request.messages.at(-1).content;
  const all = request.messages.flatMap(m => m.content);
  const inspect = all.map(blockText).join("\n");
  evidence.woke ||= inspect.includes("dsh-event-inbox: work available");
  evidence.history ||= all.some(b => b.type === "tool_use" && b.id === "complete-current");
  for (const b of latest.filter(b => b.type === "tool_result")) {
    const text = typeof b.content === "string" ? b.content : b.content.map(blockText).join("");
    evidence.results[b.tool_use_id] = { text, error: b.is_error === true };
  }
  if (stage === "setup" && !seen.has("created")) {
    seen.add("created");
    return tool("schedule_create", "create-fixed", {
      title: "Inbox local acceptance",
      prompt: "Drain the Inbox with its two tools.",
      rrule: "DTSTART:20990101T000000Z\nRRULE:FREQ=DAILY;COUNT=1",
      target: "this_session",
    });
  }
  if (stage === "review" && !seen.has("denied") &&
      latest.some(b => blockText(b).includes("Try claiming from the other Session"))) {
    seen.add("denied");
    return tool("event_inbox_claim", "claim-other");
  }
  if (stage === "review" && latest.some(b => b.tool_use_id === "claim-other")) {
    return tool("event_inbox_complete", "complete-other", {
      work_id: "other-session-probe", generation: 1, result: "Must not be committed",
    });
  }
  if (stage === "review" && evidence.woke && !seen.has("claim") &&
      latest.some(b => blockText(b).includes("dsh-event-inbox: work available"))) {
    seen.add("claim");
    return tool("event_inbox_claim", "claim-current");
  }
  if (stage === "review" && latest.some(b => b.tool_use_id === "claim-current")) {
    const { work } = JSON.parse(evidence.results["claim-current"].text);
    assert.equal(work.repo, "org/repo");
    assert.equal(work.head, "a".repeat(40));
    assert.ok(work.comments.some(c => c.body === "Earlier timeline decision"));
    return tool("event_inbox_complete", "complete-current", {
      work_id: work.work_id, generation: work.generation, result: "Verified review from fixed DSH Session",
    });
  }
  return ready;
}

function frame(content) {
  const events = [
    { type: "message_start", message: { id: "inbox-fixture", model: "deepseek-v4-pro", usage: { input_tokens: 3, output_tokens: 0 } } },
    { type: "content_block_start", index: 0, content_block: content },
    { type: "content_block_stop", index: 0 },
    { type: "message_delta", delta: { stop_reason: content.type === "tool_use" ? "tool_use" : "end_turn" }, usage: { output_tokens: 1 } },
    { type: "message_stop" },
  ];
  return events.map(event => `event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`).join("");
}

const server = createServer(async (request, response) => {
  try {
    let data = "";
    for await (const chunk of request) data += chunk;
    const content = decide(JSON.parse(data));
    if (content.type === "tool_use") evidence.calls.push(content.name);
    response.writeHead(200, { "content-type": "text/event-stream" });
    response.end(frame(content));
  } catch (error) {
    failures.push(String(error));
    response.writeHead(400).end("Local fixture assertion failed");
  }
});

await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
const overlay = join(root, `${stage}.patch.yml`);
const insert = [];
if (!useInstalledBundle && stage !== "setup") insert.push({
  id: "inbox-tools", name: join(directory, "tools.mjs"),
  config: { port: Number(portText), sessionId: fixed },
});
insert.push({ id: "inbox-test-policy", name: join(directory, "policy.mjs"),
  config: { stage, taskId, report: receiptReport } });
if (!useInstalledBundle && stage === "review") insert.push({
  id: "inbox-wake", name: join(directory, "wake.mjs"),
  config: { port: Number(portText), sessionId: fixed, taskId },
});
await writeFile(overlay, JSON.stringify([{ insert }]));
const { PATH, WAKE_TOKEN, AGENT_TOKEN } = process.env;
const bundleEnv = {};
if (useInstalledBundle && stage !== "setup") {
  bundleEnv.DSH_INBOX_PORT = portText;
  bundleEnv.DSH_INBOX_SESSION_ID = fixed;
}
if (useInstalledBundle && stage === "review") {
  bundleEnv.DSH_INBOX_SCHEDULE_ID = taskId;
}
const child = new DeepSeekHarness({
  profile, cwd: root, dshHome, patches: [overlay], model: "deepseek-v4-pro",
  initializeTimeoutMs: 45_000, requestTimeoutMs: 45_000,
  env: { PATH, WAKE_TOKEN, AGENT_TOKEN, ...bundleEnv, DSH_AGENTS_HOME: agentsHome,
    DSH_PERMISSION_MODE: "workspace-write", DSH_PRIMARY_RUNTIME: "", DSH_TELEMETRY_DISABLED: "1",
    DEEPSEEK_API_KEY: "local-fixture", DEEPSEEK_BASE_URL: `http://127.0.0.1:${server.address().port}` },
});

async function waitFor(predicate) {
  const limit = Date.now() + 50_000;
  while (Date.now() < limit && failures.length === 0) {
    if (await predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  throw new Error(`Timed out in ${stage}: ${JSON.stringify({ failures, evidence })}`);
}

try {
  if (stage === "setup") {
    assert.equal((await child.session(fixed).run("Create a local fixed Session reminder")).finalResponse, "ready");
    const task = JSON.parse(evidence.results["create-fixed"].text);
    assert.deepEqual(task.target, { kind: "session", sessionId: fixed });
    assert.equal(task.status, "active");
    await writeFile(taskPath, task.id);
  } else if (stage === "review") {
    await child.start();
    assert.equal((await child.session(other).run("Try claiming from the other Session")).finalResponse, "ready");
    for (const id of ["claim-other", "complete-other"]) {
      assert.equal(evidence.results[id].error, true);
      assert.match(evidence.results[id].text, /requires the configured Session/);
    }
    await waitFor(() => evidence.results["complete-current"]);
    assert.deepEqual(JSON.parse(evidence.results["complete-current"].text), { status: "committed" });
    await waitFor(async () => {
      const task = await readFile(receiptReport, "utf8").then(JSON.parse).catch(() => ({}));
      return task.lastDelivery?.targetSessionId === fixed;
    });
  } else {
    const session = await child.resumeSession(fixed);
    assert.equal((await session.run("Check the restored conversation")).finalResponse, "ready");
    assert.equal(evidence.history, true);
    await waitFor(async () => {
      const task = await readFile(receiptReport, "utf8").then(JSON.parse).catch(() => ({}));
      return task.status === "active" && task.lastDelivery?.targetSessionId === fixed;
    });
  }
  assert.deepEqual(failures, []);
  console.log(`DSH_HOST_PASS ${stage}: ${JSON.stringify(evidence)}`);
} finally {
  await child.close();
  await new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
}

// Run the real wake adapter against a substitute Schedule/Session store.
import { appendFileSync } from "node:fs";
import { apply } from "./wake.mjs";

const [port, session, receipt, mode] = process.argv.slice(2);
let dispose;
let finish, fail;
const settled = new Promise((resolve, reject) => { finish = resolve; fail = reject; });
const target = { kind: "session", sessionId: mode === "wrong-target" ? "different" : "fixed" };
apply({
  effect(start) { dispose = start(); },
  logger: {
    warn(error) {
      if (mode === "wrong-target" && error.includes("target the fixed Session")) finish();
      else fail(new Error(error));
    },
  },
  schedule: {
    async view({ id }) {
      if (id !== "inbox-task") throw new Error("Unexpected Schedule task");
      return { status: "active", target };
    },
    async submit(id, candidate) {
      if (id !== "inbox-task" || candidate.text !== "dsh-event-inbox: work available") {
        throw new Error("Unexpected Schedule submission");
      }
      appendFileSync(session, JSON.stringify({ session: "fixed", mode }) + "\n", { flush: true });
      if (mode === "crash") process.kill(process.pid, "SIGKILL");
      appendFileSync(receipt, JSON.stringify({ id, mode }) + "\n", { flush: true });
      if (mode === "wrong-target") fail(new Error("Misconfigured Schedule was woken"));
      else finish();
    },
  },
}, { port: Number(port), taskId: "inbox-task", sessionId: "fixed" });
try {
  await settled;
} finally {
  await dispose();
}

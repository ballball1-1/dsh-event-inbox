import { inboxClient } from "./client.mjs";

export const name = "dsh-event-inbox-wake";
export const inject = ["schedule"];

export function apply(ctx, config) {
  const { port, taskId, sessionId } = config;
  if (!taskId || !sessionId) throw new Error("Configure the fixed Schedule task and Session");
  const call = inboxClient(port, process.env.WAKE_TOKEN);
  ctx.effect(() => {
    const schedule = ctx.schedule;
    let stopped = false;
    let timer;
    let active;
    const run = () => {
      active = tick().catch(error => ctx.logger.warn(String(error))).finally(() => {
        if (!stopped) timer = setTimeout(run, 60_000);
      });
    };
    async function tick() {
      const { pending } = await call("/wake/pending");
      if (!pending || stopped) return;
      const task = await schedule.view({ id: taskId });
      if (stopped) return;
      if (task.status !== "active" || task.target?.kind !== "session"
          || task.target.sessionId !== sessionId) {
        throw new Error("Inbox Schedule task must be active and target the fixed Session");
      }
      await schedule.submit(taskId, { text: "dsh-event-inbox: work available" });
    }
    run();
    return async () => {
      stopped = true;
      clearTimeout(timer);
      await active;
    };
  });
}

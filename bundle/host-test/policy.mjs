export const name = "inbox-acceptance-policy";
export const inject = ["tools", "agents", "schedule"];

export function apply(ctx, { stage, taskId, report }) {
  const allowed = stage === "setup" ? ["schedule_create"] : ["event_inbox_claim", "event_inbox_complete"];
  ctx.on("agent/created", ({ agent }) => {
    agent.ctx.tools.restrict({ allow: allowed });
  });
  if (!taskId) return;
  const save = async () => {
    const task = await ctx.schedule.view({ id: taskId });
    const { writeFile } = await import("node:fs/promises");
    await writeFile(report, JSON.stringify(task));
  };
  ctx.effect(() => {
    const capture = () => void save().catch(error => ctx.logger.warn(String(error)));
    capture();
    return ctx.on("schedule/changed", capture);
  });
}

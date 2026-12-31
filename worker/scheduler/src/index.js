/**
 * Cloudflare Worker Cron Scheduler for lzhang1007/daily-rss.
 * Triggers GitHub Actions via workflow_dispatch on exact schedule without GitHub cron drops.
 *
 * Schedules (UTC):
 * - "20 0 * * *"  -> Daily 08:20 Asia/Shanghai -> daily-rss.yml
 * - "0 1 * * SUN" -> Sunday 09:00 Asia/Shanghai -> weekly-rss.yml
 *
 * Required Secret (set in Cloudflare Dashboard -> Workers -> daily-rss-scheduler -> Settings -> Variables & Secrets):
 * - GITHUB_PAT: Fine-grained PAT with `Actions: Read and write` on lzhang1007/daily-rss
 */

const WEEKLY_CRON = "0 1 * * SUN";

async function dispatchWorkflow(env, workflowFile, inputs, cronExpr) {
  const token = (env.GITHUB_PAT || "").trim();
  if (!token) {
    console.error(
      JSON.stringify({
        level: "error",
        event: "missing_github_pat",
        workflow: workflowFile,
        cron: cronExpr,
        message: "GITHUB_PAT secret is not configured on Worker daily-rss-scheduler",
      }),
    );
    return { ok: false, status: 0, error: "missing_github_pat" };
  }

  const owner = env.GITHUB_OWNER || "lzhang1007";
  const repo = env.GITHUB_REPO || "daily-rss";
  const ref = env.GITHUB_REF || "main";
  const url = `https://api.github.com/repos/${owner}/${repo}/actions/workflows/${workflowFile}/dispatches`;
  const payload = JSON.stringify({ ref, inputs });

  let lastStatus = 0;
  let lastErr = "";

  for (let attempt = 1; attempt <= 2; attempt++) {
    try {
      const resp = await fetch(url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": "2022-11-28",
          "User-Agent": "daily-rss-scheduler/1.0 (Cloudflare Workers)",
          "Content-Type": "application/json",
        },
        body: payload,
      });

      lastStatus = resp.status;
      if (resp.status === 204 || resp.ok) {
        if (resp.body) {
          await resp.body.cancel();
        }
        console.log(
          JSON.stringify({
            level: "info",
            event: "workflow_dispatched",
            workflow: workflowFile,
            ref,
            cron: cronExpr,
            attempt,
            status: resp.status,
          }),
        );
        return { ok: true, status: resp.status };
      }

      const snippet = (await resp.text()).slice(0, 300);
      lastErr = `HTTP ${resp.status}: ${snippet}`;
      console.error(
        JSON.stringify({
          level: "error",
          event: "workflow_dispatch_failed",
          workflow: workflowFile,
          cron: cronExpr,
          attempt,
          status: resp.status,
          error: snippet,
        }),
      );

      // Retry once only on transient 5xx or 429
      if (attempt === 1 && (resp.status >= 500 || resp.status === 429)) {
        await new Promise((r) => setTimeout(r, 1500));
        continue;
      }
      break;
    } catch (err) {
      lastErr = String(err);
      console.error(
        JSON.stringify({
          level: "error",
          event: "workflow_dispatch_exception",
          workflow: workflowFile,
          cron: cronExpr,
          attempt,
          error: lastErr,
        }),
      );
      if (attempt === 1) {
        await new Promise((r) => setTimeout(r, 1500));
        continue;
      }
    }
  }

  return { ok: false, status: lastStatus, error: lastErr };
}

export default {
  async scheduled(controller, env, ctx) {
    const cron = controller.cron || "20 0 * * *";
    const isWeekly = cron === WEEKLY_CRON;
    const workflow = isWeekly
      ? env.WEEKLY_WORKFLOW || "weekly-rss.yml"
      : env.DAILY_WORKFLOW || "daily-rss.yml";
    const inputs = isWeekly
      ? { days: "7", force_notify: "false" }
      : { force_notify: "false", force_ai: "false" };

    const res = await dispatchWorkflow(env, workflow, inputs, cron);
    if (!res.ok) {
      throw new Error(`Dispatch ${workflow} failed: ${res.error || res.status}`);
    }
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return Response.json({
        ok: true,
        worker: "daily-rss-scheduler",
        repo: `${env.GITHUB_OWNER || "lzhang1007"}/${env.GITHUB_REPO || "daily-rss"}`,
        patConfigured: Boolean((env.GITHUB_PAT || "").trim()),
        schedules: {
          daily: "20 0 * * * (08:20 CST)",
          weekly: "0 1 * * SUN (Sun 09:00 CST)",
        },
      });
    }
    return new Response("Not Found", { status: 404 });
  },
};

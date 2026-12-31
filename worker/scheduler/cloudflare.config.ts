export default {
  name: "daily-rss-scheduler",
  main: "./src/index.js",
  compatibility_date: "2026-12-31",
  observability: {
    enabled: true,
    head_sampling_rate: 1,
    logs: {
      enabled: true,
      invocation_logs: true,
    },
    traces: {
      enabled: true,
    },
  },
  triggers: {
    crons: ["20 0 * * *", "0 1 * * SUN"],
  },
  vars: {
    GITHUB_OWNER: "lzhang1007",
    GITHUB_REPO: "daily-rss",
    GITHUB_REF: "main",
    DAILY_WORKFLOW: "daily-rss.yml",
    WEEKLY_WORKFLOW: "weekly-rss.yml",
  },
};

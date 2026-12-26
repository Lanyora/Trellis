import { spawn } from "node:child_process";
import { once } from "node:events";
import { closeSync, openSync } from "node:fs";
import fs from "node:fs/promises";
import net from "node:net";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { test as base } from "@playwright/test";

const REPO_ROOT = path.resolve(fileURLToPath(new URL("../../../", import.meta.url)));

const PLUGIN_FILES = {
  "e2e_demo.py": `"""Editable E2E plugin with a schema-backed label."""
from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from trellis.kernel.plugin import PluginMeta


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", title="E2E Demo")

    label: str = Field("alpha", title="标签", description="保存后写进插件私有目录")


PLUGIN = PluginMeta(
    id="e2e.demo",
    name="E2E Demo",
    version="1.0.0",
    description="可编辑的 E2E 演示插件",
    author="tests",
    requires_launcher=">=0.0.0",
    provides=(),
    inject=(),
    priority=0,
)


def apply(ctx, config):
    target = Path(ctx.plugin_data_dir()) / "applied.json"
    target.write_text(json.dumps({"label": config.label}), encoding="utf-8")
`,
  "e2e_slow.py": `"""E2E plugin whose apply blocks while a test holds its write lane."""
from __future__ import annotations

import time

from pydantic import BaseModel, ConfigDict, Field

from trellis.kernel.plugin import PluginMeta


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", title="E2E Slow")

    delay_seconds: float = Field(0.0, ge=0.0, le=10.0, title="延迟秒数", description="测试用阻塞时长")


PLUGIN = PluginMeta(
    id="e2e.slow",
    name="E2E Slow",
    version="1.0.0",
    description="写操作占用执行道的测试插件",
    author="tests",
    requires_launcher=">=0.0.0",
    provides=(),
    inject=(),
    priority=0,
)


def apply(ctx, config):
    if config.delay_seconds > 0:
        time.sleep(config.delay_seconds)
`,
  "e2e_failed.py": `"""E2E plugin that fails during apply (settings failure card)."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from trellis.kernel.plugin import PluginMeta


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", title="E2E Failed")


PLUGIN = PluginMeta(
    id="e2e.failed",
    name="E2E Failed",
    version="1.0.0",
    description="故意失败的插件",
    author="tests",
    requires_launcher=">=0.0.0",
    provides=(),
    inject=(),
    priority=0,
)


def apply(ctx, config):
    raise RuntimeError("intentional e2e failure")
`,
  "e2e_brokenui.py": `"""E2E plugin registering a contribution whose module does not exist."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from trellis.kernel.plugin import PluginMeta


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", title="E2E Broken UI")


PLUGIN = PluginMeta(
    id="e2e.brokenui",
    name="E2E Broken UI",
    version="1.0.0",
    description="注册一个缺失的视图贡献",
    author="tests",
    requires_launcher=">=0.0.0",
    provides=(),
    inject=("webui",),
    priority=10,
)


def apply(ctx, config):
    webui = ctx.require("webui")
    return webui.register_view(
        {
            "id": "e2e-broken",
            "title": "E2E Broken View",
            "order": 30,
            "nav": True,
            "es_module": "/assets/plugins/e2e.brokenui/missing.js",
        }
    )
`,
  "e2e_jobs.py": `"""E2E plugin with a completed managed background job for the system view."""
from __future__ import annotations

import time

from pydantic import BaseModel, ConfigDict

from trellis.kernel.plugin import PluginMeta


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", title="E2E Jobs")


PLUGIN = PluginMeta(
    id="e2e.jobs",
    name="E2E Jobs",
    version="1.0.0",
    description="提交一个受管后台任务的测试插件",
    author="tests",
    requires_launcher=">=0.0.0",
    provides=(),
    inject=(),
    priority=0,
)


def apply(ctx, config):
    def work(job):
        time.sleep(0.2)
        return "done"

    ctx.jobs.submit("e2e-task", work)
`,
};

const WORKBENCH_FILES = {
  "wb.one.yml": `schema_version: 1
id: wb.one
title: 工作台一
description: 只启用 E2E Demo（测试用工作台）
plugins:
  enable:
    - e2e.demo
`,
  "wb.two.yml": `schema_version: 1
id: wb.two
title: 工作台二
description: 只启用 E2E Jobs（测试用工作台）
plugins:
  enable:
    - e2e.jobs
`,
  "wb.invalid.yml": `schema_version: 1
id: wb.invalid
title: 缺少提供者的工作台
description: 需要不存在的服务 tools.search
plugins:
  enable:
    - e2e.demo
services:
  required:
    - tools.search
`,
  "wb.fail.yml": `schema_version: 1
id: wb.fail
title: 失败回滚示例
description: 包含故意失败的 E2E 插件
plugins:
  enable:
    - e2e.demo
    - e2e.failed
`,
};

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function freePort() {
  return await new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      const port = typeof address === "object" && address ? address.port : 0;
      server.close(() => resolve(port));
    });
  });
}

async function readLog(logPath) {
  try {
    return await fs.readFile(logPath, "utf8");
  } catch {
    return "";
  }
}

async function waitForHealth(baseURL, child, logPath) {
  const deadline = Date.now() + 30_000;
  let lastError = null;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(
        `Trellis test server exited early (code ${child.exitCode}).\n${await readLog(logPath)}`,
      );
    }
    try {
      const response = await fetch(`${baseURL}/api/health`);
      if (response.ok) {
        const payload = await response.json();
        if (payload.status === "ok" || payload.status === "degraded") return;
      }
    } catch (error) {
      lastError = error;
    }
    await delay(100);
  }
  throw new Error(
    `Trellis test server did not become ready: ${lastError?.message || "timeout"}\n` +
      (await readLog(logPath)),
  );
}

async function waitForTestPlugins(baseURL) {
  const deadline = Date.now() + 15_000;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`${baseURL}/api/plugins`);
      if (response.ok) {
        const payload = await response.json();
        const plugins = Array.isArray(payload?.plugins) ? payload.plugins : [];
        if (
          plugins.some((plugin) => plugin.id === "e2e.demo" && plugin.state === "active") &&
          plugins.some((plugin) => plugin.id === "e2e.jobs" && plugin.state === "active")
        ) {
          return;
        }
      }
    } catch {
      // The health endpoint may be ready a beat before the projection settles.
    }
    await delay(100);
  }
  throw new Error("test plugins did not appear in /api/plugins");
}

async function startServer() {
  const homeParent = path.join(REPO_ROOT, "tmp", "e2e");
  await fs.mkdir(homeParent, { recursive: true });
  const home = await fs.mkdtemp(path.join(homeParent, "home-"));
  const pluginsDir = path.join(home, "plugins");
  await fs.mkdir(pluginsDir, { recursive: true });
  await Promise.all(
    Object.entries(PLUGIN_FILES).map(([name, source]) =>
      fs.writeFile(path.join(pluginsDir, name), source, "utf8"),
    ),
  );
  const workbenchesDir = path.join(home, "workbenches");
  await fs.mkdir(workbenchesDir, { recursive: true });
  await Promise.all(
    Object.entries(WORKBENCH_FILES).map(([name, source]) =>
      fs.writeFile(path.join(workbenchesDir, name), source, "utf8"),
    ),
  );
  const logPath = path.join(home, "server.log");
  const logFd = openSync(logPath, "a");
  const port = await freePort();
  const baseURL = `http://127.0.0.1:${port}`;
  const env = { ...process.env };
  env.PYTHONPATH = [path.join(REPO_ROOT, "src"), env.PYTHONPATH]
    .filter(Boolean)
    .join(path.delimiter);
  const python = process.env.TRELLIS_PYTHON || "python";
  const child = spawn(
    python,
    ["-m", "trellis", "--workspace", home, "--port", String(port), "--no-browser"],
    { cwd: REPO_ROOT, env, stdio: ["ignore", logFd, logFd] },
  );
  closeSync(logFd);
  let spawnError = null;
  child.once("error", (error) => {
    spawnError = error;
  });
  try {
    await Promise.race([
      once(child, "spawn"),
      delay(5_000).then(() => {
        if (child.pid === undefined) throw new Error("Trellis process did not spawn");
      }),
    ]);
    if (spawnError) throw spawnError;
    await waitForHealth(baseURL, child, logPath);
    await waitForTestPlugins(baseURL);
  } catch (error) {
    try {
      child.kill();
    } catch {
      // The process may already be gone; the startup error is still reported.
    }
    if (child.exitCode === null) {
      await Promise.race([once(child, "exit"), delay(5_000)]);
      if (child.exitCode === null) {
        try {
          child.kill("SIGKILL");
        } catch {
          // Best-effort cleanup; the startup error below stays the failure.
        }
      }
    }
    await fs
      .rm(home, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
      .catch(() => {
        // A leftover temp Home must not hide the real startup error.
      });
    throw error;
  }

  return {
    baseURL,
    port,
    home,
    async stop() {
      if (child.exitCode === null) {
        child.kill();
        await Promise.race([once(child, "exit"), delay(5_000)]);
        if (child.exitCode === null) child.kill("SIGKILL");
      }
      await fs.rm(home, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
    },
  };
}

export const test = base.extend({
  server: [
    async ({}, use) => {
      const server = await startServer();
      try {
        await use(server);
      } finally {
        await server.stop();
      }
    },
    { scope: "worker" },
  ],
  // Workbench switching changes plugin enabled sets. Give those specs their own
  // launcher + temp Home so they never disturb the baseui spec's shared server.
  workbenchServer: [
    async ({}, use) => {
      const server = await startServer();
      try {
        await use(server);
      } finally {
        await server.stop();
      }
    },
    { scope: "worker" },
  ],
});

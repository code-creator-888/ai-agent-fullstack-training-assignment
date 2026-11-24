import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, it } from "node:test";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import projectMemoryExtension from "../extension/project-memory.ts";
import { MEMORY_DIRNAME, MemoryError, ProjectMemory } from "../src/memory-store.ts";

/**
 * 这一层测的是「工具 execute 往存储层传了什么」。
 *
 * 为什么必须单独测：execute 是纯回调，不需要模型就能跑；而 memory-store.test.ts 全部直调
 * ProjectMemory —— 工具层漏传某个参数（比如 id），存储层测试照样全绿，真实会话却会
 * 「按 A 写、按 B 读」。这正是仓库规范里「只有直接构造的测试能命中，真实调用走不到」。
 *
 * 假 pi 只实现扩展用到的两个方法：registerTool 收集工具，on 收集事件处理器。
 */
type ToolDef = {
  name: string;
  execute: (
    toolCallId: string,
    params: Record<string, unknown>,
    signal: AbortSignal | undefined,
    onUpdate: ((update: unknown) => void) | undefined,
    ctx: { cwd: string },
  ) => Promise<{ content: Array<{ text: string }>; details: Record<string, unknown> }>;
};
type Handler = (event: { systemPrompt: string }, ctx: { cwd: string }) => { systemPrompt?: string } | undefined;

function harness(): { tools: Map<string, ToolDef>; handlers: Map<string, Handler> } {
  const tools = new Map<string, ToolDef>();
  const handlers = new Map<string, Handler>();
  const pi = {
    registerTool: (def: ToolDef) => {
      tools.set(def.name, def);
    },
    on: (event: string, handler: Handler) => {
      handlers.set(event, handler);
      return () => {};
    },
  } as unknown as ExtensionAPI;
  projectMemoryExtension(pi);
  return { tools, handlers };
}

const created: string[] = [];
function sandbox(): string {
  const root = mkdtempSync(join(tmpdir(), "pi-ext-"));
  created.push(root);
  const project = join(root, "auth-service");
  mkdirSync(join(project, "tests"), { recursive: true });
  writeFileSync(join(project, "tests", "test_session.py"), "def test_ttl():\n    assert True\n", "utf8");
  return project;
}

after(() => {
  for (const root of created) rmSync(root, { recursive: true, force: true });
});

const BODY = "测试路径：tests/test_session.py\n运行命令：uv run python -m pytest tests/test_session.py -q";
const SOURCES = [{ path: "tests/test_session.py", note: "会话测试文件" }];

function callTool(
  tools: Map<string, ToolDef>,
  name: string,
  params: Record<string, unknown>,
  cwd: string,
): Promise<{ content: Array<{ text: string }>; details: Record<string, unknown> }> {
  const tool = tools.get(name);
  assert.ok(tool, `扩展没有注册工具 ${name}`);
  return tool.execute("call-1", params, undefined, undefined, { cwd });
}

describe("memory_remember 的 execute", () => {
  it("模型传了 id 就按这个 id 落盘，之后能按同一个 id 读回来", async () => {
    const { tools } = harness();
    const cwd = sandbox();
    const result = await callTool(
      tools,
      "memory_remember",
      { id: "testing/session-entry", type: "testing", title: "会话测试入口", body: BODY, sources: SOURCES },
      cwd,
    );

    // 漏传 id 时这里会变成自动生成的 slug，而模型下一步会按 testing/session-entry 去 recall
    assert.equal(result.details.id, "testing/session-entry");
    const path = join(cwd, MEMORY_DIRNAME, "memories", "testing", "session-entry.md");
    assert.equal(result.details.path, path);
    assert.ok(existsSync(path), `记忆文件没有落在 ${path}`);
    assert.ok(new ProjectMemory(cwd).read("testing/session-entry").body.includes("tests/test_session.py"));
  });

  it("不传 id 时按类型+标题生成，返回的 id 同样可以直接读回", async () => {
    const { tools } = harness();
    const cwd = sandbox();
    const result = await callTool(tools, "memory_remember", { type: "testing", title: "会话测试入口", body: BODY }, cwd);

    const id = String(result.details.id);
    assert.notEqual(id, "");
    assert.deepEqual(
      new ProjectMemory(cwd).list().map((meta) => meta.id),
      [id],
    );
    assert.ok(existsSync(String(result.details.path)));
  });

  it("execute 报错时把存储层的错误原样抛出来，而不是返回一条假的成功", async () => {
    const { tools } = harness();
    const cwd = sandbox();
    await callTool(tools, "memory_remember", { id: "testing/session-entry", type: "testing", title: "t", body: BODY }, cwd);
    await assert.rejects(
      callTool(tools, "memory_remember", { id: "testing/session-entry", type: "testing", title: "t", body: BODY }, cwd),
      (error: unknown) => error instanceof MemoryError && error.code === "MEMORY_EXISTS",
    );
  });
});

describe("memory_recall 的 execute", () => {
  it("按 id 读全文并核对来源现状", async () => {
    const { tools } = harness();
    const cwd = sandbox();
    await callTool(tools, "memory_remember", { id: "testing/session-entry", type: "testing", title: "会话测试入口", body: BODY, sources: SOURCES }, cwd);

    const result = await callTool(tools, "memory_recall", { id: "testing/session-entry" }, cwd);
    const text = result.content.map((part) => part.text).join("\n");
    assert.match(text, /tests\/test_session\.py/);
    assert.match(text, /存在，与写入时一致/);
    assert.equal(result.details.id, "testing/session-entry");
  });

  it("按关键词检索时返回可继续读的 id", async () => {
    const { tools } = harness();
    const cwd = sandbox();
    await callTool(tools, "memory_remember", { id: "testing/session-entry", type: "testing", title: "会话测试入口", body: BODY }, cwd);

    const result = await callTool(tools, "memory_recall", { query: "会话" }, cwd);
    assert.deepEqual(result.details.ids, ["testing/session-entry"]);
  });
});

describe("memory_update / memory_forget 的 execute", () => {
  it("更新走的是同一个 id，版本自增并把 note 写进 log.md", async () => {
    const { tools } = harness();
    const cwd = sandbox();
    await callTool(tools, "memory_remember", { id: "testing/session-entry", type: "testing", title: "会话测试入口", body: BODY }, cwd);

    const result = await callTool(
      tools,
      "memory_update",
      { id: "testing/session-entry", body: "测试路径：tests/auth/test_session.py", note: "会话测试已迁移" },
      cwd,
    );
    assert.equal(result.details.version, 2);
    const log = readFileSync(join(cwd, MEMORY_DIRNAME, "log.md"), "utf8");
    assert.match(log, /会话测试已迁移/);
    assert.match(new ProjectMemory(cwd).read("testing/session-entry").body, /tests\/auth\/test_session\.py/);
  });

  it("空的 title 在工具层就报 MEMORY_INVALID，不会静默跳过", async () => {
    const { tools } = harness();
    const cwd = sandbox();
    await callTool(tools, "memory_remember", { id: "testing/session-entry", type: "testing", title: "会话测试入口", body: BODY }, cwd);

    await assert.rejects(
      callTool(tools, "memory_update", { id: "testing/session-entry", title: "  " }, cwd),
      (error: unknown) => error instanceof MemoryError && error.code === "MEMORY_INVALID",
    );
  });

  it("删除后文件消失，log.md 留下原因", async () => {
    const { tools } = harness();
    const cwd = sandbox();
    const written = await callTool(tools, "memory_remember", { id: "testing/session-entry", type: "testing", title: "会话测试入口", body: BODY }, cwd);

    await callTool(tools, "memory_forget", { id: "testing/session-entry", reason: "测试已随会话迁移删除" }, cwd);
    assert.equal(existsSync(String(written.details.path)), false);
    assert.match(readFileSync(join(cwd, MEMORY_DIRNAME, "log.md"), "utf8"), /测试已随会话迁移删除/);
  });
});

describe("before_agent_start 注入的目录", () => {
  it("用 ctx.cwd 定位记忆目录，与工具操作的是同一个目录", async () => {
    const { tools, handlers } = harness();
    const cwd = sandbox();
    const other = sandbox();
    await callTool(tools, "memory_remember", { id: "testing/session-entry", type: "testing", title: "会话测试入口", body: BODY }, cwd);

    const handler = handlers.get("before_agent_start");
    assert.ok(handler, "扩展没有注册 before_agent_start");
    // 故意让进程 cwd 与 ctx.cwd 不同：注入必须以 ctx.cwd 为准，否则会话里看到的目录和工具写的目录分叉
    assert.equal(handler({ systemPrompt: "BASE" }, { cwd: other }), undefined);
    const injected = handler({ systemPrompt: "BASE" }, { cwd });
    assert.ok(injected?.systemPrompt);
    assert.match(injected.systemPrompt, /testing\/session-entry/);
    assert.match(injected.systemPrompt, new RegExp(join(cwd, MEMORY_DIRNAME).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  });
});

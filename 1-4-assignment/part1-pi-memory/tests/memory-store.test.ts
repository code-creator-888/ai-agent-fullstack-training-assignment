import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync, existsSync, mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, it } from "node:test";
import { MEMORY_DIRNAME, MemoryError, ProjectMemory } from "../src/memory-store.ts";

/** 每个用例一个独立项目根：记忆是"跟着项目走"的，用例之间不能互相看见。 */
function sandboxProject(name = "auth-service"): string {
  const root = mkdtempSync(join(tmpdir(), "pi-memory-"));
  const project = join(root, name);
  mkdirSync(join(project, "tests"), { recursive: true });
  mkdirSync(join(project, "docs"), { recursive: true });
  writeFileSync(join(project, "tests", "test_session.py"), "def test_ttl():\n    assert True\n", "utf8");
  writeFileSync(join(project, "docs", "testing.md"), "- 测试文件：tests/test_session.py\n", "utf8");
  return project;
}

const created: string[] = [];
function project(name?: string): string {
  const root = sandboxProject(name);
  created.push(root);
  return root;
}

after(() => {
  for (const root of created) rmSync(join(root, ".."), { recursive: true, force: true });
});

const SAMPLE = {
  type: "testing",
  title: "会话测试入口",
  description: "会话测试的路径与运行命令",
  body: "测试路径：tests/test_session.py\n运行命令：uv run python -m pytest tests/test_session.py -q",
  tags: ["测试", "会话"],
  sources: [{ path: "tests/test_session.py", note: "会话测试文件" }, { path: "docs/testing.md", note: "测试说明" }],
};

describe("写入", () => {
  it("remember 把记录写进磁盘，并返回真实保存路径", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    const result = memory.remember(SAMPLE);

    assert.equal(result.created, true);
    assert.equal(result.version, 1);
    assert.ok(existsSync(result.path), "返回的路径必须真实存在");
    assert.ok(result.path.startsWith(join(root, MEMORY_DIRNAME)), "记忆必须落在项目目录里");
    assert.match(readFileSync(result.path, "utf8"), /tests\/test_session\.py/);
  });

  it("同一 ID 重复 remember 会失败，逼调用方改用 update", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    memory.remember({ ...SAMPLE, id: "testing/session-entry" });
    assert.throws(
      () => memory.remember({ ...SAMPLE, id: "testing/session-entry" }),
      (error: unknown) => error instanceof MemoryError && error.code === "MEMORY_EXISTS",
    );
  });

  it("写记忆时给每条来源算指纹，并把目录与变更历史一起维护", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    const result = memory.remember(SAMPLE);

    const record = memory.read(result.id);
    assert.equal(record.sources.length, 2);
    assert.ok(record.sources.every((source) => typeof source.sha256 === "string" && source.sha256.length === 64));
    assert.ok(record.sources.every((source) => typeof source.seen_at === "string"));

    const index = readFileSync(join(root, MEMORY_DIRNAME, "index.md"), "utf8");
    assert.match(index, /会话测试入口/, "目录里必须能看到这条记忆");
    const log = readFileSync(join(root, MEMORY_DIRNAME, "log.md"), "utf8");
    assert.match(log, /remember/);
  });

  it("拒绝穿越路径的记忆 ID", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    assert.throws(
      () => memory.remember({ ...SAMPLE, id: "../../escape" }),
      (error: unknown) => error instanceof MemoryError && error.code === "MEMORY_INVALID",
    );
  });
});

describe("按项目查找并读取", () => {
  it("新实例（等价于新会话）能读到上一个实例写下的记忆", () => {
    const root = project();
    new ProjectMemory(root).remember(SAMPLE);

    const freshProcess = new ProjectMemory(root);
    const hits = freshProcess.recall("会话测试");
    assert.equal(hits.length, 1);
    assert.equal(hits[0].title, "会话测试入口");
    assert.deepEqual(
      hits[0].sources.map((source) => [source.path, source.exists, source.changed]),
      [
        ["tests/test_session.py", true, false],
        ["docs/testing.md", true, false],
      ],
    );
  });

  it("按 id 读全文；不存在的 id 给出可操作的提示", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    memory.remember({ ...SAMPLE, id: "testing/session-entry" });

    assert.match(memory.read("testing/session-entry").body, /运行命令/);
    assert.throws(
      () => memory.read("testing/nope"),
      (error: unknown) => error instanceof MemoryError && error.code === "MEMORY_NOT_FOUND",
    );
  });

  it("来源文件被改过时，检索结果标出 changed，不假装记忆还成立", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    memory.remember(SAMPLE);
    writeFileSync(join(root, "docs", "testing.md"), "- 测试文件：tests/auth/test_session.py\n", "utf8");
    const hits = memory.recall("会话测试");
    const issue = hits[0].sources.find((source) => source.path === "docs/testing.md");
    assert.equal(issue?.exists, true);
    assert.equal(issue?.changed, true);
  });

  it("来源文件被删掉时标出 missing", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    memory.remember(SAMPLE);
    rmSync(join(root, "tests", "test_session.py"));
    const issue = memory.recall("会话测试")[0].sources.find((source) => source.path === "tests/test_session.py");
    assert.equal(issue?.exists, false);
  });

  it("不同项目各记各的，互不可见", () => {
    const a = project("proj-a");
    const b = project("proj-b");
    new ProjectMemory(a).remember(SAMPLE);
    assert.equal(new ProjectMemory(b).list().length, 0);
    assert.equal(new ProjectMemory(a).list().length, 1);
  });
});

describe("更新", () => {
  it("update 自增版本、替换正文与来源，并在 log 里留下原因", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    const { id } = memory.remember(SAMPLE);

    const result = memory.update(
      id,
      {
        body: "测试路径：tests/auth/test_session.py\n运行命令：uv run python -m pytest tests/auth/test_session.py -q",
        sources: [{ path: "docs/testing.md", note: "测试说明已同步新路径" }],
      },
      "会话测试迁到 tests/auth 下",
    );

    assert.equal(result.version, 2);
    assert.deepEqual(result.changed, ["body", "sources"]);
    const record = memory.read(id);
    assert.match(record.body, /tests\/auth\/test_session\.py/);
    assert.equal(record.sources.length, 1);
    assert.match(readFileSync(join(root, MEMORY_DIRNAME, "log.md"), "utf8"), /v1→v2/);
  });

  it("没有任何字段变化的 update 直接报错，不制造假版本", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    const { id } = memory.remember(SAMPLE);
    assert.throws(
      () => memory.update(id, { title: SAMPLE.title }),
      (error: unknown) => error instanceof MemoryError && error.code === "MEMORY_NO_CHANGE",
    );
    assert.equal(memory.read(id).version, 1);
  });

  it("空标题报 MEMORY_INVALID，而不是被静默跳过落到 MEMORY_NO_CHANGE", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    const { id } = memory.remember(SAMPLE);
    assert.throws(
      () => memory.update(id, { title: "   " }),
      (error: unknown) => error instanceof MemoryError && error.code === "MEMORY_INVALID",
    );
    assert.equal(memory.read(id).title, SAMPLE.title);
  });
});

describe("删除", () => {
  it("remove 删掉记忆文件，但 log 里留下谁因为什么删的", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    const { id, path } = memory.remember(SAMPLE);

    const result = memory.remove(id, "测试入口已废弃");
    assert.equal(result.removed, true);
    assert.equal(existsSync(path), false);
    assert.match(readFileSync(join(root, MEMORY_DIRNAME, "log.md"), "utf8"), /forget/);
    assert.throws(
      () => memory.read(id),
      (error: unknown) => error instanceof MemoryError && error.code === "MEMORY_NOT_FOUND",
    );
    assert.equal(memory.list().length, 0);
    assert.match(readFileSync(join(root, MEMORY_DIRNAME, "index.md"), "utf8"), /（空）/);
  });
});

describe("会话注入摘要", () => {
  it("digest 只给目录不给正文，没有记忆时返回空串", () => {
    const root = project();
    const memory = new ProjectMemory(root);
    assert.equal(memory.digest(), "");
    memory.remember(SAMPLE);
    const digest = memory.digest();
    assert.match(digest, /会话测试入口/);
    assert.doesNotMatch(digest, /运行命令：/, "正文不该进系统提示词");
  });
});

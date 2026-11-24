import { resolve } from "node:path";
import { ProjectMemory } from "../src/memory-store.ts";

/**
 * 记忆目录的检查入口（不经模型）：用来在终端里直接看"盘上到底存了什么"。
 *
 *   node scripts/memory-cli.ts list    [--root <项目目录>]
 *   node scripts/memory-cli.ts read    <id>
 *   node scripts/memory-cli.ts digest
 *   node scripts/memory-cli.ts verify        # 逐条核对来源文件还在不在、变没变
 *   node scripts/memory-cli.ts forget  <id> [原因]
 */

const argv = process.argv.slice(2);
const rootIndex = argv.indexOf("--root");
const root = rootIndex >= 0 ? resolve(argv[rootIndex + 1]) : process.cwd();
const rest = rootIndex >= 0 ? [...argv.slice(0, rootIndex), ...argv.slice(rootIndex + 2)] : argv;
const [command, ...args] = rest;
const memory = new ProjectMemory(root);

function header(text: string): void {
  console.log(`\n== ${text} ==`);
}

switch (command) {
  case "list": {
    const metas = memory.list();
    header(`项目 ${memory.project} · ${memory.dir}`);
    console.log(`记忆条数：${metas.length}`);
    for (const meta of metas) {
      console.log(`- ${meta.id} (v${meta.version}) ${meta.title} · ${meta.updated_at}`);
    }
    break;
  }
  case "read": {
    const record = memory.read(args[0] ?? "");
    header(`记忆 ${record.id}`);
    console.log(record.body);
    console.log("\n来源：");
    for (const source of record.sources) {
      const issue = memory.inspectSource(source);
      const state = issue.exists ? (issue.changed ? "changed" : "ok") : "missing";
      console.log(`- ${source.path} [${state}] ${source.note ?? ""}`);
    }
    console.log(`\n文件：${record.path}`);
    break;
  }
  case "digest": {
    header("注入系统提示词的摘要");
    console.log(memory.digest() || "（空：本项目还没有长期记忆）");
    break;
  }
  case "verify": {
    header(`逐条核对来源（项目 ${memory.project}）`);
    const metas = memory.list();
    if (metas.length === 0) console.log("（空：本项目还没有长期记忆）");
    let problems = 0;
    for (const meta of metas) {
      const record = memory.read(meta.id);
      for (const source of record.sources) {
        const issue = memory.inspectSource(source);
        if (!issue.exists || issue.changed) problems += 1;
        const state = issue.exists ? (issue.changed ? "CHANGED" : "OK     ") : "MISSING";
        console.log(`${state} ${meta.id} ← ${source.path}`);
      }
    }
    console.log(`\n问题来源：${problems} 条`);
    process.exitCode = problems === 0 ? 0 : 1;
    break;
  }
  case "forget": {
    const result = memory.remove(args[0] ?? "", args.slice(1).join(" ") || "命令行删除");
    header("已删除");
    console.log(`- ${result.id}\n- ${result.path}`);
    break;
  }
  default: {
    console.error("用法：memory-cli.ts <list|read|digest|verify|forget> [参数] [--root <项目目录>]");
    process.exitCode = 2;
  }
}

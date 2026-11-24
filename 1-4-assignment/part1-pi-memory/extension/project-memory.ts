import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { ProjectMemory, type MemorySource, type UpdatePatch } from "../src/memory-store.ts";

/**
 * 把项目长期记忆挂到 pi 上：四个动作各一个工具。
 *
 * 为什么是"工具"而不是"系统提示词里塞一段记忆"：
 * 记忆的正文可能很长，塞进提示词等于每次都替模型决定"这条用得上"；
 * 交给模型按需检索，才是长期记忆该有的用法（先看目录，再取正文）。
 *
 * 工具名不追求某种约定，但四个动作必须齐全：写、查（含读）、改、删。
 * 每个工具的结果里都回传真实磁盘路径 —— 汇报"存好了"必须能指出存在哪儿。
 */

const SourceSchema = Type.Object({
  path: Type.String({ description: "来源路径：仓库内相对路径（如 tests/test_session.py）或 URL" }),
  note: Type.Optional(Type.String({ description: "这条来源里看到了什么，一句话" })),
  seen_at: Type.Optional(Type.String({ description: "观测时间的 ISO 字符串；不填按当前时间" })),
});

const rememberParams = Type.Object({
  type: Type.String({ description: "记忆类型，例如 testing / architecture / command / decision" }),
  title: Type.String({ description: "一句话标题，检索时权重最高" }),
  body: Type.String({ description: "正文：要记住的事实本身，带上条件与取值" }),
  description: Type.Optional(Type.String({ description: "一句话描述，出现在目录里" })),
  tags: Type.Optional(Type.Array(Type.String(), { description: "标签" })),
  sources: Type.Optional(Type.Array(SourceSchema, { description: "来源：这个事实是从哪儿看到的" })),
  id: Type.Optional(Type.String({ description: "自定义 ID，如 testing/session-entry；不填按类型+标题生成" })),
});

const recallParams = Type.Object({
  id: Type.Optional(Type.String({ description: "已知记忆 ID 时直接读全文" })),
  query: Type.Optional(Type.String({ description: "按关键词检索：标题/描述/标签/类型/正文" })),
  limit: Type.Optional(Type.Number({ description: "最多返回几条，默认 10" })),
  check_sources: Type.Optional(
    Type.Boolean({ description: "是否核对来源文件现在是否存在、内容是否变过，默认 true" }),
  ),
});

const updateParams = Type.Object({
  id: Type.String({ description: "要更新的记忆 ID" }),
  title: Type.Optional(Type.String()),
  description: Type.Optional(Type.String()),
  tags: Type.Optional(Type.Array(Type.String())),
  body: Type.Optional(Type.String({ description: "新的正文；给了就整体替换" })),
  sources: Type.Optional(Type.Array(SourceSchema, { description: "新的来源列表；给了就整体替换" })),
  note: Type.Optional(Type.String({ description: "这次为什么改，会写进 log.md" })),
});

const forgetParams = Type.Object({
  id: Type.String({ description: "要删除的记忆 ID" }),
  reason: Type.Optional(Type.String({ description: "为什么删；会写进 log.md" })),
});

function sourceLine(source: MemorySource): string {
  const note = source.note ? ` — ${source.note}` : "";
  const seen = source.seen_at ? `（观测于 ${source.seen_at}）` : "";
  return `  - ${source.path}${seen}${note}`;
}

export default function projectMemoryExtension(pi: ExtensionAPI): void {
  const memoryOf = (cwd: string): ProjectMemory => new ProjectMemory(cwd);

  pi.registerTool({
    name: "memory_remember",
    label: "记忆写入",
    description:
      "把一个关于本项目的长期事实写进项目记忆（.pi/project-memory）。必须先看过来源再调用；sources 里写清依据文件和看到的内容。",
    promptSnippet: "memory_remember：把项目长期事实连同来源写进项目记忆",
    promptGuidelines: [
      "从仓库里读到的事实要记住时，用 memory_remember，并在 sources 里写清文件路径与看到的内容。",
      "同一 ID 已存在时 memory_remember 会失败；改已有记忆请用 memory_update。",
    ],
    executionMode: "sequential",
    parameters: rememberParams,
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      const memory = memoryOf(ctx.cwd);
      const result = memory.remember({
        // id 必须透传：schema 里教了模型自定义 ID，漏传就等于让它按 A 写、按 B 读
        id: params.id,
        type: params.type,
        title: params.title,
        body: params.body,
        description: params.description,
        tags: params.tags,
        sources: params.sources as MemorySource[] | undefined,
      });
      return {
        content: [
          {
            type: "text",
            text: [
              `已写入项目记忆：${result.id}（v${result.version}）`,
              `实际保存路径：${result.path}`,
              `记忆目录：${memory.dir}`,
            ].join("\n"),
          },
        ],
        details: { action: "remember", id: result.id, path: result.path, version: result.version },
      };
    },
  });

  pi.registerTool({
    name: "memory_recall",
    label: "记忆检索",
    description:
      "在本项目的长期记忆里检索。给 id 读全文；给 query 按关键词排序返回多条；不核对来源时传 check_sources=false。返回里带 path_exists / changed，用来判断记忆还成不成立。",
    promptSnippet: "memory_recall：先按目录检索项目记忆，再取需要的正文与来源核对结果",
    promptGuidelines: ["回答项目事实前先 memory_recall；来源 changed=true 说明依据已变，需要重新核对并 memory_update。"],
    executionMode: "sequential",
    parameters: recallParams,
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      const memory = memoryOf(ctx.cwd);
      if (params.id && params.id.trim() !== "") {
        const record = memory.read(params.id);
        const issues = params.check_sources === false ? [] : record.sources.map((source) => memory.inspectSource(source));
        const verify = issues
          .map((issue) => `  - ${issue.path}：${issue.exists ? (issue.changed ? "存在，但内容已变" : "存在，与写入时一致") : "不存在"}`)
          .join("\n");
        return {
          content: [
            {
              type: "text",
              text: [
                `记忆 ${record.id}（${record.type}，v${record.version}，更新于 ${record.updated_at}）`,
                `标题：${record.title}`,
                record.description ? `描述：${record.description}` : "",
                record.tags.length > 0 ? `标签：${record.tags.join("、")}` : "",
                "",
                record.body,
                "",
                "来源：",
                ...record.sources.map(sourceLine),
                verify ? `来源核对：\n${verify}` : "",
                `文件：${record.path}`,
              ]
                .filter((line) => line !== "")
                .join("\n"),
            },
          ],
          details: { action: "recall", id: record.id, issues },
        };
      }

      const hits = memory.recall(params.query, params.limit ?? 10);
      if (hits.length === 0) {
        const known = memory.list().map((meta) => meta.id);
        return {
          content: [
            {
              type: "text",
              text:
                known.length === 0
                  ? `项目记忆目录 ${memory.dir} 还是空的：本项目还没有任何长期记忆。`
                  : `没有命中 ${params.query ?? ""}；现有记忆：${known.join("、")}`,
            },
          ],
          details: { action: "recall", hits: 0, ids: known },
        };
      }
      const lines = hits.map((hit) => {
        const sourceText = hit.sources
          .map((issue) => `${issue.path}[${issue.exists ? (issue.changed ? "changed" : "ok") : "missing"}]`)
          .join("、");
        return `- ${hit.id}（v${hit.version}）${hit.title}${hit.description ? ` · ${hit.description}` : ""}\n  来源：${sourceText || "（未记录）"}`;
      });
      return {
        content: [
          {
            type: "text",
            text: [
              `命中 ${hits.length} 条（目录 ${memory.dir}）：`,
              ...lines,
              "读全文用 memory_recall id=<ID>；来源标记 missing/changed 的，先回仓库核对再决定是否 memory_update。",
            ].join("\n"),
          },
        ],
        details: { action: "recall", hits: hits.length, ids: hits.map((hit) => hit.id) },
      };
    },
  });

  pi.registerTool({
    name: "memory_update",
    label: "记忆更新",
    description:
      "更新已有记忆的正文/标题/描述/标签/来源，版本号自增并写入 log.md。只给真正变化的字段；没有任何变化会报错。",
    promptSnippet: "memory_update：项目事实变了，用新版本覆盖旧记忆，旧版本号留在 log.md 里",
    promptGuidelines: ["发现记忆与仓库现状不一致时，先核对再 memory_update，并在 note 里写清依据。"],
    executionMode: "sequential",
    parameters: updateParams,
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      const memory = memoryOf(ctx.cwd);
      const patch: UpdatePatch = {
        title: params.title,
        description: params.description,
        tags: params.tags,
        body: params.body,
        sources: params.sources as MemorySource[] | undefined,
      };
      const result = memory.update(params.id, patch, params.note);
      return {
        content: [
          {
            type: "text",
            text: [
              `已更新记忆：${result.id} → v${result.version}（改动：${result.changed.join("、")}）`,
              `实际保存路径：${result.path}`,
            ].join("\n"),
          },
        ],
        details: { action: "update", id: result.id, path: result.path, version: result.version },
      };
    },
  });

  pi.registerTool({
    name: "memory_forget",
    label: "记忆删除",
    description: "删除一条项目记忆（删除记忆文件），并在 log.md 留下一条删除记录与原因。",
    promptSnippet: "memory_forget：事实被推翻且无需保留时删除记忆，并在 log.md 说明原因",
    parameters: forgetParams,
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      const memory = memoryOf(ctx.cwd);
      const result = memory.remove(params.id, params.reason);
      return {
        content: [
          { type: "text", text: `已删除记忆：${result.id}\n原文件：${result.path}\n删除记录已写入 ${memory.dir}/log.md` },
        ],
        details: { action: "forget", id: result.id, path: result.path },
      };
    },
  });

  // 会话一开始就把"有哪些记忆"的目录注入系统提示词：模型知道该去查，才可能真去查。
  // 只放目录不放正文，避免把每趟都用不上的记忆塞进 token 预算。
  // 目录用 ctx.cwd 而不是 process.cwd()：tools 用 ctx.cwd，两处必须同一个口径，
  // 否则 pi 从别的目录启动时，注入的目录和工具操作的目录会分叉。
  pi.on("before_agent_start", (event, ctx) => {
    const memory = memoryOf(ctx.cwd);
    const digest = memory.digest();
    if (digest === "") return undefined;
    return { systemPrompt: `${event.systemPrompt}\n\n## 项目长期记忆（${memory.dir}）\n${digest}` };
  });
}

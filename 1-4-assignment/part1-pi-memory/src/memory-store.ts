import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { basename, dirname, join, relative, resolve } from "node:path";
import { parse as parseYaml, stringify as stringifyYaml } from "yaml";

/**
 * 项目长期记忆：一个项目一份，落在 <project>/.pi/project-memory 下。
 *
 * 为什么不是会话存储：pi 的 session 文件只解决"这轮对话还能接着聊"，
 * 换个会话、换个人、换一天就没了。项目记忆要活过会话，所以必须落在仓库里，
 * 跟着仓库走（提交后连同一份 git 历史一起可审计）。
 *
 * 目录形状（OKF 风格的最小实现）：
 *   .pi/project-memory/index.md        目录：id / 标题 / 一句话，先看目录再读正文
 *   .pi/project-memory/log.md          变更历史：谁在什么时候写了什么
 *   .pi/project-memory/memories/*.md   每条记忆一个文件，YAML frontmatter + 正文
 *
 * 每条记忆都带 sources：记的是"我从哪儿看到这个事实"，
 * 每条 source 在写入时算一次 sha256，读的时候能立刻发现"当初的依据已经变了"。
 */

export const MEMORY_DIRNAME = join(".pi", "project-memory");
const MEMORY_SUBDIR = "memories";
const RESERVED = new Set(["index.md", "log.md"]);

export interface MemorySource {
  /** 仓库内相对路径，或外部 URL。 */
  path: string;
  /** 这条来源里到底看到了什么，写一句。 */
  note?: string;
  /** 观测时间：事实是这一刻看到的，不是"永远为真"。 */
  seen_at?: string;
  /** 观测时该文件的内容指纹；文件不在时留空。 */
  sha256?: string;
}

export interface MemoryRecord {
  id: string;
  type: string;
  title: string;
  description: string;
  tags: string[];
  body: string;
  sources: MemorySource[];
  project: string;
  created_at: string;
  updated_at: string;
  version: number;
  /** 记忆文件在磁盘上的绝对路径。 */
  path: string;
}

export interface MemoryMeta {
  id: string;
  type: string;
  title: string;
  description: string;
  tags: string[];
  updated_at: string;
  version: number;
}

export interface RememberInput {
  type: string;
  title: string;
  body: string;
  description?: string;
  tags?: string[];
  sources?: MemorySource[];
  id?: string;
}

export interface UpdatePatch {
  title?: string;
  description?: string;
  tags?: string[];
  body?: string;
  sources?: MemorySource[];
}

export interface SourceIssue {
  path: string;
  exists: boolean;
  /** 文件在，但内容和写入时不一样：这条记忆的依据已经过期。 */
  changed: boolean;
}

export interface RecallHit extends MemoryMeta {
  sources: SourceIssue[];
  path: string;
}

export class MemoryError extends Error {
  code: string;

  constructor(code: string, message: string) {
    super(`${code}: ${message}`);
    this.name = "MemoryError";
    this.code = code;
  }
}

function nowIso(): string {
  return new Date().toISOString();
}

function sha256OfFile(path: string): string | undefined {
  if (!existsSync(path) || !statSync(path).isFile()) return undefined;
  return createHash("sha256").update(readFileSync(path)).digest("hex");
}

/** 标题转 ID 片段：保留中英文与数字，其余折叠成 "-"。 */
function slugify(text: string): string {
  return (
    text
      .trim()
      .toLowerCase()
      .replace(/[^\p{L}\p{N}]+/gu, "-")
      .replace(/^-+|-+$/g, "") || "memory"
  );
}

function normalizeId(raw: string): string {
  const id = raw.trim().replace(/^\/+|\/+$/g, "");
  if (id === "") throw new MemoryError("MEMORY_INVALID", "记忆 ID 不能为空");
  if (id.includes("..")) throw new MemoryError("MEMORY_INVALID", `记忆 ID 不能包含 ".."：${raw}`);
  if (id.includes("\\")) throw new MemoryError("MEMORY_INVALID", `记忆 ID 不能包含反斜杠：${raw}`);
  for (const segment of id.split("/")) {
    if (RESERVED.has(`${segment}.md`) || RESERVED.has(segment)) {
      throw new MemoryError("MEMORY_INVALID", `记忆 ID 不能占用保留名：${segment}`);
    }
  }
  return id;
}

function toStringList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.map((item) => String(item)).filter((item) => item.trim() !== "");
}

function toSources(value: unknown): MemorySource[] {
  if (!Array.isArray(value)) return [];
  const sources: MemorySource[] = [];
  for (const item of value) {
    if (typeof item === "string") {
      sources.push({ path: item });
    } else if (item && typeof item === "object") {
      const record = item as Record<string, unknown>;
      if (typeof record.path === "string" && record.path.trim() !== "") {
        const source: MemorySource = { path: record.path.trim() };
        if (typeof record.note === "string") source.note = record.note;
        if (typeof record.seen_at === "string") source.seen_at = record.seen_at;
        if (typeof record.sha256 === "string") source.sha256 = record.sha256;
        sources.push(source);
      }
    }
  }
  return sources;
}

export class ProjectMemory {
  readonly root: string;
  readonly dir: string;
  readonly project: string;

  constructor(root: string) {
    this.root = resolve(root);
    this.dir = join(this.root, MEMORY_DIRNAME);
    this.project = basename(this.root);
  }

  /** 目录还没建时不算错：一个项目第一次被记住之前就是没有记忆。 */
  list(): MemoryMeta[] {
    const dir = this.conceptsDir();
    if (!existsSync(dir)) return [];
    const metas: MemoryMeta[] = [];
    // 记忆 ID 可以带层级（testing/session-entry），落盘就是子目录，所以必须递归扫。
    for (const path of this.walk(dir)) {
      const parsed = this.parseFile(path);
      if (parsed === undefined) continue;
      metas.push({
        id: parsed.id,
        type: parsed.type,
        title: parsed.title,
        description: parsed.description,
        tags: parsed.tags,
        updated_at: parsed.updated_at,
        version: parsed.version,
      });
    }
    return metas.sort((left, right) => left.id.localeCompare(right.id));
  }

  /** 写入：已有同 ID 就报错，逼调用方显式选择 update，避免"悄悄覆盖"。 */
  remember(input: RememberInput): { id: string; path: string; created: boolean; version: number } {
    if (!input.type || input.type.trim() === "") {
      throw new MemoryError("MEMORY_INVALID", "记忆必须有非空 type（testing / architecture / command …）");
    }
    if (!input.title || input.title.trim() === "") {
      throw new MemoryError("MEMORY_INVALID", "记忆必须有 title");
    }
    if (!input.body || input.body.trim() === "") {
      throw new MemoryError("MEMORY_INVALID", "记忆正文不能为空；没有内容的记忆不是记忆");
    }
    const id = normalizeId(input.id?.trim() ? input.id : `${slugify(input.type)}/${slugify(input.title)}`);
    const path = this.absoluteOf(id);
    if (existsSync(path)) {
      throw new MemoryError("MEMORY_EXISTS", `${id} 已存在；要改它请用 memory_update，不要重复 remember`);
    }
    const at = nowIso();
    const record: MemoryRecord = {
      id,
      type: input.type.trim(),
      title: input.title.trim(),
      description: input.description?.trim() ?? "",
      tags: (input.tags ?? []).map((tag) => tag.trim()).filter(Boolean),
      body: input.body.trim(),
      sources: this.stampSources(input.sources ?? []),
      project: this.project,
      created_at: at,
      updated_at: at,
      version: 1,
      path,
    };
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, this.render(record), "utf8");
    this.rebuildIndex();
    this.appendLog("remember", id, record.title, `写入 ${record.sources.length} 条来源`);
    return { id, path, created: true, version: record.version };
  }

  /** 更新：版本号自增，旧来源可以整体替换（依据变了就该换依据）。 */
  update(
    rawId: string,
    patch: UpdatePatch,
    note?: string,
  ): { id: string; path: string; version: number; changed: string[] } {
    const id = normalizeId(rawId);
    const current = this.read(id);
    const changed: string[] = [];
    const next: MemoryRecord = { ...current, updated_at: nowIso(), version: current.version + 1 };

    if (patch.title !== undefined) {
      // 空标题要报错而不是静默跳过：跳过会让"只传了 title: ''"落到 MEMORY_NO_CHANGE，语义错位
      if (patch.title.trim() === "") {
        throw new MemoryError("MEMORY_INVALID", "更新后的标题不能为空；不想改标题就不要传 title");
      }
      if (patch.title.trim() !== current.title) {
        next.title = patch.title.trim();
        changed.push("title");
      }
    }
    if (patch.description !== undefined && patch.description.trim() !== current.description) {
      next.description = patch.description.trim();
      changed.push("description");
    }
    if (patch.tags !== undefined) {
      next.tags = patch.tags.map((tag) => tag.trim()).filter(Boolean);
      changed.push("tags");
    }
    if (patch.body !== undefined) {
      if (patch.body.trim() === "") {
        throw new MemoryError("MEMORY_INVALID", "更新后的正文不能为空；要删记忆请用 memory_forget");
      }
      next.body = patch.body.trim();
      changed.push("body");
    }
    if (patch.sources !== undefined) {
      next.sources = this.stampSources(patch.sources);
      changed.push("sources");
    }
    if (changed.length === 0) {
      throw new MemoryError("MEMORY_NO_CHANGE", `${id} 没有任何字段变化；不需要记一次"更新"`);
    }

    writeFileSync(current.path, this.render({ ...next, path: current.path }), "utf8");
    this.rebuildIndex();
    this.appendLog("update", id, next.title, `v${current.version}→v${next.version}，改动：${changed.join("/")}${note ? `；${note}` : ""}`);
    return { id, path: current.path, version: next.version, changed };
  }

  /** 删除：硬删文件，但在 log.md 留一行，删了什么、为什么删都可查。 */
  remove(rawId: string, reason?: string): { id: string; path: string; removed: boolean } {
    const id = normalizeId(rawId);
    const record = this.read(id);
    rmSync(record.path);
    this.rebuildIndex();
    this.appendLog("forget", id, record.title, reason?.trim() ? reason.trim() : "未说明原因");
    return { id, path: record.path, removed: true };
  }

  read(rawId: string): MemoryRecord {
    const id = normalizeId(rawId);
    const path = this.absoluteOf(id);
    if (!existsSync(path)) {
      const known = this.list().map((meta) => meta.id);
      const hint = known.length > 0 ? `现有：${known.join("、")}` : "当前项目还没有任何记忆";
      throw new MemoryError("MEMORY_NOT_FOUND", `没有 ${id} 这条记忆；${hint}`);
    }
    const parsed = this.parseFile(path);
    if (parsed === undefined) {
      throw new MemoryError("MEMORY_CORRUPT", `${id} 的 frontmatter 解析失败，文件：${path}`);
    }
    return { ...parsed, path };
  }

  /**
   * 检索：标题 3 分、描述 2 分、标签 2 分、类型 1 分、正文 1 分。
   * 同时核对每条来源现在还在不在、内容变没变 —— 记忆的价值取决于依据是否还成立。
   */
  recall(query?: string, limit = 10): RecallHit[] {
    const needle = (query ?? "").trim().toLowerCase();
    const hits: Array<{ hit: RecallHit; score: number }> = [];
    for (const meta of this.list()) {
      const record = this.read(meta.id);
      let score = 0;
      if (needle === "") score = 1;
      else {
        if (meta.title.toLowerCase().includes(needle)) score += 3;
        if (meta.description.toLowerCase().includes(needle)) score += 2;
        if (meta.tags.some((tag) => tag.toLowerCase().includes(needle))) score += 2;
        if (meta.type.toLowerCase().includes(needle)) score += 1;
        if (score === 0 && record.body.toLowerCase().includes(needle)) score = 1;
      }
      if (score === 0) continue;
      hits.push({
        score,
        hit: {
          ...meta,
          path: record.path,
          sources: record.sources.map((source) => this.inspectSource(source)),
        },
      });
    }
    return hits
      .sort((left, right) => right.score - left.score || left.hit.id.localeCompare(right.hit.id))
      .slice(0, Math.max(limit, 1))
      .map((item) => item.hit);
  }

  /** 核对来源现状：给"记忆是不是还成立"一个可执行的答案，而不是让模型自己猜。 */
  inspectSource(source: MemorySource): SourceIssue {
    const absolute = this.absoluteOfSource(source.path);
    const exists = absolute !== undefined && existsSync(absolute);
    if (!exists || absolute === undefined) return { path: source.path, exists: false, changed: false };
    const digest = sha256OfFile(absolute);
    const changed = source.sha256 !== undefined && digest !== undefined && digest !== source.sha256;
    return { path: source.path, exists: true, changed };
  }

  /** 会话开始时注入系统提示词的那一小段：只有目录，正文等模型自己来取。 */
  digest(limit = 20): string {
    const all = this.list();
    if (all.length === 0) return "";
    const shown = all.slice(0, Math.max(limit, 1));
    const lines = shown.map((meta) => {
      const description = meta.description ? ` · ${meta.description}` : "";
      return `- ${meta.id} — ${meta.title}${description}`;
    });
    return [
      `本项目（${this.project}）已有 ${all.length} 条长期记忆，先看目录，需要细节再用 memory_recall 读：`,
      ...lines,
      all.length > shown.length ? `（只列前 ${shown.length} 条，其余用 memory_recall 搜）` : "",
    ]
      .filter((line) => line !== "")
      .join("\n");
  }

  /** 记忆文件的绝对路径；id 已经在 normalizeId 里防过穿越，这里再兜一次落点。 */
  absoluteOf(id: string): string {
    const path = join(this.conceptsDir(), `${id}.md`);
    const normalized = resolve(path);
    const base = resolve(this.conceptsDir());
    if (normalized !== base && !normalized.startsWith(`${base}/`)) {
      throw new MemoryError("MEMORY_INVALID", `记忆落点越界：${id}`);
    }
    return normalized;
  }

  private conceptsDir(): string {
    return join(this.dir, MEMORY_SUBDIR);
  }

  /** 递归收集记忆文件；跳过隐藏目录，避免把编辑器临时目录当记忆读。 */
  private walk(dir: string): string[] {
    const files: string[] = [];
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      if (entry.name.startsWith(".")) continue;
      const path = join(dir, entry.name);
      if (entry.isDirectory()) files.push(...this.walk(path));
      else if (entry.isFile() && entry.name.endsWith(".md")) files.push(path);
    }
    return files;
  }

  private absoluteOfSource(sourcePath: string): string | undefined {
    if (/^[a-z]+:\/\//i.test(sourcePath)) return undefined;
    return resolve(this.root, sourcePath);
  }

  private stampSources(sources: MemorySource[]): MemorySource[] {
    const at = nowIso();
    return sources
      .filter((source) => typeof source.path === "string" && source.path.trim() !== "")
      .map((source) => {
        const path = source.path.trim();
        const absolute = this.absoluteOfSource(path);
        const stamped: MemorySource = { path, seen_at: source.seen_at ?? at };
        if (source.note?.trim()) stamped.note = source.note.trim();
        const digest = absolute ? sha256OfFile(absolute) : undefined;
        if (digest !== undefined) stamped.sha256 = digest;
        return stamped;
      });
  }

  private render(record: MemoryRecord): string {
    const frontmatter: Record<string, unknown> = {
      id: record.id,
      type: record.type,
      title: record.title,
      description: record.description,
      tags: record.tags,
      project: record.project,
      created_at: record.created_at,
      updated_at: record.updated_at,
      version: record.version,
      sources: record.sources,
    };
    const yaml = stringifyYaml(frontmatter).trimEnd();
    return `---\n${yaml}\n---\n\n# ${record.title}\n\n${record.body}\n`;
  }

  private parseFile(path: string): Omit<MemoryRecord, "path"> | undefined {
    const raw = readFileSync(path, "utf8");
    const match = /^---\n([\s\S]*?)\n---\n?/.exec(raw);
    if (match === null) return undefined;
    let frontmatter: Record<string, unknown>;
    try {
      frontmatter = (parseYaml(match[1]) ?? {}) as Record<string, unknown>;
    } catch {
      return undefined;
    }
    const id = typeof frontmatter.id === "string" ? frontmatter.id : "";
    if (id === "") return undefined;
    return {
      id,
      type: typeof frontmatter.type === "string" ? frontmatter.type : "",
      title: typeof frontmatter.title === "string" ? frontmatter.title : id,
      description: typeof frontmatter.description === "string" ? frontmatter.description : "",
      tags: toStringList(frontmatter.tags),
      body: raw.slice(match[0].length).replace(/^# .*\n+/, "").trimEnd(),
      sources: toSources(frontmatter.sources),
      project: typeof frontmatter.project === "string" ? frontmatter.project : this.project,
      created_at: typeof frontmatter.created_at === "string" ? frontmatter.created_at : "",
      updated_at: typeof frontmatter.updated_at === "string" ? frontmatter.updated_at : "",
      version: typeof frontmatter.version === "number" ? frontmatter.version : 1,
    };
  }

  /** 目录文件：只放"有哪些记忆"，不放正文，避免目录自己膨胀成第二个上下文。 */
  private rebuildIndex(): void {
    mkdirSync(this.conceptsDir(), { recursive: true });
    const all = this.list();
    const lines = [
      "---",
      `project: ${this.project}`,
      `memory_format: project-memory/v1`,
      `updated_at: ${nowIso()}`,
      "---",
      "",
      "# 项目长期记忆目录",
      "",
      all.length === 0 ? "（空）" : "| 记忆 ID | 标题 | 类型 | 版本 | 更新时间 |",
      all.length === 0 ? "" : "| --- | --- | --- | --- | --- |",
      ...all.map(
        (meta) =>
          `| [${meta.id}](${MEMORY_SUBDIR}/${meta.id}.md) | ${meta.title} | ${meta.type} | v${meta.version} | ${meta.updated_at} |`,
      ),
      "",
      "正文只在 memory_recall 里读；来源与观测时间记在每条记忆的 frontmatter 中。",
      "",
    ].filter((line, index, array) => !(line === "" && array[index - 1] === ""));
    writeFileSync(join(this.dir, "index.md"), lines.join("\n"), "utf8");
  }

  private appendLog(action: string, id: string, title: string, note: string): void {
    mkdirSync(this.dir, { recursive: true });
    const path = join(this.dir, "log.md");
    if (!existsSync(path)) {
      writeFileSync(path, `# 记忆变更历史\n\n`, "utf8");
    }
    const line = `- ${nowIso()} · ${action} · \`${id}\` · ${title} · ${note}\n`;
    writeFileSync(path, readFileSync(path, "utf8") + line, "utf8");
  }
}

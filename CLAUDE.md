@AGENTS.md
@1-1-assignment/AGENTS.md
@1-2-assignment/AGENTS.md
@1-3-assignment/AGENTS.md
@1-4-assignment/AGENTS.md
@1-5-assignment/AGENTS.md

# Claude Code

本仓库规范分两层，**单一事实源，不要另建副本**：

- `AGENTS.md`（根）— 跨作业通用规则
- `1-1-assignment/AGENTS.md` — 1-1 作业专属（命令、文件地图、该作业的坑）
- `1-2-assignment/AGENTS.md` — 1-2 作业专属（命令、文件地图、竞态两态结论、变异自检要求）
- `1-3-assignment/AGENTS.md` — 1-3 作业专属（命令、文件地图、Gate/沙箱/恢复的坑、变异自检要求）
- `1-4-assignment/AGENTS.md` — 1-4 作业专属（题一 pi 记忆扩展、题二混合检索 RAG、BM25 tokenizer 与字符串改写两个坑）
- `1-5-assignment/AGENTS.md` — 1-5 作业专属（轨迹解析的 pi 时间语义、轮次/父子还原、`[hidden]` 与隐式分轮两个坑）

上面几行导入已把六者载入。**只改对应的 `AGENTS.md`，不要在本文件里重复维护规则。**
新增作业时，在此追加一行 `@<新目录>/AGENTS.md`。

## Claude 专属补充

- 若规则未出现在上下文中，运行 `/context` 检查 **Memory files** 是否包含 `CLAUDE.md`。
- 本仓库未安装 ruff / mypy，不要声称跑过 lint 或类型检查。
- 具体的探针脚本与实测参考值见 `1-1-assignment/AGENTS.md` 第 2、3 节，直接照抄执行。

---
trigger: always_on
description: xxproject-v2 统一前置阅读入口指针（引导读取根目录 AGENTS.md 与 ASTRA_MODEL_STYLE.md v1.5）
---

# xxproject-v2 前置阅读入口指针

本文件仅作为支持 `.agents/rules/*.md`（如 Antigravity）的 `always_on` 自动引导入口，**不重复维护项目工程规则或 Astra 业务细则**。

任何任务开工前，必须严格按根目录 [AGENTS.md](../../AGENTS.md) 执行统一前置阅读顺序：

1. 读取根目录 [AGENTS.md](../../AGENTS.md)（唯一项目级 Agent 权威规则入口）。
2. 加载外部全局 `Ponytail 5`（默认 `full`，若当前 Harness 可用）。
3. 读取 [ASTRA_MODEL_STYLE.md](../../ASTRA_MODEL_STYLE.md)（v1.5，Astra 模型工作风格、AI 牌手规范与三句自审）。
4. 检查当前 Git 状态、Commit、分支与未提交改动，并按 `AGENTS.md` 第 2B 节按需读取任务对应的专业权威文档。

规则更新一律维护在 `AGENTS.md` 或对应专业权威文档中，禁止在此处形成第二套规则。

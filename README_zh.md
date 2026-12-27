<div align="center">

# SWE-Need

### SWE-Need：面向需求级任务的编程智能体评测基准（Needs, Not Blueprints）

**Xiyue Shang, Chen Xu, Junhao Zeng, Mingxin Jiang, Kai Yu, Yijian Wu, Chong Wang, Xin Peng**  
*复旦大学计算机科学与人工智能学院 · CodeWisdom 团队*

[![Dataset](https://img.shields.io/badge/%F0%9F%A4%97%20Hugging%20Face-SWE--Need--Bench-FFD21E?style=flat-square)](https://huggingface.co/datasets/swe-need/swe-need-bench)
[![Docker Images (GHCR)](https://img.shields.io/badge/GHCR-101%20%E4%B8%AA%E4%BB%BB%E5%8A%A1%E9%95%9C%E5%83%8F-2496ED?style=flat-square&logo=docker&logoColor=white)](https://github.com/orgs/FudanSELab/packages/container/package/swe-need-bench)
[![License: MIT](https://img.shields.io/badge/License-MIT-0E419C?style=flat-square)](LICENSE)
[![Languages](https://img.shields.io/badge/Languages-Python%20%7C%20TS%20%7C%20JS%20%7C%20Go%20%7C%20Rust-00B298?style=flat-square)](#核心数据与评测结果)

[**English**](README.md) | **简体中文**

</div>

---

**SWE-Need** 是一套自动化任务构建流水线，将开源仓库中已合并的 Pull Request 转化为**需求级（need-level）仓库级编程任务与隐藏测试套件**，覆盖 **Python、TypeScript、JavaScript、Go 和 Rust** 五种语言。

- **既有入口点锚定（原则 1）**：隐藏测试尽可能通过基础仓库中原本就存在的入口点（公共 API、命令行接口等）验证每条职责与义务，使入口点之下新增的函数与类保持为智能体的自由设计空间。
- **最小化义务披露（原则 2）**：题面在完全隔离参考实现与隐藏测试的工作区中起草，仅显式说明无法从基础仓库或工程常识推导出的义务（**57.4%** 的义务保持未写明；仅命名 **10.6%** 的新增接口）。
- **扰动验证与双向校准**：结合静态 AST 锚定检查、依赖前缀构建、职责消融、变异测试（汇总杀伤率 **76.5%**）、独立评审、捷径防御检查以及试解驱动的双向校准，确保测试兼顾公平性与强度。三名软件工程师的独立盲审确认 **96.0%** 的抽检未写明义务可推导且公平（**0%** 不公平）。

<div align="center">
  <img src="assets/hero.png" alt="参考绑定任务与 SWE-Need 需求级任务在 TomWright/dasel #289 上的对比" width="96%"/>
</div>

---

## 开源内容一览

- **构建流水线、提示词与分析脚本（本仓库）**：完整的多语言 PR 挖掘、静态 SCIP/调用图分析、离线 Docker 环境构建、隔离写题、扰动验证门禁、双向校准状态机、全部 **11 份完整提示词规范**（`prompts/`），以及跨基准静态 AST 接口披露统计脚本（`scripts/measure_interface_naming.py`）。
- **评测基准数据集（[`swe-need/swe-need-bench`](https://huggingface.co/datasets/swe-need/swe-need-bench)）**：来自 **54 个开源仓库**、覆盖五种语言的 **101 道任务**，包含 **2,870 条**经变异测试检验的隐藏测试、验证过的参考补丁及结构化职责与义务推导元数据（`CHAIN.json`）。
- **预构建离线 Docker 镜像（[`ghcr.io/fudanselab/swe-need-bench`](https://github.com/orgs/FudanSELab/packages/container/package/swe-need-bench)）**：全部 **101 个离线任务评测环境**已推送至 GHCR，按 `instance_id` 一一对应（例如 `docker pull ghcr.io/fudanselab/swe-need-bench:dasel289w`），并在数据集每行的 `docker_image` 列中直接标注。

---

## 核心数据与评测结果

### SWE-Need-Bench 统计概览（101 道任务，54 个仓库）

| 语言 | 仓库数 | 任务数 | 均职责数 | 均义务数 | 汇总题面暴露率 | 均有效参考行数 | 变异测试杀伤率 |
|---|---:|---:|---:|---:|---:|---:|---:|
| Python | 14 | 27 | 4.7 | 21.3 | 41.2% | 441.4 | 76.4% |
| TypeScript | 16 | 24 | 5.0 | 21.9 | 43.5% | 593.3 | 77.0% |
| JavaScript | 7 | 11 | 5.3 | 22.3 | 47.8% | 521.1 | 85.3% |
| Go | 11 | 29 | 4.8 | 23.5 | 43.3% | 432.9 | 72.2% |
| Rust | 6 | 10 | 4.7 | 18.8 | 34.6% | 400.3 | 74.8% |
| **总计** | **54** | **101** | **4.9** | **21.9** | **42.6%** | **479.7** | **76.5%** |

### 七个主流编程智能体评测结果（`pass@1`，101 题）

| 模型 | Harness | 总通过率 | Python | TS | JS | Go | Rust | 均 Token（输入/输出） |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| **GPT-6.3-astra** | Codex | **54.5%** | **59.3%** | **41.7%** | 18.2% | **65.5%** | **80.0%** | 3.3M / 16k |
| **GPT-6.2-sol** | Codex | 52.5% | 55.6% | 33.3% | 36.4% | **65.5%** | 70.0% | 3.0M / 25k |
| **Claude-Opus-5.5** | Claude Code | 44.6% | 51.9% | 29.2% | 36.4% | 55.2% | 40.0% | 2.1M / 33k |
| **Gemini-4-Neon** | Antigravity CLI | 42.6% | 29.6% | 33.3% | **63.6%** | 51.7% | 50.0% | 10.5M / 163k |
| **Claude-Sonnet-5.5** | Claude Code | 38.6% | 51.9% | 12.5% | 45.5% | 41.4% | 50.0% | 1.6M / 27k |
| **Qwen4-Max** | Claude Code | 18.8% | 22.2% | 4.2% | 18.2% | 27.6% | 20.0% | 7.6M / 68k |
| **DeepSeek-V4.1-Flash-1017**<sup>†</sup> | Claude Code | 15.8% | 18.5% | 4.2% | 27.3% | 17.2% | 20.0% | 8.7M / 65k |

<sup>†</sup> 同时作为题库构建阶段的固定校准智能体。剔除该模型后，其余六个未参与校准的智能体在 RQ3 未写明义务上的漏做不对称性略有增强（未写明 `22.5%` 对比已写明 `13.7%`；占漏做义务的 `70.2%`，对应基率 `58.9%`）。

- **互补性与提升空间（RQ1–RQ2）**：七个智能体联合可解出 **80/101 题（79.2%）**，仍有 **21 题**全部失败。在失败尝试中，平均单题隐藏测试通过率仍达 **79.5%–87.9%**（**77.1%** 的失败运行通过至少 80% 的隐藏测试），失败多体现为遗漏少量关键义务的“差一步”。
- **未写明义务主导失败（RQ3）**：在 436 次可判分失败运行中，智能体在未写明义务上的漏做率显著高于已写明义务（**22.0%** 对比 **13.6%**，+8.3 个百分点，95% 任务聚类 CI 3.7–13.1 pp，*p* = 0.0004；占全部漏做义务的 **69.9%**，高于 **59.0%** 的评测基率）；**46.6%** 的失败运行满足了题面中全部已写明义务，仅在未写明义务上失手。
- **义务披露对照消融（RQ4，30 题分层子集）**：在基础仓库、容器与隐藏测试完全不变的条件下，将未写明义务追加到题面后，**GPT-6.2-sol** 提升 **+23.3 个百分点**（`50.0% → 73.3%`，McNemar *p* = 0.016），**Claude-Opus-5.5** 提升 **+36.7 个百分点**（`36.7% → 73.3%`，*p* = 0.003），二者联合解决 **26/30（86.7%）**。
- **三工程师独立人工审计**：多数票确认 **96/100（96.0%）** 的抽检未写明义务可推导且公平（**0%** 不公平，Gwet's AC₁ = 0.952；剔除重标重合项后为 **79/83 = 95.2%**），在盲审中确认 **26/30（86.7%）** 的 `unstated-only` 失败运行为智能体的真实漏做（**0%** 多数判不公平，AC₁ = 0.793；剔除 2 条重标重合项后为 **24/28 = 85.7%**），并在两阶段零通过普查中确认 **21/23（91.3%）** 零通过未写明义务公平（盲审阶段已达 19/22），同时驳回全部 **4/4** 负对照项（*p* = 0.001）。

<div align="center">
  <img src="assets/outcome_failure_modes.png" alt="七个智能体在 SWE-Need-Bench 上的失败模式分布" width="84%"/>
</div>

### 跨基准接口披露静态 AST 对比

可运行 [`scripts/measure_interface_naming.py`](scripts/measure_interface_naming.py) 复现：

| 基准 | 构建方式 | 任务数 | 参考实现新增接口任务占比 ↑ | 新接口题面命名率 ↓ | 仅经既有入口测试占比 ↑ |
|---|---|---:|---:|---:|---:|
| FEA-Bench Lite | 自动 PR 提取 | 197 | 56.3% | 100.0% | 52.8% |
| FeatureBench L1 | 代码挖空 | 166 | 35.5%<sup>‡</sup> | 21.3%<sup>‡</sup> | 86.7%<sup>‡</sup> |
| FeatBench v1.0 | 过滤 PR | 156 | 0.6% | 100.0% (1/1) | 98.7% |
| DeepSWE | 人工编写 | 113 | 82.3% | 42.6% | 49.6% |
| **SWE-Need-Bench（本文）** | **SWE-Need** | **101** | **81.2%** | **10.6%** | **78.2%** |

<sup>‡</sup> FeatureBench L1 的全部 166 道增量题面均嵌入了显式路径与签名块；代码挖空在基础仓库未遮罩文件中保留了 92.2% 的被挖空符号引用，静态 AST 口径仅将基础仓库中完全缺失的其余 7.8% 计为新增接口。

<div align="center">
  <img src="assets/cross_benchmark.png" alt="跨基准接口披露对比" width="84%"/>
</div>

---

## 核心提示词规范（`prompts/`）

**SWE-Need** 的方法核心完整沉淀在 `prompts/` 目录的 11 份提示词规范中，覆盖义务披露分类（`statement` / `repo` / `domain`）、隔离写题、捷径检查与双向校准：

| 提示词文件 | 所属阶段 | 核心职责 |
|---|---|---|
| [`prompts/author.md`](prompts/author.md) | 任务构建（会话 1） | 构建前置依赖职责 DAG（`CHAIN.json`），判定每条义务的推导来源，编写锚定既有入口点的隐藏测试 |
| [`prompts/statement.md`](prompts/statement.md) | 题面起草（会话 2） | 在隔离工作区中起草 `problem.md`，完全隔离参考实现与隐藏测试 |
| [`prompts/statement_style.md`](prompts/statement_style.md) | 题面起草 | 自然维护者风格与防实现细节泄漏的写作约束 |
| [`prompts/derivability.md`](prompts/derivability.md) | 共享判定准则 | 五条可操作规则，统一界定 `statement:`、`repo:` 与 `domain:` 义务来源 |
| [`prompts/checks.md`](prompts/checks.md) | 自动化门禁 | 宿主静态与动态验证门禁说明（DAG 结构、前缀编译、职责消融、变异测试、静态公平性） |
| [`prompts/lang_notes.md`](prompts/lang_notes.md) | 多语言细则 | Python、TypeScript、JavaScript、Go 与 Rust 的构建、测试与入口点约定 |
| [`prompts/review.md`](prompts/review.md) | 独立评审 | 审查测试断言的可推导性、裁剪可推导冗余句、标记未覆盖义务并构造对抗捷径补丁 |
| [`prompts/REVIEWER_BRIEF.md`](prompts/REVIEWER_BRIEF.md) | 独立评审 | 精简版评审合约与结构化 JSON 裁决格式 |
| [`prompts/fairness.md`](prompts/fairness.md) | 双向校准 | 审计校准运行的失败案例，区分合理漏做与过度约束的测试断言 |
| [`prompts/falsepass.md`](prompts/falsepass.md) | 双向校准 | 对通过的试解补丁与参考补丁做差分筛查，发现测试覆盖缺口 |
| [`prompts/newtests_review.md`](prompts/newtests_review.md) | 双向校准 | 复审新增强化测试，确保其在锁定题面下依然满足公平性 |

---

## 流水线架构总览

<div align="center">
  <img src="assets/overview.png" alt="SWE-Need 五模块自动化构建流水线总览" width="96%"/>
</div>

完整流水线说明见 [`docs/PIPELINE.md`](docs/PIPELINE.md)：

1. **候选挖掘、离线环境与静态分析（`mining/`、`env/`、`static/`）**：从五种语言的活跃仓库中自动筛选合并 PR，构建可离线运行的 Docker 环境，基于 tree-sitter 与 SCIP 索引划分变更切片、分析调用图可达性与依赖链深度并排序。
2. **职责提取、义务披露、隔离起草与扰动验证（`bin/`、`prompts/`）**：会话 1 构建职责 DAG、判定每条义务的推导来源并编写入口点测试；会话 2 在隔离目录中起草自然题面并锁定（`bin/stmtlock.py`）；宿主门禁检查确定性、前缀构建、单步职责消融、变异测试杀伤率与 AST 锚定规则。
3. **独立评审与双向校准（`bin/next_step.py`、`bin/pipeline.py`、`solve/`）**：独立评审检查断言公平性与捷径漏洞；随后在断网容器 + 白名单代理中采集校准试解，失败运行走公平性审计并放松过严断言，通过运行走差分假通过筛查并补强缺失测试。

---

## 快速开始

### 1. 安装依赖与环境自检
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
export PG_PYTHON="$(pwd)/.venv/bin/python"

cp .env.example .env
# 编辑 .env 或导出 ANTHROPIC_AUTH_TOKEN / PG_API_BASE_URL / PG_AUTHOR_MODEL
./scripts/setup_check.sh --build-kit
```

### 2. 构建基础 Docker 镜像
```bash
"$PG_PYTHON" env/env.py base all
```
国内网络环境可在构建前设置 `PG_MIRROR_REGION=cn`（或单独配置 `PG_APT_MIRROR`、`PG_NPM_REGISTRY`、`PG_GOPROXY`、`PG_PIP_INDEX_URL`、`PG_CARGO_MIRROR` 等镜像源）。

### 3. 挖掘候选 PR 并准备任务目录
```bash
"$PG_PYTHON" mining/mine_prs.py static/cands_pool.json owner/repo:python owner/repo2:go
# 静态分析与离线镜像构建前先准备裸仓库缓存：
git clone --bare --filter=blob:none https://github.com/owner/repo.git static/repos/owner_repo.git
git clone --bare --filter=blob:none https://github.com/owner/repo.git env/cache/owner__repo.git
"$PG_PYTHON" static/analyze_pr.py owner/repo 123
"$PG_PYTHON" static/rank.py

./bin/fetch_pr_md.sh owner/repo 123
"$PG_PYTHON" env/env.py build owner/repo <base_commit> --merge <merge_commit>
./bin/pgrun.sh prep.py owner/repo 123 tasks/<task_id> --pr-md tmp/prmd/owner_repo__123.md
```

### 4. 启动任务构建、评审与双向校准
```bash
./bin/pgrun.sh pipeline.py tasks/<task_id> <lang>
./bin/pgrun.sh next_step.py tasks/<task_id>
```

### 5. 独立求解与离线判分
```bash
# 在网络隔离容器中运行求解器
./solve/run.sh run tasks/<task_id> --run-id r1

# 对任意候选补丁离线运行隐藏测试判分
./solve/run.sh grade tasks/<task_id> --run-id eval1 --patch path/to/model.patch
```

更多目录结构与环境变量说明请参阅英文版 [`README.md`](README.md) 与 [`docs/PIPELINE.md`](docs/PIPELINE.md)。

---

## 引用

如果 **SWE-Need** 或 **SWE-Need-Bench** 对您的研究有所帮助，欢迎引用：

```bibtex
@misc{shang2026sweneed,
  title={SWE-Need: Benchmarking Coding Agents on Needs, Not Blueprints},
  author={Shang, Xiyue and Xu, Chen and Zeng, Junhao and Jiang, Mingxin and Yu, Kai and Wu, Yijian and Wang, Chong and Peng, Xin},
  year={2026},
  howpublished={CodeWisdom, Fudan University},
  url={https://github.com/FudanSELab/swe-need}
}
```

## 开源许可

本仓库中的流水线代码与提示词规范采用 [MIT License](LICENSE) 开源；配套数据集 [`swe-need/swe-need-bench`](https://huggingface.co/datasets/swe-need/swe-need-bench) 采用 [CC-BY-4.0](https://creativecommons.org/licenses/by/4.0/) 许可发布。

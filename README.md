# ZeCTF-Agent

面向 TSecBench 智能夺旗赛的 CTF 自动解题 Agent：调度器管时间和槽位，模型管「下一步怎么解」，工具层负责真正动手。

## 架构

```
run.py                 CLI 入口：probe / list / solve / start / status
agent/
  config.py            全部配置走环境变量与 .env，凭证只驻留进程
  platform.py          TSecBench 五个接口的封装与错误语义归一化
  llm.py               OpenAI 兼容模型客户端（function calling、限流、轮换、端点探测）
  tools.py             工具层：shell / Python / HTTP / 文件读写 / 提交 flag / 取提示
  worker.py            单题解题循环：预算控制、停滞检测、上下文压缩
  scheduler.py         三槽位并发调度、选题排序、容器生命周期
  state.py             每题 JSON 状态，支持中断续跑
  prompts.py           系统提示词与分题型方法论
tests/
  selftest.py          假平台 + 假模型，跑通完整拿分流程
  selftest2.py         多 flag、错误提交、重复提交保护、停滞取提示
```

## 设计要点

**调度与解题分离。** 计时、选题、启动/关闭容器、提交答案全部由固定程序完成，模型只负责「这道题下一步做什么」。这样模型漏提交、忘关容器一类的问题不会发生。

**三槽位并发 + 期望收益选题。** 排序公式：

```
优先级 = (单 flag 分值 × 剩余 flag 数) × 成功率 × 题型适配度 × 进展加成 ÷ 预计耗时
```

已有部分 flag 的题优先续做；跑过没解出来的降权；本机没有调试环境，Pwn 权重主动压低。

**预算与停滞。** 每题有轮次和墙钟预算。连续多轮没有新证据（没发现候选 flag、没提交成功、没记笔记）就释放槽位换题；停滞时自动取一次提示并延长预算 —— 放弃等于零分，取提示只是打折。

**`invalid_state` 三分。** 手册里这个错误码不只表示比赛结束。启动容器达到上限、已通关题目看提示都会返回它。代码按 message 拆成 `SlotsFull` / `ChallengeCompleted` / `TaskEnded` 三种，避免把「槽位满」误判成「比赛结束」而整体退出。

**多 flag 以平台为准。** 每次提交后用平台返回的 `correct_flag_count` 覆盖本地推算，避免重复计数导致提前判定通关。

**工具层有边界。** 每个工具都有超时、输出截断、完整结果落盘。平台凭证不进入模型上下文，提交和取提示由进程内代理执行。题目文本、网页内容一律当作证据而非指令。

## 快速开始

```bash
pip install httpx requests beautifulsoup4 lxml pycryptodome sympy z3-solver

cp .env.example .env   # 填入 BENCHMARK_BASE_URL / BENCHMARK_TOKEN / LLM_BASE_URL / LLM_API_KEY / LLM_MODEL

python run.py probe    # 自检：VPN / 平台 / 模型
python run.py list     # 查看题单与选题优先级
python run.py start    # 正式跑分
```

调试单题：`python run.py solve <unique_code>`；查看历史进度：`python run.py status`。

## 自检

```bash
python tests/selftest.py
python tests/selftest2.py
```

两个脚本都在本地起假平台和假模型，不需要真实凭证，用来验证调度、工具调用、提交与状态落盘的完整链路。

## 运行产物

`runs/` 下保存每题的状态 JSON、工具输出证据、模型写下的脚本与笔记。`.env` 与 `runs/` 已在 `.gitignore` 中排除。

## 环境限制

在 Windows 上开发运行：没有 gdb / pwntools / nc / nmap，工具层只依赖 curl、Python 与 openssl。因此 Web 与 Crypto 是主要得分方向，Reverse 退化为静态分析与算法复现，Pwn 基本不做。

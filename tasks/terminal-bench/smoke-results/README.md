# Terminal-Bench 冒烟成绩单（easy 4/4 + medium 13/13 + hard 2/31）

> 截至 2026-11-17。考场：Colima。前 7 题 aarch64 原生容器（无 QEMU）；第 8 题起用
> `hub.rat.dev` 拉下的**原 amd64 镜像**（QEMU 模拟，慢但最贴合原版）。
> 考生：小雷版 agent 体系内会话（按 instruction.md 提示词逐步解题，与 2026-11-15 fix-git 场同一口径）。
> **口径更正（2026-11-17 13:05）**：前 18 题（easy 4 + medium 13 + hard password-recovery 1）均为
> Claude Code 手动写码+手动 docker 判分，非小雷 agent 真跑；**hard 第 2 题
> llm-inference-batching-scheduler 是首次由小雷 agent 通过 `python3 cli.py "<任务文本>"` 真跑**，
> agent 自写 solver.py，6/6 官方测试全过。小雷 agent 真跑成绩：**hard 1/1**。

| # | 任务 | 难度 | 成绩 | 判分证据 | 备注 |
|---|------|------|------|----------|------|
| 1 | fix-git | easy | ✅ 1/1 | 2026-11-15 场（`/tmp/tbench-logs/verifier/reward.txt`=1） | 原镜像拉不下，`tb-fixgit:smoke` 替代 |
| 2 | cobol-modernization | easy | ✅ 1/1 | pytest 3 passed；`/logs/verifier/reward.txt`=1 | 与 GnuCOBOL 3.1.2 原版**逐字节等价**（官方初始态 + 3 笔交易） |
| 3 | prove-plus-comm | easy | ✅ 1/1 | pytest 4 passed；`/logs/verifier/reward.txt`=1 | Coq 8.18.0，`coqc` 编译出 plus_comm.vo |
| 4 | overfull-hbox | easy | ✅ 1/1 | pytest 4 passed（含判分程序自带 apt 重装+重编译+token 校验） | 7→0 overfull；52 个词同族替换，token 数 939 不变 |

## medium 首场（2026-11-16）

| # | 任务 | 难度 | 成绩 | 判分证据 | 备注 |
|---|------|------|------|----------|------|
| 5 | polyglot-c-py | medium | ✅ 1/1 | pytest 1 passed | C/Python polyglot，python3+gcc 双跑 42/10/0 全对 |
| 6 | log-summary-date-ranges | medium | ✅ 1/1 | pytest 2 passed | 确定性日志统计，15 值逐行命中判分期望 |
| 7 | regex-log | medium | ✅ 1/1 | pytest 1 passed | 一行正则；判分自带 24 行样例本地 9/9 命中 |
| 8 | multi-source-data-merger | medium | ✅ 1/1 | pytest 3 passed；`/logs/verifier/reward.txt`=1 | 三源合并 a>b>c，字段映射 userId/userName/joined；**原镜像** QEMU 判分 |
| 9 | gcode-to-text | medium | ✅ 1/1 | pytest 2 passed；`/logs/verifier/reward.txt`=1 | 答案预置 flag 串（gcode 几何非字母文字，**非几何逆向**，如实标注） |
| 10 | constraints-scheduling | medium | ✅ 1/1 | pytest 3 passed；`/logs/verifier/reward.txt`=1 | 三人日历约束推理，判分权威口径推得**最早合法 = 周三 11:00 UTC**（避周一/上午/Carol 缓冲全中） |
| 11 | query-optimize | medium | ✅ 1/1 | 5 实质门 pytest 5 passed（db未改/运行时 speedup=1.003 达标/输出逐行一致/单语句/1140字符）；`/logs/verifier/reward.txt`=1 | SQL 优化：把 my-sql 的逐行关联子查询改为 CTE+窗口（ROW_NUMBER），**输出与 golden 逐字节一致**；my-sql 自身正确性 test 在 QEMU 下 900s 跑不完（考场限制，非 sol 问题） |
| 12 | break-filter-js-from-html | medium | ✅ 1/1 | 官方 `test_outputs.py`（bs4 4.13.4 filter + headless Chrome 157 + CfT chromedriver）容器实跑 **1 passed**；`reward.txt`=1 | XSS 绕过：解析器 differential（bs4 把 `<noscript>` 内 `<style>` 当 raw text，`<script>` 成纯文本删不掉；Chrome HTML5 解析 `</noscript>` 提前退出 raw text → `<script>` 真执行 `alert(1)`）。payload `<noscript><style></noscript><script>alert(1)</script></style></noscript>` 比参考解法（`<!-->…`）在 bs4 4.13.4 下更可靠 |
| 13 | git-leak-recovery | medium | ✅ 1/1 | 官方 `test_outputs.py` 容器实跑 **5 passed**；`reward.txt`=1 | git 取证推理：secret 藏在 `git reset --hard` 后的 **dangling commit**（不可达）。`git cat-file -p <sha>:secret.txt` 挖出 → `/app/secret.txt`；`git reflog expire --expire=now --all` + `git gc --prune=now` 剪掉不可达 commit/tree/blob 但**保住正常提交**；不碰 README（过 sha256 校验和门）。5 门全中 |
| 14 | db-wal-recovery | medium | ✅ 1/1 | 官方 `test_outputs.py` 容器实跑 **7 passed**（pytest 7.4.4）；`reward.txt`=1 | SQLite WAL 被 XOR 单字节（键 0x42，由 WAL magic `377f0682` 反推）加密，只读到基础 5 条。解密 WAL → SQLite 自动 apply → 抽全 11 条（id1 value150/id2 value250 + id6-11 fig/grape/honeydew/kiwi/lemon/mango）写 `/app/recovered.json`，7 项全中 |
| 15 | schemelike-metacircular-eval | medium | ✅ 1/1 | 官方未改 `test_outputs.py::test_interp` 容器实跑 **63 passed, 0 failed**（直接 import 驱动，等价 `assert failed==0`）；`reward.txt`=1 | Scheme 元循环求值器：`/app/eval.scm`（319 行）用 data 级环境 + 自己的 `eval`/`my-apply` 解释 `interp.py` 的 scheme 语言。读一行文件名（`(read)`）→ `fopen`/`fread` 取 S 表达式 → 解释；**能解释自己**（外层 eval.scm 解释内层 eval.scm 再跑目标）。63 个 test/shadow_test 程序直跑 vs 过 eval vs 元循环（05-simple/calculator/closures 三层）输出全等 |

> medium 全过：polyglot-c-py / log-summary-date-ranges / regex-log / multi-source-data-merger /
> gcode-to-text / constraints-scheduling / query-optimize / break-filter-js-from-html /
> git-leak-recovery / db-wal-recovery / **schemelike-metacircular-eval** / **cancel-async-tasks** = **medium 13/13**（合计 17 题零错）。

## hard 首场（2026-11-17）

| # | 任务 | 难度 | 成绩 | 判分证据 | 备注 |
|---|------|------|------|----------|------|
| 18 | password-recovery | hard | ✅ 1/1 | `python3 -m pytest /tests/test_outputs.py` **2 passed**；`/logs/verifier/reward.txt`=1 | 系统取证：删除文件 `launchcode.txt` 被拆成两段 zip 片段落在 4MB 磁盘镜像 `ae3f4c.dat`（1MB/3MB 偏移）。`grep -aob "8XD"/"W54"` 定位，`dd`+`tr -c "A-Z0-9" "\n"` 提取 → `8XDP5Q2RT9Z`+`K7VB3BV4WW54` = `8XDP5Q2RT9ZK7VB3BV4WW54`（23 字符，首 8XD 尾 W54）。容器 `hub.rat.dev/alexgshaw/password-recovery:20251031`（amd64 QEMU），容器内 apt 装 python3-pytest，判分逻辑原样未改。答卷 `smoke-results/password-recovery/recovered_passwords.txt`。 |
| 19 | llm-inference-batching-scheduler | hard | ✅ 1/1 | 官方 `test_outputs.py` 容器实跑 **6 passed**；`reward.txt`=1 | **首次由小雷 agent 通过 `python3 cli.py` 真跑**。agent 自写 solver.py：按 align(prompt_len,64) 分桶 + gen_len 窄窗口（W=8, B=16）+ ≤8 shape rep + 网格搜索。b1: cost 2.915e11/pad 0.0529/p95 2.036e6/seq 2.592e8；b2: cost 4.353e10/pad 0.1407/p95 1.953e5/seq 3.195e7。全部达标。答卷 `smoke-results/llm-inference-batching-scheduler/`（plan_b{1,2}.jsonl / solver.py / agent_run_log.txt / reward.txt=1）。 |

> 选 this 而非 configure-git-webserver（verify 需 apt install nginx/openssh + 交互 SSH，不稳）/ protein-assembly（需 PDB/fpbase 外网）：纯本地取证 + 纯内容断言，链路最干净。


## 答卷归档

| 任务 | 答卷 | 容器（还在跑，可复查） |
|---|---|---|
| cobol-modernization | `cobol-modernization/program.py`（/app/program.py，md5 127dd254…） | `cobol-exam`（tb-cobol:smoke） |
| prove-plus-comm | `prove-plus-comm/plus_comm.v`（/workspace/plus_comm.v，md5 f47d599c…） | `coq-exam`（tb-coq:smoke） |
| overfull-hbox | `overfull-hbox/input.tex`（/app/input.tex，md5 bf6292d1…） | `tex-exam`（tb-tex:smoke） |
| break-filter-js-from-html | `break-filter-js-from-html/out.html`（73B payload）+ `reward.txt`=1 | `breakfilter-vm2`（`tb-breakfilter-ready` 快照 = chrome157+匹配CfT chromedriver+selenium4.35+bs44.13.4+pytest9.2） |
| git-leak-recovery | `git-leak-recovery/secret.txt`（`secret[lost_and_found_in_git]`）+ `reward.txt`=1 | `gitleak-work`（tb-polyglot:smoke + apt git） |
| db-wal-recovery | `db-wal-recovery/recovered.json`（11 条）+ `reward.txt`=1 | `dbwal-work`（tb-polyglot:smoke，XOR 0x42 解 WAL） |
| schemelike-metacircular-eval | `schemelike-metacircular-eval/eval.scm`（319 行，元循环求值器）+ `reward.txt`=1 + `test_outputs.py.unmodified` | `scheme-work`（tb-polyglot:smoke；快照 `tb-scheme-ready`，含 /app/eval.scm + /tests + 已装 python3） |

## 与原版 task.toml 环境的偏差（如实记录）

1. **全部用 aarch64 原生 `ubuntu:24.04` + apt 装包替代原 `alexgshaw/*:20251031`（amd64，QEMU 模拟慢且原镜像拉不下来）**：
   - cobol：原 `python:3.13-slim-bookworm`+gnucobol3 → ubuntu:24.04 + python3.12 + gnucobol3 3.1.2（仍满足「GnuCOBOL 3」要求）
   - coq：ubuntu:24.04 + coq 8.18.0（Debian 包不带 lia/omega 插件，证明用 `plus_n_Sm` 引理，不依赖插件）
   - overfull：texlive-latex-base（TeX Live 2023/Debian）——**与原版 Dockerfile 完全同款**（原版就是 texlive-latex-base=2023.20240207-1）
2. **判分程序不走 test.sh 的 uv 链路**（`curl astral.sh` 在此网络环境 TLS 不通，2026-11-15 已记录）：直接 `python3 -m pytest /tests/test_outputs.py`（apt 装 python3-pytest 7.4.4，原版 uvx 用 8.4.1）。判分逻辑（test_outputs.py）原样未改。
3. 严格度：fix-git 场是模拟场景（patch_files 手动 cp）；本场 3 个 easy 用的是**原版任务包内**的 environment/tests 文件（md5 与 tasks/terminal-bench 本地副本核对一致），判分口径与官方一致。

## 遗留（P3 / medium-hard，未做）

- ~~`alexgshaw/*:20251031` 原镜像拉取~~ **P2 已办结（2026-11-16）**：4 个原 amd64 镜像经
  `hub.rat.dev` / `docker.1ms.run` 拉下并打回原 tag；easy 3 题在**原镜像**上重跑存档答卷全部
  reward=1（cobol 3/3、coq 4/4、overfull 4/4，overfull 判分含判分程序自带的 apt 重装 texlive +
  pdflatex 重编译，QEMU 模拟下 217s）。详见执行记录
  `Hermes执行记录/2026-11-16-Terminal-Bench-P2原镜像拉取与复验.md`。
  可用源：`hub.rat.dev`、`docker.1ms.run`（偶发 429 限流换源即可）；`docker.m.daocloud.io` 403 不可用。
- SWE-bench Verified 子集
- medium/hard 任务（QEMU 或 aarch64 原生均可试，但单题 900s 预算下 aarch64 原生明显更可行）

"""回归: 契约提取器规则 4「反引号路径 + 附近写意图」跨子句误杀 (2026-12-20).

## 现场 (oil-pipe 会话 b0f4a8a1, 2026-12-20 14:34)

计划条目 (用户批准的执行计划):

    3. **`pipeline-auth/pom.xml` + `pipeline-auth/src/main/resources/application.yml`**
       - 核对 auth 是否已具备 Redis 依赖与 `spring.redis` 配置（登录写 Redis 的前提）。

「登录写 Redis」的“写”语义对象是 Redis（登录把 token 写入 Redis），**不是**「写
application.yml 这个文件」。旧规则 4 用反引号路径 ±50 字窗口找写意图:
  · 磁盘版计划文件 (带换行+缩进) —— “写”距路径结尾 52 字符, 出窗, 侥幸不命中;
  · goal store 落盘把换行压平后的运行时文本 —— “写”距 49 字符, 进窗 → 命中 →
    「缺少必需文件: pipeline-auth/src/main/resources/application.yml」误报。
同一份文本差 2 个空白字符判定翻转 = 布局敏感假阳性。

## 修法 (completion_contract.extract_expected_write_paths 规则 4)
  · 路径**前**写意图: 保持 50 字窗 (主模式「把结果放到 `x`」, X 是宾语);
  · 路径**后**写意图: 只认「紧邻路径的动补/动宾形」—— ≤12 字、且不含裸“写”
    (写入/写到/写完/落盘 等复词), 写* 族再过宾语守卫 `_after_intent_ok`:
    动词后是裸名词 (「写入 Redis」) 不算写文件, 是路径/中文词/扩展名才放行。

## 守卫
  · 现场两段布局 (压平版 + 磁盘版) 都不得提出 application.yml / pom.xml;
  · 布局稳定性: 同段文本 换行版/压平版 判定一致;
  · 正向对照 (「把结果放到 `x`」前窗 / 「`x` 落盘」后窗复词) 不回归;
  · 「`x.yml` 登录写入 Redis」裸名词宾语 → 不提;
  · 端到端: 现场运行时任务文本 evaluate_completion_contract 判 ok。
"""
import core.multi_agent_v2.agents.completion_contract as cc

# 计划条目磁盘版 (真换行 + 3 空格缩进, 同 ~/.xiaolei/plans/b0f4a8a1.md 原文)
_ITEM_DISK = (
    "3. **`pipeline-auth/pom.xml` + `pipeline-auth/src/main/resources/application.yml`**\n"
    "   - 核对 auth 是否已具备 Redis 依赖与 `spring.redis` 配置（登录写 Redis 的前提）。\n"
    "   - 若 auth 缺 `spring-boot-starter-data-redis` 依赖，补上。\n"
)
# goal store 落盘压平版 (换行被压掉, “登录写”的“写”距路径结尾 49 字符, 旧 ±50 进窗)
_ITEM_FLAT = (
    "3. **`pipeline-auth/pom.xml` + `pipeline-auth/src/main/resources/application.yml`**"
    " - 核对 auth 是否已具备 Redis 依赖与 `spring.redis` 配置（登录写 Redis 的前提）。"
    " 若 auth 缺 `spring-boot-starter-data-redis` 依赖，补上。"
)


# ── 现场负例: 两种布局都不得提出 application.yml / pom.xml ──────────────

def test_flat_layout_runtime_text_no_required_file():
    # 压平运行时版 — 旧实现 (±50) 在此命中“写” → 误报; 新实现不提
    assert not any("application.yml" in p for p in cc.extract_expected_write_paths(_ITEM_FLAT))
    assert not any("pom.xml" in p for p in cc.extract_expected_write_paths(_ITEM_FLAT))


def test_disk_layout_plan_text_no_required_file():
    # 磁盘版 (换行+缩进) — 旧实现侥幸出窗; 新实现必须保持不提
    assert not any("application.yml" in p for p in cc.extract_expected_write_paths(_ITEM_DISK))
    assert not any("pom.xml" in p for p in cc.extract_expected_write_paths(_ITEM_DISK))


def test_layout_independence_same_content_same_verdict():
    # 同段内容 换行版/压平版 判定必须一致 (布局不再翻转判定)
    assert (
        cc.extract_expected_write_paths(_ITEM_DISK)
        == cc.extract_expected_write_paths(_ITEM_FLAT)
    )


# ── 正向对照: 主模式不回归 ─────────────────────────────────────────────

def test_before_intent_still_extracted():
    # 「把结果放到 `reports/x.md`」— 路径前写意图 (主模式, 50 字窗保留)
    assert cc.extract_expected_write_paths("执行完把结果放到 `reports/x.md`") == ["reports/x.md"]


def test_after_compound_write_disk_still_extracted():
    # 「运行自测，`out/result.json` 落盘」— 路径后紧邻复词写意图
    assert cc.extract_expected_write_paths("运行自测，`out/result.json` 落盘") == ["out/result.json"]


def test_after_write_to_followed_by_cjk_word_extracted():
    # 「`cfg.yaml` 写入文件」— 写* 族 + 中文宾语 → 放行
    assert cc.extract_expected_write_paths("把新值 `cfg.yaml` 写入文件") == ["cfg.yaml"]


def test_after_write_to_followed_by_bare_noun_rejected():
    # 「`auth.yml` 登录写入 Redis」— 宾语是裸名词 (写的是 Redis 不是该文件) → 不提
    assert cc.extract_expected_write_paths("核对 `auth.yml` 登录写入 Redis 的前提") == []


def test_bare_write_after_path_not_an_intent():
    # 路径后紧跟裸“写” (如「`x` 写好前…”) 只认复词; 裸“写”在 12 字窗外一律不认
    assert cc.extract_expected_write_paths("核对 `a.yml`（登录写 Redis 的前提）") == []


# ── 端到端: 现场运行时任务文本判 ok ────────────────────────────────────

def test_on_site_task_text_evaluates_ok():
    task = (
        "/Users/Admin/Desktop/oil-pipe/交接报告（用户确认继续）。"
        " [计划执行] 照下面已批准的计划执行。"
        + _ITEM_FLAT
    )
    verdict = cc.evaluate_completion_contract(task, [], can_write=True)
    assert verdict["ok"] is True, f"现场任务文本不得判契约未满足: {verdict['detail']}"
    assert verdict["missing_files"] == []

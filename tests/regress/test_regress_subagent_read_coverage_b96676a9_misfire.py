"""回归守卫: 子代理读取覆盖门 b96676a9 误判修正（2026-12-15 根因 B）

现场: 两个 explore 子代理（83547aab4cfe / c300a2a7b5f7）任务是「补全
/Users/Admin/Desktop/oil-pipe 前后端启动方式」, 任务正文带「已知事实」交接块 +
「请你」清单。子代理读了 2 个文件并产出完整可用的 Markdown 启动指南, 却被
读取完整性门一票判死: 期望清单 7 项 (裸名 + 绝对路径同文件重复计数 + 子代理无
cwd 契约的相对路径 `src/main/resources/application.yml`), 覆盖 2/7≈0.29 < 0.8
→ 两者 state=error → 主代理 wait_agent 空转 → 会话「又死掉」。

修正 (verdict 函数 band 不动, 既有 16 报告 / mini5 24 锁定语义原样):
  ① 期望清单构造 — 裸名/相对项 (子代理无 cwd 契约, 不可定位) 降级 advisory
     (_demote_unlocatable_reads); 分母按 basename 去重, 同文件多形态只算 1 项
     (_dedup_expected_reads, 优先保留可定位形态)。
  ② 后果侧 — 非读全类 (_is_read_all_task: 清单 <8 且无 每份/逐一/全部 措辞)
     + 已产出实质答复 (_answer_substantive) → 漏读降级「标注放行」
     (success 保持 True, delivery_state=delivered_read_partial + delivery_note
     留痕, 对齐 58ef4a58「验证器已通过 → 豁免判死」口径); 读全类照旧硬驳回。

红线: ① `_read_coverage_verdict` 的 band 语义不动 (16 报告 (16,15)=fail /
     mini5 (24,12)=fail / 短清单 (4,1)=fail 全部锁定);
  ② 硬驳回路径不删 (读全类 + 非实质答复仍走 success=False/state=error);
  ③ `_extract_expected_reads` / `_missing_reads_from` 函数本体不动 (p02c 家族)。
"""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
import sys
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.subagent import spawn as sp


# ── ① 清单构造: demote / dedup ────────────────────────────────────

def test_demote_unlocatable_splits_bare_and_relative():
    hard, adv = sp._demote_unlocatable_reads([
        "Hermes执行记录-2026-12-14-项目交接总结.md",   # 裸名
        "src/main/resources/application.yml",          # 相对
        "/Users/x/vite.config.js",                      # 绝对
        "~/Desktop/report.md",                           # ~ 根
    ])
    assert hard == ["/Users/x/vite.config.js", "~/Desktop/report.md"]
    assert adv == ["Hermes执行记录-2026-12-14-项目交接总结.md",
                   "src/main/resources/application.yml"]


def test_is_locatable_path():
    assert sp._is_locatable_path("/x/a.md")
    assert sp._is_locatable_path("~/a.md")
    assert not sp._is_locatable_path("a.md")
    assert not sp._is_locatable_path("src/a.md")
    assert not sp._is_locatable_path("")


def test_dedup_prefers_locatable_form():
    assert sp._dedup_expected_reads(["a.md", "/x/a.md"]) == ["/x/a.md"]
    assert sp._dedup_expected_reads(["/x/a.md", "a.md"]) == ["/x/a.md"]


def test_dedup_collapses_same_basename_verdict_neutral():
    # 证据口径是 basename (读 /x/a.md 即覆盖 /y/a.md), 分母合并后 verdict 不变
    assert sp._dedup_expected_reads(["/x/a.md", "/y/a.md"]) == ["/x/a.md"]
    # 不同 basename 两项都留
    assert sp._dedup_expected_reads(["/x/a.md", "/y/b.md"]) == ["/x/a.md", "/y/b.md"]


def test_dedup_empty_and_dirty():
    assert sp._dedup_expected_reads([]) == []
    assert sp._dedup_expected_reads(None) == []


# ── ② 后果侧: 读全类 / 实质答复 判定 ─────────────────────────────

def test_read_all_by_long_list():
    assert sp._is_read_all_task("读满以下报告", 16) is True
    assert sp._is_read_all_task("读满以下报告", 8) is True
    assert sp._is_read_all_task("分析", 5) is False


def test_read_all_by_keyword():
    # 「读满全部再收尾」(p02c 锁定场景措辞) → 读全类
    assert sp._is_read_all_task("读取以下文件并整理疑点，读满全部再收尾", 5) is True
    assert sp._is_read_all_task("每份报告都要读取", 3) is True
    # 普通小清单 → 非读全类
    assert sp._is_read_all_task("查看 package.json 的 scripts 字段", 5) is False
    assert sp._is_read_all_task("查看 vite.config.js 端口绑定", 4) is False


def test_answer_substantive_boundaries():
    assert sp._answer_substantive("Based on my exploration, here are the complete "
                                  "startup instructions: " + "细节 " * 100) is True
    assert sp._answer_substantive("short") is False
    # 开头失败自述 (⛔/未能/无法/BLOCKED) → 不算实质
    assert sp._answer_substantive("❌ 未能完成: " + "详情" * 100) is False
    assert sp._answer_substantive("BLOCKED: 无法定位 " + "x" * 300) is False
    assert sp._answer_substantive("") is False
    assert sp._answer_substantive(None) is False


# ── 现场推演: b96676a9 的 7 项清单 → 降级标注放行 ─────────────────

def test_b96676a9_incident_downgrades_to_annotated_pass():
    expected_7 = [
        "Hermes执行记录-2026-12-14-项目交接总结.md",
        "src/main/resources/application.yml",
        "/Users/Admin/Desktop/oil-pipe/Hermes执行记录-2026-12-14-项目交接总结.md",
        "/Users/Admin/Desktop/oil-pipe/pipeline-react/vite.config.js",
        "/Users/Admin/Desktop/oil-pipe/pipeline-energy-cloud/pipeline-gateway/"
        "src/main/resources/application.yml",
        "/Users/Admin/Desktop/oil-pipe/pipeline-react/package.json",
        "/Users/Admin/Desktop/oil-pipe/pipeline-agent/main.py",
    ]
    hard, _adv = sp._demote_unlocatable_reads(expected_7)
    deduped = sp._dedup_expected_reads(hard)
    assert len(deduped) == 5
    missing = [p for p in deduped if "vite" in p or "application.yml" in p
               or "Hermes" in p]
    assert len(missing) == 3
    # verdict 函数照旧 fail (band 未动)
    assert sp._read_coverage_verdict(len(deduped), len(missing)) == "fail"
    # 但后果侧: 非读全 + 实质答复 → 降级
    task = "任务：补全 /Users/Admin/Desktop/oil-pipe 前后端启动方式。请你：1. 查看 package.json 2. 查看 vite.config.js"
    answer = "Based on my exploration of the project, here are the complete startup instructions: " + "步骤 " * 60
    assert sp._is_read_all_task(task, len(deduped)) is False
    assert sp._answer_substantive(answer) is True
    # → 接线里的 _rc_downgrade 条件为真 (源码守卫另钉死该分支存在)


def test_16_reports_read_one_still_hard_kill():
    # 锁定事故: 16 份报告读 1 → 读全类 + (无论答复多实质) 不降级
    task = "读满以下 16 份报告并汇总疑点"
    assert sp._is_read_all_task(task, 16) is True
    assert sp._read_coverage_verdict(16, 15) == "fail"
    # 小清单 + 非实质答复 (失败自述) 也不降级
    assert sp._answer_substantive("未能完成: 找不到文件") is False


# ── 源码结构守卫 (防未来重排/删分支复活误判) ─────────────────────

def _spawn_src() -> str:
    return Path(sp.__file__).read_text(encoding="utf-8")


def test_wiring_demotes_and_dedups_before_count():
    src = _spawn_src()
    i = src.index("_drop_write_targets(_expected_reads, task_description)")
    j = src.index("_expected_reads_count = len(_expected_reads)")
    seg = src[i:j]
    assert "_demote_unlocatable_reads(" in seg, "裸/相对项必须在计数前降级"
    assert "_dedup_expected_reads(" in seg, "分母必须在计数前 basename 去重"


def test_fail_branch_has_downgrade_and_keeps_hard_kill():
    src = _spawn_src()
    i = src.index('if _verdict == "fail":')
    j = src.index("# 2026-10-31 (05e7ee0fe8df", i)
    seg = src[i:j]
    assert "_rc_downgrade" in seg, "fail 分支必须有后果侧降级判定"
    assert "_is_read_all_task(" in seg and "_answer_substantive(" in seg
    assert "read_coverage_fail_downgraded" in seg, "降级必须留痕 metadata"
    assert '"delivered_read_partial"' in seg
    # 硬驳回路径不许删 (读全类 / 非实质答复照旧判死)
    assert 'session.state = "error"' in seg
    assert "请补齐读取后再总结" in seg


def test_verdict_bands_untouched():
    assert sp._read_coverage_verdict(24, 0) == "ok"
    assert sp._read_coverage_verdict(10, 1) == "warn"
    assert sp._read_coverage_verdict(10, 2) == "warn"
    assert sp._read_coverage_verdict(10, 3) == "fail"
    assert sp._read_coverage_verdict(4, 1) == "fail"
    assert sp._read_coverage_verdict(16, 15) == "fail"
    assert sp._read_coverage_verdict(24, 12) == "fail"

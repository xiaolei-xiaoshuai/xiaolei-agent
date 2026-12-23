"""回归守卫：外层循环「文件存在」条件证据面 + write_file/edit_file 写证据面（2026-11-22 F3/F3b/F9b 建, 2026-11-27 迁移）。

## 2026-11-22 原始守卫（F3b/F9b 三层）

活体现场（loop 0e08bb2b，报告 Hermes执行记录/2026-11-22-loop与add能力边界实测.md）：
/goal 「在 /tmp/goal_add_demo 创建 demo.txt，第一行写 FIRST」/「文件存在」——内层用
execute_shell `echo "FIRST" > demo.txt` 真写盘（6 字节），但写证据面只认
write_file「已写入文件:」/ edit_file「编辑完成:」工具文案 → 条件判 False +
内层完成门驳回 → 3 连败 → F6 task_stuck 误杀；重驱动后 all_done 又因共享
证据池 + 斜杠误切产生假阳性。

本文件原守三层（全 hermetic，tmp_path + 构造 tool_results，不碰生产目录/外网）：
1. `_extract_written_files` 认 execute_shell 成功条目的重定向目标
   （`>` / `>>` / `tee [-a]`；`2>/dev/null` 与失败命令不进池）【F9b】；
2. `_condition_evidence_met` 的「文件存在」类条件：从条件+任务文本提取带白名单
   后缀的文件名 token → 逐个「探盘 or 证据池 basename 命中」，全部命中才 True；
   提取不到 token 时回退旧语义（池非空即 True）【F3b】；
3. `_run_loop_iterations` 把全部任务描述喂给条件判定（结构守卫）【F3b】。

## 2026-11-27 迁移（工具面瘦身批，语义变更）

**工具面瘦身批把 F9b（shell 重定向写目标进证据池）+ F3b（「文件存在」探盘 /
task_descs 文件名 token 提取）这两个减法整体回滚了**：
- `loop_handler._extract_written_files` 回到只认 write_file「已写入文件:」/
  edit_file「编辑完成:」两种工具文案；shell 重定向写目标不再进池
  （`_SHELL_REDIRECT_RE` / `_SHELL_TEE_RE` / `_SHELL_QUOTE_RE` /
  `_SHELL_DEV_TARGETS` / `_shell_write_targets` 已删）；
- `loop_handler._condition_evidence_met` 签名回到 `(condition_desc, tool_results)`，
  task_descs 参数删除；「文件存在」条件回到「池非空 → True」，不再按任务文本探盘
  （`_condition_file_tokens` / `_dir_candidates_from_text` 已删）。

故 F3b/F9b 的正向断言（shell 重定向 / tee / 追加 / devnull 过滤 / 全路径探盘 /
basename 池命中 / 多文件全须存在 / URL 非文件 token / 结构守卫 / task_descs 关键字）
共 12 例随门禁本体一并退役 —— 这是「代码语义变更时迁移并注明」, 非误删也非丢守卫：
门禁本体（函数 + 调用点）已被有意拿掉，守着它的断言无处可依。

本文件现保留仍在生产链路上的行为 + 钉住回滚后的语义（防将来既误复活也误再删）：
- 核心写证据面（F3）：write_file/edit_file 的旧形状 / 新形状提取、失败 shell 不进池；
- 回滚后语义钉：shell 重定向写目标不再进池 + 「文件存在」= 池非空（探盘已取消）；
- 链接条件（网页链接）仍按池判定（11-22 起语义未变，只去掉 task_descs 参数）。

> 若日后重新启用 F3b/F9b 证据层，需同时恢复 `loop_handler._SHELL_REDIRECT_RE` /
> `_shell_write_targets` / `_condition_file_tokens` + `_condition_evidence_met(task_descs=...)`
> 并重建此处退役的 12 例断言。
"""

import pytest

from cli.handlers import loop_handler as lh


# ── 构造 tool_results 条目的辅助 ────────────────────────────────────────

def _shell_entry(command: str, success: bool = True) -> dict:
    """execute_shell 的新形状条目（tool_call + success + result.data）。"""
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": success,
        "result": {"ok": success, "data": f"[沙盒] ✅ 执行成功(退出码 0)" if success else "[沙盒] ❌ 失败"},
    }


def _write_file_entry(path: str, success: bool = True) -> dict:
    return {
        "tool_call": {"name": "write_file", "arguments": {"path": path, "content": "x"}},
        "success": success,
        "result": {"ok": success, "data": f"✅ 已写入文件: {path} (1 字节)" if success else "❌"},
    }


# ── 1. 核心写证据面（F3）: write_file / edit_file 工具文案 ───────────────

def test_old_shape_entries_unchanged():
    # 旧形状（顶层 ok/data、无 tool_call）+ 新形状 write_file 都认（不破既有行为）
    results = [
        {"ok": True, "data": "✅ 已写入文件: /tmp/w.html (3 字节)"},
        _write_file_entry("/tmp/w2.md"),
    ]
    assert lh._extract_written_files(results) == ["/tmp/w.html", "/tmp/w2.md"]


def test_failed_shell_command_not_in_pool():
    # 失败命令不进池（回滚后 shell 本就不解析，失败更是零产出）
    results = [_shell_entry("echo x > /x/a.txt", success=False)]
    assert lh._extract_written_files(results) == []


# ── 2. 回滚后语义钉: shell 重定向不进池 + 「文件存在」= 池非空 ───────────

def test_shell_redirect_no_longer_in_pool():
    """F9b 已回滚：成功的 shell 重定向写目标也不再进写证据池（只认 write_file/edit_file 文案）。"""
    results = [_shell_entry('mkdir -p /x && echo "FIRST" > /x/demo.txt')]
    assert lh._extract_written_files(results) == []


def test_condition_file_exists_means_pool_nonempty():
    """F3b 已回滚：「文件存在」条件不再按任务文本探盘, 就是「池非空 → True」。
    池由 write_file/edit_file 填, 仅 shell 写盘（不进池）时即便文件在盘上也判 False。"""
    # write_file 进池 → True
    assert lh._condition_evidence_met("文件存在", [_write_file_entry("/tmp/w.html")]) is True
    # 仅 shell 重定向写（不进池）→ False（即便文件真在盘上也不探盘）
    assert lh._condition_evidence_met("文件存在", [_shell_entry("echo x > /x/a.txt")]) is False
    # 空池 → False
    assert lh._condition_evidence_met("文件存在", []) is False


def test_link_condition_still_pool_based(tmp_path):
    # 「链接」分支语义不变：池里文件含 http 链接才 True（tmp_path 保证 hermetic）
    p = tmp_path / "w.html"
    pool = [_write_file_entry(str(p))]
    assert lh._condition_evidence_met("网页链接", pool) is False
    p.write_text("参考 https://example.com", encoding="utf-8")
    assert lh._condition_evidence_met("网页链接", pool) is True


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

"""回归守卫: 完成契约不许把"已经写到桌面的文件"判成缺失 (2026-10-27 真机)

## 现场 (workflow_runs/1793107471)

LLM 生成的 JS 工作流里第一个节点:

```js
agent(`请在桌面创建文件 writer_verify.txt，内容严格为：多Agent链路P5修复验证通过`, {label: "writer"})
```

节点真的写成功了 (`/Users/Admin/Desktop/writer_verify.txt`, 16 字节),
也调了 `update_goal(complete)`, 收尾却被契约判死:

```
⚠️ 完成契约未满足：缺少必需文件: writer_verify.txt
node: writer | status: failed
编排完成但无结果: Error: 缺少必需文件: writer_verify.txt
```

## 根因

`extract_expected_write_paths("...在桌面创建文件 writer_verify.txt...")` 只能
提取到**裸文件名** `writer_verify.txt` (目录在中文"桌面"里, 不在路径里), 而
`evaluate_completion_contract` 的判定是:

```python
missing_files = [... if not os.path.exists(os.path.expanduser(p))]
```

即**按 cwd 拼路径** → cwd 下当然没有 → 判缺失。

**目录是我们猜的, 文件是它真写的。** 裸文件名的存在性不能只认 cwd。

## 修法

`_required_file_present(path, written)`:

1. 原样路径 (cwd / 绝对 / ~) 存在 → 满足
2. 本次 run 里 **成功写过** 同 basename 的文件 → 满足 (写哪儿都算交付)
3. `~/Desktop` `~/Downloads` `~/Documents` 下有同 basename → 满足

明确带目录的路径 (含 `/`) 仍严格按该路径判定 —— 不放"写错地方"。

## 守卫点

- 裸文件名 + 真写到桌面 → 不缺失 (本次 bug)
- 裸文件名 + 一个字节都没写 + cwd/常见目录都没有 → 仍缺失 (负向对照)
- 裸文件名 + 文件在常见输出目录 (monkeypatch) → 不缺失
- 显式路径 + 写到别处 → 仍缺失 (严格性不能被放宽掉)
- 显式路径 + 真写到该路径 → 不缺失 (原行为不变)
"""
import os
from pathlib import Path

from core.multi_agent_v2.agents import completion_contract as cc

_DESKTOP_TASK = "请在桌面创建文件 writer_verify.txt，内容严格为：多Agent链路P5修复验证通过。不要添加任何多余字符。"


def _write(path: str, ok: bool = True):
    return {
        "tool_call": {"name": "write_file", "arguments": {"path": path}},
        "success": ok,
        "result": "ok",
    }


def test_bare_filename_written_to_desktop_is_not_missing():
    """本次 bug: 裸文件名 + 真写到桌面 → 不缺失。"""
    verdict = cc.evaluate_completion_contract(
        _DESKTOP_TASK,
        [_write("/Users/Admin/Desktop/writer_verify.txt")],
        can_write=True,
    )
    assert verdict["required_files"] == ["writer_verify.txt"], verdict
    assert verdict["missing_files"] == [], (
        f"文件确实写到了桌面, 不该判缺失: {verdict['detail']}")
    assert verdict["ok"] is True


def test_default_tilde_dirs_are_expanded(tmp_path, monkeypatch):
    """2026-11-20 真机 bug: 默认 _COMMON_OUTPUT_DIRS 带 '~' 未展开。

    现场: /goal 任务"在桌面创建 loop_smoke_test.txt", agent 用 execute_shell
    把文件写到真实桌面, 但完成契约里 dirs = ["~/Desktop", ...] 没 expanduser,
    os.path.exists("~/Desktop/loop_smoke_test.txt") 不认 '~' → 判缺失 →
    外层循环空转 10 轮到 max_iterations_reached, 尽管文件确实存在。

    本守卫**保留**默认带 ~ 的 _COMMON_OUTPUT_DIRS, 只把 HOME 重定向到 tmp,
    在 tmp/Desktop 下放同名文件。若实现漏了 expanduser 则判缺失 → 测试红。
    """
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    (desktop / "tilde_verify.txt").write_text("hi", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))

    verdict = cc.evaluate_completion_contract(
        "请在桌面创建文件 tilde_verify.txt，内容 hi。",
        [],
        can_write=True,
    )
    assert verdict["required_files"] == ["tilde_verify.txt"], verdict
    assert verdict["missing_files"] == [], (
        f"默认 ~/Desktop 的 '~' 必须展开, 文件确实在桌面: {verdict['detail']}")
    assert verdict["ok"] is True


def test_bare_filename_with_no_write_and_nowhere_found_still_missing(tmp_path, monkeypatch):
    """负向对照: 啥也没写、常见目录也没有 → 仍判缺失 (门禁不能被关掉)。"""
    monkeypatch.setattr(cc, "_COMMON_OUTPUT_DIRS", (str(tmp_path),))
    monkeypatch.chdir(tmp_path)
    verdict = cc.evaluate_completion_contract(_DESKTOP_TASK, [], can_write=True)
    assert verdict["missing_files"] == ["writer_verify.txt"], verdict
    assert verdict["ok"] is False
    assert "缺少必需文件" in verdict["detail"]


def test_bare_filename_found_in_common_output_dir(tmp_path, monkeypatch):
    """裸文件名 + 文件在常见输出目录下 → 不缺失 (用户手工放过去的也算在)。"""
    (tmp_path / "writer_verify.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(cc, "_COMMON_OUTPUT_DIRS", (str(tmp_path),))
    verdict = cc.evaluate_completion_contract(_DESKTOP_TASK, [], can_write=True)
    assert verdict["missing_files"] == [], verdict


def test_explicit_path_written_elsewhere_still_missing(tmp_path):
    """显式给了目录 → 仍严格按该路径判 (写到别处不算, 不放宽)。"""
    target = tmp_path / "reports" / "final.md"
    verdict = cc.evaluate_completion_contract(
        f"请写一份报告保存到 {target}",
        [_write(str(tmp_path / "other" / "final.md"))],
        can_write=True,
    )
    assert str(target) in verdict["missing_files"], verdict
    assert verdict["ok"] is False


def test_explicit_path_written_exactly_is_ok(tmp_path):
    """原行为不变: 显式路径真写了 → 满足。"""
    target = tmp_path / "reports" / "final.md"
    target.parent.mkdir(parents=True)
    target.write_text("done", encoding="utf-8")
    verdict = cc.evaluate_completion_contract(
        f"请写一份报告保存到 {target}",
        [_write(str(target))],
        can_write=True,
    )
    assert verdict["missing_files"] == [], verdict
    assert verdict["ok"] is True


def test_failed_write_does_not_satisfy_bare_name(tmp_path, monkeypatch):
    """写失败了 (success=False) 不能当"写过" → 仍缺失。"""
    monkeypatch.setattr(cc, "_COMMON_OUTPUT_DIRS", (str(tmp_path),))
    monkeypatch.chdir(tmp_path)
    verdict = cc.evaluate_completion_contract(
        _DESKTOP_TASK,
        [_write("/Users/Admin/Desktop/writer_verify.txt", ok=False)],
        can_write=True,
    )
    assert verdict["missing_files"] == ["writer_verify.txt"], verdict


def test_readonly_agent_still_skips_contract():
    """只读 agent 跳过契约 (原行为不变)。"""
    verdict = cc.evaluate_completion_contract(_DESKTOP_TASK, [], can_write=False)
    assert verdict["required_files"] == []
    assert verdict["ok"] is True


def test_source_guard_missing_files_uses_helper():
    """源码守卫: 存在性判定必须走 `_required_file_present`, 别再退回裸 exists。

    2026-10-28 迁移: 调用点新增 `hint_dirs`（任务文本里提到的目录，兜底上游产出的
    裸文件名）。语义不变（仍走 helper），断言改成"调用 helper 且传 hint_dirs"。

    2026-11-22 F3b 迁移: 调用点再加 `required_siblings`（双发提取裸名+sibling
    显式路径的去重兜底），调用变多行 → 断言改成"调用 helper 且传 hint_dirs +
    required_siblings"（语义换防，用例未删；退回裸 exists 同样会被本断言拦住）。
    """
    src = (Path(__file__).resolve().parents[2]
           / "core" / "multi_agent_v2" / "agents" / "completion_contract.py"
           ).read_text(encoding="utf-8")
    import re as _re
    m = _re.search(
        r"_required_file_present\(\s*p,\s*written,\s*hint_dirs,([^\)]*)\)", src
    )
    assert m is not None, (
        "missing_files 判定必须用 _required_file_present(p, written, hint_dirs, …), "
        "否则\"在桌面创建 x.txt\"会再次被判缺失")
    assert "required_siblings" in m.group(1), (
        "双发提取（裸名+拼接路径）的去重兜底依赖 required_siblings，丢了会再误判缺失")
    assert "written = _written_paths(results)" in src

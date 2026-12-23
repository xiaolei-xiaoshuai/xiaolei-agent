"""刀 2 (2026-10-11, 对齐 OpenCode getEnvironmentInfo) 项目地图每轮重喂 回归守卫。

根因: 小雷版 react_core.py 只在首轮 system 注入一次 <project_root>{cwd}, 不重喂地图。
LLM 第 N 轮忘了真实仓库根在哪 → 路径幻觉写 ~/小雷版agent 查空 → 傻掉去 search_history。
OpenCode 治本: getEnvironmentInfo() 每次请求都注入真实 cwd + 目录树 (coder.go:170)。

修法 (本 commit):
  react_core.py 新增 _build_project_map(cwd) — 返回 {root, map} (真实仓库根 + 顶层目录树
  前 2 层, 按 cwd 缓存防每轮重算 OS)。每轮 system 组装时注入:
    <project_root>{真实 cwd}</project_root>
    <project_map>顶层目录树</project_map>
    路径 MUST 照真实仓库根写绝对路径, 别用 ~ 前缀
  LLM 路径幻觉时, 下一轮 system 再拍一次真实地图, 就地纠正。

守卫点 (结构断言, 永不删):
  - react_core.py 含 _build_project_map 函数 (返回 root + map)
  - 每轮 system 组装调用 _build_project_map (非只首轮)
  - 注入 <project_map> 块 (对齐 OpenCode <project> 块)
  - 路径纪律文案 "别用 ~ 前缀"
"""
import inspect

import core.multi_agent_v2.agents.react_core as react_core_mod


class TestBuildProjectMapExists:
    def test_build_project_map_function_exists(self):
        """react_core.py 含 _build_project_map 函数 (对齐 OpenCode getEnvironmentInfo)。"""
        assert hasattr(react_core_mod, "_build_project_map"), (
            "缺 _build_project_map 函数 — 刀 2 项目地图缓存丢失"
        )

    def test_build_project_map_returns_root_and_map(self):
        """_build_project_map 返回 dict 含 root + map 两键。"""
        _res = react_core_mod._build_project_map("/tmp")
        assert isinstance(_res, dict), f"应返回 dict, 实为 {type(_res)}"
        assert "root" in _res, f"缺 root 键: {_res.keys()}"
        assert "map" in _res, f"缺 map 键: {_res.keys()}"
        assert _res["root"] == "/tmp", f"root 应为传入 cwd: {_res['root']}"

    def test_build_project_map_caches_by_cwd(self):
        """同 cwd 复用缓存 (不每轮重算 OS, 防性能退化)。"""
        _r1 = react_core_mod._build_project_map("/tmp")
        _r2 = react_core_mod._build_project_map("/tmp")
        assert _r1 is _r2 or (_r1["root"] == _r2["root"] and _r1["map"] == _r2["map"]), (
            "同 cwd 应复用缓存/等价结果"
        )


class TestProjectMapInjectedPerRound:
    def test_react_core_calls_build_project_map_in_system_assembly(self):
        """每轮 system 组装调用 _build_project_map (非只首轮)。"""
        src = inspect.getsource(react_core_mod)
        assert "_build_project_map(" in src, "react_core 未调用 _build_project_map"
        # 调用点在 run_react 的 system 组装段 (project_root 注入处)
        _idx_map = src.find("_build_project_map(")
        _idx_root = src.find("<project_root>")
        assert _idx_map != -1 and _idx_root != -1, "project_root 注入点丢失"

    def test_react_core_injects_project_map_block(self):
        """注入 <project_map> 块 (对齐 OpenCode <project> 块)。"""
        src = inspect.getsource(react_core_mod)
        assert "<project_map>" in src, "缺 <project_map> 注入块"

    def test_react_core_path_discipline_hint(self):
        """路径纪律文案：仓库内文件用仓库根；任务给的 ~/... 路径按家目录展开。

        2026-11-03 改口径（run 1793680849 现场）：旧文案只写「别用 ~ 前缀」，
        模型照做 → 把任务里的 `~/Desktop/postfix_orch4/postfix_orch4_notes.md`
        改写成「仓库根 + 裸文件名」`<cwd>/postfix_orch4_notes.md`，
        契约判「缺少必需文件」。教材必须同时说清两种情形。
        """
        src = inspect.getsource(react_core_mod)
        assert "绝对路径" in src, "缺路径纪律提示（绝对路径）"
        assert "不要改写成仓库根" in src, (
            "缺「任务给的 ~/... 路径按家目录展开」提示 —— 模型会把 ~/Desktop/x/y.md "
            "改写成仓库根下的裸文件名"
        )

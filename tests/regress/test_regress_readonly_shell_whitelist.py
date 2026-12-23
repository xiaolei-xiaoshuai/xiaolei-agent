"""2026-11-05 受控只读 shell 白名单 (analyze/explore 子代理) 守卫。

现场: CocosCreator 3.8.8 分析 (47a8061ad376), task 要求"用 npx @electron/asar
list / strings 找 800MB asar 包的线索"，但 analyze 子代理 disallowed 了
execute_shell → 干不了活, 被读完整性守卫驳回一份完整报告。

修法: analyze/explore profile 开 `readonly_shell=True`, execute_shell 进工具面但
受白名单门管 (_is_readonly_shell_allowed)。白名单只放行不写不删、不联网、不后台
的探查命令; 写/删/联网/后台/串联一律拒绝。

覆盖核心断言:
  ① 只读探查命令 (ls/grep/rg/cat/strings/xxd/find/npx @electron/asar list) 放行
  ② 写/删命令 (rm/mv/cp/mkdir/touch) 拒绝
  ③ 联网/脚本命令 (curl/wget/python/node/bash/npx 其它包) 拒绝
  ④ 后台/串联/管道 (| ; & > <) 拒绝
  ⑤ git 只读子命令放行, 写子命令 (git push) 拒绝
  ⑥ unzip 只列 (-l/-v/-t) 放行, 解压落盘拒绝
  ⑦ analyze/explore profile 的 disallowed 不再含 execute_shell, 但含 execute_python
  ⑧ _readonly_shell flag 注入到 execute_shell args (tool_executor 语义)
"""

from core.multi_agent_v2.tools.tool_registry import (
    _is_readonly_shell_allowed,
    _readonly_shell_refusal,
)
from core.multi_agent_v2.agents.subagent.types import PROFILE_PERMISSIONS, AgentProfile


class TestReadonlyShellWhitelist:
    def test_readonly_explorer_allowed(self):
        """① 只读探查命令放行。"""
        for _cmd in (
            "ls -la /x",
            "grep -r pattern /src",
            "rg 'foo' src/",
            "cat main.py",
            "head -20 log.txt",
            "tail -f log.txt",
            "strings /x/app.asar",
            "xxd /x/node.bin",
            "file /x/app.asar",
            "stat /x",
            "find . -name '*.py' -maxdepth 3",
            "wc -l a.py b.py",
            "du -sh /x",
            "npx --yes @electron/asar list /x/app.asar",
            "npx --yes @electron/asar extract-file /x/app.asar main.js",
            "git log --oneline -5",
            "git status",
            "git diff",
            "git grep 'pattern'",
            "unzip -l archive.zip",
            "unzip -v archive.zip",
        ):
            assert _is_readonly_shell_allowed(_cmd), f"只读命令应放行: {_cmd}"

    def test_write_delete_rejected(self):
        """② 写/删命令拒绝。"""
        for _cmd in (
            "rm -rf /tmp/x",
            "mv a b",
            "cp a b",
            "mkdir /tmp/x",
            "touch a",
            "echo hello > a.txt",
            "echo data | tee a.log",
            "ln -s /x /y",
        ):
            assert not _is_readonly_shell_allowed(_cmd), f"写/删命令应拒绝: {_cmd}"

    def test_network_script_rejected(self):
        """③ 联网/脚本/解释器命令拒绝 (防"只读"名义下传数据/跑脚本)。"""
        for _cmd in (
            "curl https://example.com",
            "wget http://x",
            "python3 script.py",
            "node app.js",
            "npx some-other-pkg",
            "bash -c 'rm -rf /'",
            "sh -c 'echo hi'",
            "ssh user@host",
            "scp a remote:b",
            "nc host 1234",
        ):
            assert not _is_readonly_shell_allowed(_cmd), f"联网/脚本命令应拒绝: {_cmd}"

    def test_readonly_pipe_allowed(self):
        """④a 只读命令 | 只读命令 管道放行 (每段都在只读表 → 无写副作用)。"""
        for _cmd in (
            "grep -r pattern src/ | head -20",
            "ls /x | wc -l",
            "find . -name \'*.py\' | rg main",
            "cat a | tail -5",
            "strings /x/app.asar | head",
            "git log --oneline | head -5",
        ):
            assert _is_readonly_shell_allowed(_cmd), f"只读管道应放行: {_cmd}"

    def test_pipe_with_write_or_network_rejected(self):
        """④b 管道任一段含写操作词 / 网络词 → 拒绝。"""
        for _cmd in (
            "cat a | tee b.log",
            "ls | rm x",
            "cat a > out | head",
            "curl x | head",
            "grep a | python -c \'bad\'",
        ):
            assert not _is_readonly_shell_allowed(_cmd), f"含写/联网管道应拒绝: {_cmd}"

    def test_background_serial_rejected(self):
        """④c 后台/串联/重定向/命令替换 一律拒绝。"""
        for _cmd in (
            "ls; rm x",
            "ls && rm x",
            "ls || rm x",
            "cat a > out",
            "cat < in",
            "echo `rm x`",
            "echo $(rm x)",
            "rm x &",
            "ls &",
        ):
            assert not _is_readonly_shell_allowed(_cmd), f"组合命令应拒绝: {_cmd}"

    def test_git_write_subcmd_rejected(self):
        """⑤ git 写子命令 (push/add/commit/checkout) 拒绝, 只读子命令放行。"""
        for _sub in ("push", "add", "commit", "checkout", "clone", "fetch"):
            assert not _is_readonly_shell_allowed(f"git {_sub}"), f"git {_sub} 应拒绝"
        for _sub in ("log", "diff", "show", "status", "branch", "grep", "rev-parse", "ls-files"):
            assert _is_readonly_shell_allowed(f"git {_sub}"), f"git {_sub} 应放行"

    def test_unzip_extract_rejected(self):
        """⑥ unzip 解压落盘拒绝, 只列/测放行。"""
        assert not _is_readonly_shell_allowed("unzip archive.zip -d /x"), "unzip 解压落盘应拒绝"
        assert not _is_readonly_shell_allowed("unzip archive.zip"), "unzip 无 -l 应拒绝 (默认解压)"
        for _flag in ("-l", "-v", "-t", "--list"):
            assert _is_readonly_shell_allowed(f"unzip {_flag} archive.zip"), f"unzip {_flag} 应放行"

    def test_empty_rejected(self):
        assert not _is_readonly_shell_allowed("")
        assert not _is_readonly_shell_allowed("   ")


class TestProfileFlag:
    def test_analyze_explore_profile_flag(self):
        """⑦ analyze/explore profile 的 readonly_shell=True, 且 disallowed 不再含
        execute_shell (但保留 execute_python 禁) — 受控只读 shell 进工具面。"""
        for _profile in (AgentProfile.ANALYZE, AgentProfile.EXPLORE):
            perm = PROFILE_PERMISSIONS[_profile]
            assert perm.get("readonly_shell") is True, f"{_profile} 应开 readonly_shell"
            assert "execute_shell" not in (perm.get("disallowed") or []), \
                f"{_profile} 的 execute_shell 应放行 (受 readonly 门管)"
            assert "execute_python" in (perm.get("disallowed") or []), \
                f"{_profile} 的 execute_python 应仍禁用 (脚本高危)"

    def test_general_build_profile_no_readonly(self):
        """general/build/read_write/orchestrator 不标 readonly_shell (保持全能力)。"""
        for _profile in (AgentProfile.GENERAL, AgentProfile.BUILD,
                         AgentProfile.READ_WRITE, AgentProfile.ORCHESTRATOR):
            perm = PROFILE_PERMISSIONS[_profile]
            assert perm.get("readonly_shell") is not True, f"{_profile} 不应开 readonly_shell"


class TestRefusalText:
    def test_refusal_mentions_readonly_semantics(self):
        """⑧ 拒绝文案必须告诉 LLM: 这是只读 shell + 能用什么 + 不能用什么。"""
        _txt = _readonly_shell_refusal("rm -rf /x")
        assert "只读" in _txt
        assert "npx" in _txt or "asar" in _txt, "应指引 asar 探查正路"
        assert "禁止" in _txt or "不要" in _txt
        _txt2 = _readonly_shell_refusal("curl https://x")
        assert "只读" in _txt2

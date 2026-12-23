"""小雷版 agent 测试全局 conftest — 参考 hermes-agent/tests/conftest.py 封闭宇宙设计

四大不变量（autouse fixture 自动生效，测试自己不用写）：

1. 凭据环境变量清空 — 本地 API key 不能泄进测试；
   真实 LLM 测试必须显式打 real_llm 标记才恢复
2. 隔离状态目录 — XIAOLEI_STATE_DIR 指到临时目录；
   核心代码读 ~/.xiaolei 的路径在测试中被重定向
3. 确定性 — TZ=UTC、LANG=C.UTF-8、PYTHONHASHSEED=0、PYTHONUTF8=1
4. 分层标记 — real_llm / slow 测试默认跳过（配合 pyproject addopts）

与 Hermes conftest 的对齐（2026-09-19）：
  - Hermes 额外做了 logging 防泄漏（block builtins.open 写生产日志）
    小雷版目前用 loguru，不会自动挂到 root logger，风险较低
  - Hermes 设 PYTEST_CURRENT_TEST / PYTEST_VERSION 供 internal guard 用
    小雷版暂无此需求，暂不引入
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

# 项目根加入 sys.path（tests/ 在仓库根下）
PROJECT_ROOT = Path(__file__).parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# ── 收集期之前固化生产路径（学 hermes: ORDER MATTERS）──
# 在任何 test 模块 import 之前捕获真实 ~/.xiaolei，
# 写保护 guard 用它判断"这次写是否打到生产目录"
_PRE_SANDBOX_XIAOLEI = os.path.expanduser("~/.xiaolei")

# ── 本地 Ollama/LM Studio provider 测试宇宙禁用 (2026-10-01) ──
# local 档案在 import 时自动检测 Ollama 端点 (用户跑 LM Studio 时返回 True),
# 会注册进 provider 注册表污染全局路由 (回归 test_provider_hermes_style 根因)。
# 测试宇宙必须 hermetic — 在 core 模块 import 前设此 flag, 永不注册 local。
os.environ["LLM_LOCAL_DISABLED"] = "1"

# ── 本地 llama-server fork (bonsai) provider 测试宇宙禁用 (2026-10-06) ──
# bonsai 档案在 import 时探 8080 /v1/models 端点 (本机跑 Bonsai-demo fork 时
# 返回 True), 会注册进 provider 注册表污染全局路由 — 同 local 根因。
# 在 core 模块 import 前设此 flag, 永不注册 bonsai。
# 需要它的测试文件内用 BONSAI_SERVER_ENABLED=1 强制注册 (模拟端点契约)。
os.environ["BONSAI_SERVER_DISABLED"] = "1"


def _points_at_production_xiaolei(value: str) -> bool:
    """给定路径是否解析到真实生产 ~/.xiaolei。生产目录的写入必须拒绝。"""
    if not value:
        return False
    try:
        return Path(value).expanduser().resolve() == Path(_PRE_SANDBOX_XIAOLEI).resolve()
    except (OSError, ValueError):
        return False


# 凭据形态环境变量：以这些后缀结尾 = 凭据（hermes 同款规则）
_CREDENTIAL_SUFFIXES = (
    "_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_CREDENTIALS", "_AUTH",
)

# 需要保留的非凭据（按需追加）
_CREDENTIAL_EXEMPT = set()

# 真实目录中测试真正需要的最小凭据（real_llm 标记的测试才的环境）
# 按路由表: openrouter → OPENROUTER_API_KEY / LLM_API_KEY, deepseek → DEEPSEEK_API_KEY,
# agnes → AGNES_API_KEY (default 兜底链, 见 provider_profiles.py agnes 档案)
_REAL_LLM_KEEP = ("DEEPSEEK_API_KEY", "OPENROUTER_API_KEY", "LLM_API_KEY", "AGNES_API_KEY")


@pytest.fixture(autouse=True)
def _hermetic_environment(monkeypatch, request):
    """每个测试自动生效的环境隔离（hermes _hermetic_environment 平替）。

    - 凭据环境变量清空（real_llm 标记的测试豁免）
    - TZ / PYTHONHASHSEED 固定
    - XIAOLEI_HOME / 状态目录指向临时目录
    """
    # 1) 清凭据（real_llm 测试豁免，让它们能用真 key 调真模型）
    is_real_llm = request.node.get_closest_marker("real_llm") is not None
    for var in list(os.environ.keys()):
        if var in _CREDENTIAL_EXEMPT:
            continue
        if any(var.endswith(sfx) for sfx in _CREDENTIAL_SUFFIXES):
            if is_real_llm and var in _REAL_LLM_KEEP:
                continue
            monkeypatch.delenv(var, raising=False)

    # 2) 确定性（对齐 Hermes: TZ + LANG + PYTHONHASHSEED + PYTHONUTF8）
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("PYTHONHASHSEED", "0")
    monkeypatch.setenv("PYTHONUTF8", "1")

    # 3) 状态目录沙盒 — 核心代码用 ~/.xiaolei 的地方在测试中重定向
    #    通过环境变量 XIAOLEI_STATE_DIR 让代码走 tempdir（项目侧只读此变量时生效）
    tmp_state = tempfile.mkdtemp(prefix="xiaolei_test_state_")
    monkeypatch.setenv("XIAOLEI_STATE_DIR", tmp_state)
    monkeypatch.setenv("XIAOLEI_TEST_MODE", "1")
    # DAG 状态机快照目录独立于 XIAOLEI_STATE_DIR（见 dag_snapshots_dir）:
    # 生产默认 ~/.xiaolei/workflow_runs，测试必须显式重定向到同一 temp 根，
    # 否则写侧随 XIAOLEI_STATE_DIR 进 temp、读侧却读真实 ~/.xiaolei → 测试假阴性/污染生产。
    monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(Path(tmp_state) / "workflow_runs"))

    yield tmp_state


@pytest.fixture(autouse=True)
def _production_dir_write_guard(request):
    """写保护 — 测试若试图写真实 ~/.xiaolei 直接失败（hermes kanban guard 平替）。

    用 deny-list 判断：任何 open(w)/mkdir 到 resolve 后等于
    _PRE_SANDBOX_XIAOLEI 的路径 → 报错并指出该测试在污染生产目录。
    """
    real_root = Path(_PRE_SANDBOX_XIAOLEI)
    if not real_root.is_dir():
        yield
        return
    real_root_resolved = real_root.resolve()

    # 检测点：tests 显式调用 helper 或直接 open。这里 guard 最常见的写路径——
    # 通过 os.walk 拦截过于侵入，改为对 builtins.open 以写模式开生产路径时报错
    import builtins
    _orig_open = builtins.open
    in_test = True

    def _guarded_open(file, mode="r", *args, **kwargs):
        if not (in_test and isinstance(file, (str, Path))):
            return _orig_open(file, mode, *args, **kwargs)
        try:
            f = Path(file)
            if any(m in mode for m in ("w", "a", "x")) and f.is_absolute():
                resolved = f.expanduser().resolve()
                if resolved == real_root_resolved or real_root_resolved in resolved.parents:
                    raise AssertionError(
                        f"测试试图写入生产目录: {resolved}\n"
                        f"测试必须通过 tmp_path / _hermetic_environment 的临时目录写。"
                    )
        except (OSError, ValueError):
            pass
        return _orig_open(file, mode, *args, **kwargs)

    builtins.open = _guarded_open
    yield
    builtins.open = _orig_open


@pytest.fixture(autouse=True)
def _reset_shell_cmd_dedup():
    """execute_shell 模块级去重计数器 _cmd_count 每测试隔离 (测试顺序无关).

    tool_registry._handle_execute_shell 挂模块属性 _cmd_count 累积重复命令计数,
    语义意图键把所有 echo 归一为一个键 ("echo:"), 多个测试文件顺序跑会跨测试
    累积到阈值误拦 (如 test_local_mode 的 echo hello 撞上 [重复命令] 拿不到 stdout)。
    handler 内用 hasattr 惰性初始化, 每测试前删掉即可; 测试内的累积仍然生效。
    """
    import core.multi_agent_v2.tools.tool_registry as _tr
    if hasattr(_tr._handle_execute_shell, "_cmd_count"):
        delattr(_tr._handle_execute_shell, "_cmd_count")
    # P3 (2026-10-20): 大输出回放缓存也是模块级 — 同一命令+大输出的组合跨测试会串味,
    # 每测试前后都清空 (与 _cmd_count 同口径, 测试顺序无关)。
    _tr._SHELL_REPLAY.clear()
    yield
    _tr._SHELL_REPLAY.clear()


@pytest.fixture(autouse=True)
def _isolate_patch_dir():
    """补丁目录不需要额外隔离 —— 记一笔, 免得后人再补一个夹具。

    2026-10-19: 补丁落点已归到用户态 `core.patches.patch_dir()` =
    `state_dir()/patches`, 而 `_hermetic_environment` 每测试把 `XIAOLEI_STATE_DIR`
    指到临时目录 → 补丁天然落 tmp, 不会再污染仓库。
    （本轮之前它按 CWD 写 `artifacts/patches/`, 每跑一次全量测试就往仓库堆几百个,
    实测 509 个。守卫见 `tests/regress/test_regress_patch_dir_no_repo_pollution.py`。）
    """
    yield


@pytest.fixture(autouse=True)
def _reset_fetch_url_dedup():
    """fetch_url 模块级 per-session LRU 去重注册表 _fetch_url_dedup 每测试隔离.

    tool_registry._fetch_url_dedup 是模块级全局 OrderedDict (C9 执行层去重,
    生产里本就该进程内持久 — 同 URL 不重抓). 但 pytest 同进程顺序跑多个测试文件
    会跨测试累积: 前面的测试注册过 https://api.github.com/... 后, 后面同 URL+同
    session 的测试拿到 "[已去重] ... 直接复用前次结果" 占位串而非真实投影/截断
    输出 (test_regress_fetch_url_json_projection / hot_search / e2e_github 的
    fields_and_per_page / capped_at_300 因此单独绿、batch 红)。
    每测试前原地 clear (不重绑, _fetch_url_dedup_check 按模块全局查找), 测试内
    同 URL 第 2 次仍命中去重 — 跨测试隔离, 测试内累积保留。
    """
    import core.multi_agent_v2.tools.tool_registry as _tr
    _tr._fetch_url_dedup.clear()
    yield


@pytest.fixture(autouse=True)
def _reset_read_file_dedup():
    """_handle_read_file 模块级会话分桶去重计数器每测试隔离 (测试顺序无关).

    tool_registry._handle_read_file 挂模块属性 _read_count/_unique_files
    (缺陷2 会话分桶: key=<_session_id>|<resolved path>, 生产里跨轮累计是
    故意语义 — 阻断 agent 跨轮重查循环), 但 pytest 同进程顺序跑多个测试
    文件会跨测试累积: 前面测试读过的同路径, 后面的测试第 2 次起会命中
    "[已读]" 标记 (注: 2026-10-19 收据陷阱修复后, 重复读会**同时**返回真实
    全文, 但标记会污染断言, 故仍需按测试隔离)。每测试前原地 clear (不重绑, handler 按属性查
    模块全局, 同 _reset_fetch_url_dedup / _reset_shell_cmd_dedup 模式);
    测试内的跨次调用累积仍生效。
    2026-10-17: 顺带隔离 _read_fingerprints (占位按内容失效的指纹表)。
    """
    import core.multi_agent_v2.tools.tool_registry as _tr
    _h = _tr._handle_read_file
    if hasattr(_h, "_read_count"):
        _h._read_count.clear()
        _h._unique_files.clear()
        if hasattr(_h, "_read_fingerprints"):
            _h._read_fingerprints.clear()
    yield


@pytest.fixture(autouse=True)
def _neutralize_webbrowser(monkeypatch):
    """中和 webbrowser — 测试想开浏览器只记录不真开（hermes 同款）"""
    import webbrowser as _wb
    opened = []

    def _record(url=None, *_a, **_kw):
        opened.append(url)
        return True

    for name in ("open", "open_new", "open_new_tab"):
        monkeypatch.setattr(_wb, name, _record, raising=False)
    monkeypatch.setattr(_wb, "get", lambda *_a, **_kw: _record, raising=False)
    return opened


@pytest.fixture(autouse=True)
def _no_network_outside_marker(monkeypatch, request):
    """非 real_network / real_llm 标记的测试禁止真实外网请求。

    两层拦截，防静默外呼（挂起测试的第二大根源）：
      1. socket.getaddrinfo / gethostbyname — 外网主机名 DNS 解析直接 raise
         （DNS 黑洞在 connect 之前挂死线程，只拦 connect 挡不住：
         2026-10-12 test_regress_subagent_parent_state_isolation 在 .venv
         下 DDG get_vqd→_get_url 卡 DNS 至 300s file_timeout 超时）。
      2. socket.socket.connect — 非 localhost 地址直接 raise。
    数字 IP 字面量不发起真实 DNS，getaddrinfo 层放行（connect 层仍会拦）。
    real_network 与 real_llm 标记的测试豁免。
    （real_llm 测试需要直连 LLM API，否则连接全被拦 → 熔断标记不可用。）
    守卫: tests/regress/test_regress_network_guard_dns_blocking.py
    """
    if request.node.get_closest_marker("real_network") is not None:
        yield
        return
    if request.node.get_closest_marker("real_llm") is not None:
        yield
        return
    import ipaddress as _ipaddress
    import socket as _socket

    _orig_connect = _socket.socket.connect
    _orig_getaddrinfo = _socket.getaddrinfo
    _orig_gethostbyname = _socket.gethostbyname
    _blocked = []

    _LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")

    def _is_local_or_numeric(host) -> bool:
        """None/'' 是 bind 通配符；localhost 与数字 IP 不发起真实 DNS。"""
        if host is None or host == "":
            return True
        if isinstance(host, (bytes, bytearray)):
            try:
                host = host.decode("ascii", "ignore")
            except Exception:
                return False
        if not isinstance(host, str):
            return False
        if host in _LOCAL_HOSTS:
            return True
        try:
            _ipaddress.ip_address(host)
            return True
        except ValueError:
            return False

    def _raise_dns_blocked(host):
        _blocked.append(str(host))
        raise AssertionError(
            f"测试试图 DNS 解析外网主机: {host}。\n"
            f"如需真实网络，加 @pytest.mark.real_network 标记；"
            f"否则请 mock（AsyncMock/MagicMock patch requests/httpx）。\n"
            f"被拦截的解析: {_blocked[:3]}"
        )

    def _guarded_getaddrinfo(host, *args, **kwargs):
        if not _is_local_or_numeric(host):
            _raise_dns_blocked(host)
        return _orig_getaddrinfo(host, *args, **kwargs)

    def _guarded_gethostbyname(host):
        if not _is_local_or_numeric(host):
            _raise_dns_blocked(host)
        return _orig_gethostbyname(host)

    def _guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) else str(address)
        # localhost / 内网回环豁免
        if isinstance(host, str) and host in _LOCAL_HOSTS:
            return _orig_connect(self, address)
        _blocked.append(host)
        raise AssertionError(
            f"测试试图访问外网: {host}。\n"
            f"如需真实网络，加 @pytest.mark.real_network 标记；"
            f"否则请 mock（AsyncMock/MagicMock patch requests/httpx）。\n"
            f"被拦截的连接: {_blocked[:3]}"
        )

    monkeypatch.setattr(_socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(_socket, "getaddrinfo", _guarded_getaddrinfo)
    monkeypatch.setattr(_socket, "gethostbyname", _guarded_gethostbyname)

    # 第三层: DDGS 6.x 的 HTTP client 是 pyreqwest_impersonate (Rust C 扩展),
    # 完全绕过 Python socket monkeypatch — DNS 污染/IP 黑洞时在 Rust 层
    # 无限挂死 (2026-10-12 parent_state_isolation 300s 超时根因)。
    # 封 _get_url 单一咽喉点: raise 后 search_engine_factory 的
    # except Exception 吞掉返回 [], 测试秒过。
    try:
        from duckduckgo_search import DDGS as _DDGS

        def _guarded_ddgs_get_url(self, *args, **kwargs):
            raise AssertionError(
                "测试试图通过 duckduckgo_search 发起真实外网请求。\n"
                "如需真实网络，加 @pytest.mark.real_network 标记；"
                "否则请 mock（patch DDGS.text / search_engine_factory）。"
            )

        monkeypatch.setattr(_DDGS, "_get_url", _guarded_ddgs_get_url)
    except ImportError:
        pass  # 未装 duckduckgo_search 的环境无此攻击面
    yield


def pytest_configure(config):
    """注册项目自定义 marker（必须在配置期，与 pyproject 联动）"""
    for marker, desc in [
        ("real_llm", "会调真实 LLM API — 默认 skip，XIAOLEI_REAL_LLM=1 才跑"),
        ("real_network", "会访问真实外网 — 默认 skip，XIAOLEI_REAL_NETWORK=1 才跑"),
        ("slow", "超过 30s 的测试 — 默认跳过"),
        ("unit", "纯单元测试（默认都跑）"),
    ]:
        config.addinivalue_line("markers", f"{marker}: {desc}")


def pytest_collection_modifyitems(config, items):
    """收集期分层 — 未显式标记的 real_llm/real_network 测试自动 skip。
    环境变量 XIAOLEI_REAL_LLM=1 / XIAOLEI_REAL_NETWORK=1 显式解锁。"""
    want_real_llm = os.environ.get("XIAOLEI_REAL_LLM", "") == "1"
    want_real_network = os.environ.get("XIAOLEI_REAL_NETWORK", "") == "1"
    for item in items:
        if item.get_closest_marker("real_llm") and not want_real_llm:
            item.add_marker(pytest.mark.skip(reason="real_llm 测试需要 XIAOLEI_REAL_LLM=1"))
        if item.get_closest_marker("real_network") and not want_real_network:
            item.add_marker(pytest.mark.skip(reason="real_network 测试需要 XIAOLEI_REAL_NETWORK=1"))

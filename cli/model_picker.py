"""模型选择弹窗 — 直接搬 hermes-agent auth_model_picker.py"""
import asyncio
import json
import sys
from pathlib import Path
from typing import List, Optional, Tuple

from cli.colors import _console, print_error, print_success, print_warning, print_info
from cli.curses_ui import curses_radiolist

APP_CONFIG_PATH = Path(__file__).parent.parent / "config" / "app_config.json"
_ORIGINAL_APP_CONFIG_PATH = APP_CONFIG_PATH


def _read_app_config() -> dict:
    """读配置：默认走 core.project_config 单一来源（全局+项目覆盖）。

    APP_CONFIG_PATH 是公开可覆盖点（测试/嵌入方会 monkeypatch 它）→ 被显式
    改过时就直接读它，保持既有守卫语义；写操作也仍用 APP_CONFIG_PATH 写回全局，
    绝不把项目覆盖污染进全局配置。
    """
    if APP_CONFIG_PATH != _ORIGINAL_APP_CONFIG_PATH:
        try:
            return json.loads(APP_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    from core.project_config import load_app_config
    return load_app_config()


def _provider_sourced_models() -> List[str]:
    """可用档案驱动的模型清单 — 与 pp.route 同源, 防弹窗列表和路由脱节。

    根因 (2026-10-03): 旧逻辑只读 app_config.supported_models (静态列表),
    Ollama/本地 provider 的 qwen/* 模型只有手动写进 config 才出现; 切了之后
    pp.route 靠 model_keyword 命中档案, 弹窗却提供不了该选项 → "切换模型不行"。
    现在: 直接列可用档案的 default_model + fallback_models (去重保序),
    弹窗里出现的每个模型都保证 pp.route 能路由到。
    """
    models: List[str] = []
    try:
        from core.engine.provider_registry import available_profiles
        for p in available_profiles():
            for m in ((p.default_model_effective() or "",) + p.fallback_models):
                m = (m or "").strip()
                if m and m not in models:
                    models.append(m)
    except Exception:
        pass
    return models


def _infer_provider(model: str) -> str:
    """模型名 → provider (档案名), 从 pp.route 推断, 不盲信 config。

    旧 bug: 弹窗把 config 里的 provider (如 deepseek) 原样传给 save_selection,
    但 qwen/* 属于 local 档案 — 持久化的 provider 对不上, 下次启动 route 走偏。
    切模型时按 route 命中档案名回填 provider; 命中失败退回 config 原 provider。
    """
    try:
        from core.engine import provider_profiles as pp
        _r = pp.route(model)
        if _r:
            return _r.name
    except Exception:
        pass
    return ""


def _load_models() -> Tuple[List[str], str, str]:
    # 权威来源 = 可用档案驱动的模型清单 (与 pp.route 同源);
    # config 静态列表作补充 (用户自定义模型), 去重合并。
    # 动态桥接 models/ 数据档案：用户在运行期新增 models/*.json 后，
    # 无需重启 CLI 即可在 /model 与 Ctrl O 模型面板中看到新模型。
    # 重复注册会被 provider_registry 拒绝并跳过，安全可多次调用。
    try:
        from core.engine.model_data_registry import bridge_model_data_providers
        bridge_model_data_providers()
    except Exception:
        pass
    models = _provider_sourced_models()
    config = None
    try:
        # 2026-12-20: 读口统一走 core.project_config（全局 + 项目覆盖）。
        # 写操作仍用 APP_CONFIG_PATH 写回全局，不把项目覆盖污染进全局配置。
        config = _read_app_config()
        llm = config.get("llm", {}) if config else {}
        for m in llm.get("supported_models", []):
            if m and m not in models:
                models.append(m)
        current = llm.get("default_model", "")
        provider = llm.get("provider", "")
    except Exception:
        current, provider = "", ""
        config = None
    # 补充 config llm.providers 里声明的各提供商模型 (如 deepseek-coder、
    # deepseek-v4-flash)。即使提供商未配 API Key，模型名也应出现在选项里，
    # 并由 build_model_groups 的 _prov 归属到对应提供商组，不被统称为"其他"。
    try:
        if config:
            providers = config.get("llm", {}).get("providers", {})
            for prov_info in providers.values():
                for m in prov_info.get("models", []):
                    m = (m or "").strip()
                    if m and m not in models:
                        models.append(m)
    except Exception:
        pass
    # 用户级选择 (model_store) 是权威来源 — 与 llm_backend._resolve_default_model 同序:
    # 有持久化选择时, "当前模型" 显示选择值 (app_config 只是回退展示源)。
    try:
        from core.engine.model_store import load_selection
        _sel, _prov = load_selection()
        if _sel:
            current, provider = _sel, _prov
    except Exception:
        pass
    return models, current, provider


def _show_model_picker_sync() -> Optional[str]:
    """同步执行模型选择弹框

    末尾提供 "添加提供商" 入口 (对齐 OpenCode 的 Connect provider, 走数据通道):
    选中 → 调 cli.provider_add.generate_provider_model_data 生成 models/*.json 数据文件,
    重启后 provider_registry 自动 bridge, /model 里即可见新提供商模型。
    """
    models, current, _ = _load_models()
    if not models:
        print_error("未找到可用模型")
        return None

    # 当前模型排第一
    ordered = [current] + [m for m in models if m != current] if current in models else list(models)

    # 末尾追加 "添加提供商" 哨兵选项
    _ADD_PROVIDER = "__add_provider__"
    entries = list(ordered) + [_ADD_PROVIDER]

    # TTY 环境使用 curses 弹框
    if sys.stdin.isatty() and sys.stdout.isatty():
        try:
            labels = [e for e in entries if e != _ADD_PROVIDER] + ["＋ 添加提供商 (数据通道 models/*.json)"]
            idx = curses_radiolist(
                "🔄 选择模型",
                labels,
                selected=ordered.index(current) if current in ordered else 0,
                cancel_returns=-1,
            )
            if idx < 0:
                return None
            if idx == len(ordered):  # 选中"添加提供商"
                _launch_add_provider()
                return None
            return ordered[idx]
        except Exception as e:
            print_warning(f"curses 弹框失败: {e}")

    # 非 TTY 环境使用 Rich 面板
    _console.print("\n🔄 模型切换器\n")
    for i, m in enumerate(ordered, 1):
        marker = "⭐" if m == current else "  "
        _console.print(f"  {marker} {i}. {m}")
    _console.print(f"  ＋ {len(ordered)+1}. 添加提供商 (数据通道 models/*.json)")
    _console.print()

    try:
        choice = input("  输入编号选择: ").strip()
        if choice.isdigit():
            idx = int(choice) - 1
            if idx == len(ordered):
                _launch_add_provider()
                return None
            if 0 <= idx < len(ordered):
                return ordered[idx]
        return None
    except (EOFError, KeyboardInterrupt):
        return None


def _fetch_available_models(base_url: str, models_url: str, env_key: str,
                            api_key_val: str) -> List[str]:
    """调用 /models 端点自动发现可用模型列表。失败返回空列表。"""
    try:
        from core.engine.provider_base import ProviderProfile
        tmp = ProviderProfile(
            name="_tmp_fetch",
            base_url=base_url,
            models_url=models_url,
            env_vars=tuple([env_key]),
            supports_health_check=True,
        )
        models = tmp.fetch_models(api_key=api_key_val, timeout=8.0)
        return models or []
    except Exception:
        return []


def _launch_add_provider() -> None:
    """模型选择器 → 添加提供商 (数据通道, 纯 JSON, 无需写 Python)。

    写 ~/.xiaolei/plugins/models/<name>.json, 重启 boot_plugin_layer 自动并入
    provider_registry; /model 里即可见。对齐 OpenCode "Connect provider ctrl+a"。

    新增：用户输入 base_url + API Key 后，自动调用 /models 端点发现可用模型，
    让用户从发现列表中选默认模型，无需手猜模型名。
    """
    from cli.colors import print_info, print_success, print_warning, print_error
    from cli.provider_add import generate_provider_model_data
    import os

    print_info("\n＋ 添加提供商 (数据通道: 生成 models/<name>.json, 重启后生效, 无需写 Python)")
    try:
        name = input("  提供商名 (如 qwen/ollama): ").strip()
        if not name:
            print_warning("已取消")
            return
        base_url = input(f"  base_url (回车跳过): ").strip()
        env_key = input("  API key env 变量名 (逗号可多个, 回车默认 MY_API_KEY): ").strip() or "MY_API_KEY"
        models_url = input(f"  /models 端点地址 (回车跳过, 默认 base_url + /models): ").strip()

        # 获取实际 API Key 值（优先环境变量中已有的，否则询问用户）
        api_key_val = os.getenv(env_key, "").strip()
        if not api_key_val:
            print_info("  环境变量中未找到该 API Key，用于自动发现模型：")
            api_key_val = input(f"  API Key 实际值 (回车跳过发现模型): ").strip()

        # 自动发现可用模型
        discovered_models: List[str] = []
        if api_key_val and (base_url or models_url):
            print_info("  正在从 /models 端点发现可用模型...")
            discovered_models = _fetch_available_models(
                base_url, models_url, env_key, api_key_val)
            if discovered_models:
                print_success(f"  发现 {len(discovered_models)} 个可用模型:")
                for i, m in enumerate(discovered_models, 1):
                    print_info(f"    {i}. {m}")
                print_info("  输入编号选择默认模型，或回车手动输入模型名：")
                sel = input("  选择: ").strip()
                if sel.isdigit() and 1 <= int(sel) <= len(discovered_models):
                    default_model = discovered_models[int(sel) - 1]
                else:
                    default_model = input("  默认模型 (手动输入): ").strip()
            else:
                print_warning("  未发现可用模型 (可能端点不可达或 Key 无效)，将手动输入。")
                default_model = input("  默认模型 (回车跳过): ").strip()
        else:
            default_model = input("  默认模型 (回车跳过): ").strip()

        fallback = input("  备选模型 fallback_models (逗号分隔, 回车跳过): ").strip()
        keyword = input("  路由关键字 model_keyword (回车跳过): ").strip()
        passthrough = input("  透传网关 model_passthrough? y/N (聚合平台如 OpenRouter): ").strip().lower() in ("y", "yes", "1")
        winraw = input("  模型窗口 context_windows (model:窗口, 逗号分隔, 可留空): ").strip()

        context_windows = None
        if winraw.strip():
            context_windows = {}
            for pair in winraw.split(","):
                if ":" in pair:
                    m, w = pair.split(":", 1)
                    try:
                        context_windows[m.strip()] = int(w.strip())
                    except ValueError:
                        continue

        out = generate_provider_model_data(
            name, base_url=base_url, env_vars=env_key,
            default_model=default_model, fallback_models=fallback,
            model_keyword=keyword, model_passthrough=passthrough,
            context_windows=context_windows,
            models_url=models_url,
        )
        print_success(out["message"])
        if api_key_val:
            print_info(
                f"  后续请设置凭据: /config set {env_key.split(',')[0]} <你的key>，\n"
                f"  然后重启 agent 即可在 /model 中看到新提供商。"
            )
    except (EOFError, KeyboardInterrupt):
        print_warning("已取消")


def get_model_info() -> dict:
    """当前 provider / 模型列表 / 当前模型 — 供 /model --info 展示"""
    models, current, provider = _load_models()
    return {"provider": provider or "未知", "models": models, "current": current}


async def show_model_picker() -> Optional[str]:
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _show_model_picker_sync)


async def async_model_switch(model_name: str) -> bool:
    models, current, provider = _load_models()
    target = next((m for m in models if model_name.lower() in m.lower()), None) or (model_name if model_name in models else None)
    if not target:
        print_error(f"未找到模型: {model_name}")
        print_info(f"可用: {', '.join(models)}")
        return False

    _console.print(f"\n✓ 切换模型\n  从: {current or '未知'} → 到: {target}\n")
    from cli.pt_app import pt_confirm
    if await pt_confirm("确认?") is not True:
        print_warning("取消")
        return False

    try:
        # 2026-10-03: 先试热切换 (router.switch_model), 通过才持久化。
        # 旧顺序"先落盘后切换": switch_model 返回 False (如 local/Ollama 不可用,
        # 目标档案未注册, 切换会静默降级到 Agnes) 时已留下脏配置 + 弹窗谎报
        # "已切换", 用户以为切了本地实际还打 Agnes 被 429。
        # 现在: switch_model 拒绝 → 不持久化, 明确报错, 配置保持原状。
        try:
            from core.engine.llm_backend import get_llm_router
            _switched = bool(get_llm_router().switch_model(target))
        except Exception:
            _switched = False
        if not _switched:
            print_error(
                f"切换失败: {target} 无法路由 (目标提供商不可用或未注册)。"
                f"\n  若目标是本地 Ollama/LM Studio: 请启动 ollama serve 并确认已 pull qwen 模型。"
                f"\n  配置与持久化均未改动, 当前模型保持: {current or '未知'}")
            return False
        # 路由通过 → 持久化 (provider 从 pp.route 推断, 不盲信 config)
        from core.engine.model_store import save_selection
        save_selection(target, _infer_provider(target) or provider)
        config = json.load(open(APP_CONFIG_PATH))
        config["llm"]["default_model"] = target
        with open(APP_CONFIG_PATH, "w") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        print_success(f"已切换为: {target} (本次会话即时生效 + 已持久化)")
        # 选中即预热: 本地档案 (bonsai) 的 ensure_ready 会阻塞拉起 27B fork,
        # 放后台线程不阻塞切换流程; API 档案的 ensure_ready 是 no-op 秒回
        try:
            from core.engine.provider_registry import route as _pp_route
            _rp = _pp_route(target)
            if _rp is not None:
                import threading as _th
                _th.Thread(target=_rp.ensure_ready, daemon=True, name="model-preload").start()
        except Exception as _e:
            print_warning(f"模型预热失败 (不影响切换结果): {_e}")
        return True
    except Exception as e:
        print_error(f"保存失败: {e}")
        return False

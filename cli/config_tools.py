"""配置管理工具模块"""

from core.engine import provider_profiles as pp
from core.engine.dotenv_loader import save_env_value, user_env_path, get_env_value_prefer_dotenv


def _mask(value: str) -> str:
    """凭据脱敏显示 (与 check_env 同款: 前 8 位 + …, 短值 <8)"""
    if len(value) > 8:
        return value[:8] + "..."
    return "<8>"


class ConfigTools:
    @staticmethod
    async def show_config():
        """显示当前配置"""
        print("\n⚙️ 当前配置:")
        print(f"  凭据文件: {user_env_path()}")
        for prof in pp.all_profiles():
            key_var = prof.env_vars[0] if prof.env_vars else None
            if not key_var:
                continue
            val = get_env_value_prefer_dotenv(key_var)
            shown = _mask(val) if val else "(未设置)"
            print(f"  {key_var} = {shown}")

    @staticmethod
    async def set_config(key, value):
        """设置配置项 — 落到用户级凭据文件 (~/.xiaolei/.env), 不打印明文

        2026-11-20: 写完立即灌 os.environ (save_env_value 只写文件不灌进程 env),
        否则 env 门控插件 (github_mcp 等) /plugin reload 时 register() 读不到新值。
        """
        import os as _os
        try:
            path = save_env_value(key, value)
            _os.environ[key] = value  # 当场灌进程 env, /plugin reload 立即可见
        except ValueError as e:
            print(f"\n❌ {e}")
            return
        print(f"\n✅ 已写入 {path.name} ({path.parent}) 并灌入当前进程: {key} = {_mask(value)}")
        print(f"   提示: env 门控插件 (github_mcp 等) 执行 /plugin reload 后生效; "
              f"provider 新 key 下次启动生效")

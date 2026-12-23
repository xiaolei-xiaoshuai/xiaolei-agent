"""凭据 dotenv 加载层 — 对标 Hermes load_hermes_dotenv 的优先级语义

加载序 (O4, 2026-09-20):
  1. ~/.xiaolei/.env       override=True  — 用户级凭据, 压过陈旧 shell 导出
  2. ~/.xiaolei/.op.env    override=False — 外部 secret 引导 (不覆盖 1)
  3. 项目根 .env           override=False — 仅补缺 (用户级存在时)
  provider 档案 (provider_profiles) 读 os.getenv, 由本模块启动时灌入,
  语义与 Hermes get_env_value_prefer_dotenv 对齐: 文件值 > 进程继承值。

save_env_value(): upsert 到 ~/.xiaolei/.env (Hermes save_env_value 同款):
  - 匹配已有 KEY= 与 export KEY= 行, 替换不追加第二行
  - 值含 shell 特殊字符自动单引号; 换行符剥离
  - 目录/文件权限 0700/0600

家目录解析: XIAOLEI_STATE_DIR env 可覆盖 (测试 hermetic 用), 默认 ~/.xiaolei。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - dotenv 是硬依赖, 此处只防 import 边
    def load_dotenv(path=None, **kw):  # type: ignore[no-redef]
        return False


def _state_dir() -> Path:
    """家目录单一来源: XIAOLEI_STATE_DIR 覆盖 > ~/.xiaolei"""
    return Path(os.environ.get("XIAOLEI_STATE_DIR") or
                os.path.expanduser("~/.xiaolei"))


def user_env_path() -> Path:
    return _state_dir() / ".env"


def load_credential_env(project_env: str | os.PathLike | None = None) -> list[Path]:
    """按序加载凭据 dotenv, 返回实际加载的文件列表。

    - 用户级 .env 存在 → override=True (压过继承 shell 变量)
    - .op.env 存在 → override=False (引导外部 secret token, 不盖 .env)
    - 项目 .env → override 取决于用户级是否加载 (仅补缺语义)
    """
    loaded: list[Path] = []
    user_env = user_env_path()

    if user_env.is_file():
        if load_dotenv(user_env, override=True):
            loaded.append(user_env)
    op_env = _state_dir() / ".op.env"
    if op_env.is_file() and not os.environ.get("OP_SERVICE_ACCOUNT_TOKEN"):
        if load_dotenv(op_env, override=False):
            loaded.append(op_env)
    if project_env and Path(project_env).is_file():
        if load_dotenv(project_env, override=not loaded):
            loaded.append(Path(project_env))
    return loaded


_QUOTE_RE = re.compile(r"""[\\'"`\$\n]|^\s|\s$""")


def _quote_env_value(value: str) -> str:
    """shell 安全序列化 (Hermes 同款: 特殊字符 → 单引号包裹)"""
    if not _QUOTE_RE.search(value):
        return value
    escaped = value.replace("'", "'\\''")
    return f"'{escaped}'"


_KEY_LINE_RE = re.compile(
    r"^\s*(?:export\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=")


def _read_env_lines(env_path: Path) -> list[str]:
    if not env_path.is_file():
        return []
    try:
        text = env_path.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    return text.splitlines(keepends=True)


def _write_env_lines(env_path: Path, lines: list[str], *, preserve_mode: bool) -> None:
    existed = env_path.exists()
    if not existed:
        env_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(env_path.parent, 0o700)
        except OSError:  # pragma: no cover - Windows
            pass
    env_path.write_text("".join(lines), encoding="utf-8")
    if not existed or not preserve_mode:
        try:
            os.chmod(env_path, 0o600)
        except OSError:  # pragma: no cover - Windows
            pass


def save_env_value(key: str, value: str) -> Path:
    """upsert KEY 到 ~/.xiaolei/.env, 返回文件路径 (Hermes save_env_value 语义)。

    - 值已存: 替换原行 (含 `export KEY=` 形态), 不追加第二行
    - 值未存: 追加行尾 (保证换行)
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key or ""):
        raise ValueError(f"非法 env 变量名: {key!r}")
    value = (value or "").replace("\n", "").replace("\r", "")
    env_path = user_env_path()

    lines = _read_env_lines(env_path)
    serialized = _quote_env_value(value)
    idx = next(
        (i for i, line in enumerate(lines)
         if _KEY_LINE_RE.match(line)
         and _KEY_LINE_RE.match(line).group("key") == key),
        None)
    if idx is not None:
        lines[idx] = f"{key}={serialized}\n"
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(f"{key}={serialized}\n")

    _write_env_lines(env_path, lines, preserve_mode=env_path.exists())
    return env_path


def get_env_value_prefer_dotenv(key: str) -> str:
    """Hermes 同款: 用户 .env 文件值 > 进程 os.environ。

    防"shell 里 export 的旧 key 盖住 .env 里刚换的新 key"。
    仅解析 KEY= 行 (不执行 shell), 值按 dotenv 语法去引号。
    """
    env_path = user_env_path()
    for line in _read_env_lines(env_path):
        m = _KEY_LINE_RE.match(line)
        if not m or m.group("key") != key:
            continue
        raw = line[m.end():].strip()
        if raw[:1] in "'\"" and raw.endswith(raw[:1]) and len(raw) >= 2:
            raw = raw[1:-1]
        if raw:
            return raw
    return os.environ.get(key, "")

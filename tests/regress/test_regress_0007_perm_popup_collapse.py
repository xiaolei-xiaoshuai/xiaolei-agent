"""回归守卫: C7 权限弹窗 preview 折叠 — 弹窗不再 dump 全量 diff/command

根因: build_preview 为 write_file 生成完整 unified diff (可达数 KB),
_permission_ask_cb 直接把全量 pv 传给 confirm_permission → 弹窗刷屏。
修法: CLI 侧 _collapse_preview 将 diff 折叠成 "+N/-M 行 (path)" 摘要;
command 折叠到前 80 字符; url 原文; 其它截断到 200 字符。core 保持 UI-free。

2026-11-10 语义迁移 (对齐 OpenCode 权限弹窗的 diff 呈现): diff 折叠从
「只有摘要一行」变为「摘要行 + 有界正文 (≤10 行) + 截断标记」——C7 的
全量 dump 防线不变 (正文有界, 30 行 diff 仍不带出第 11 行之后), 但用户
签前能看见真实增删行 (着色在 popups._style_diff_line, 另见
test_regress_perm_popup_diff_render.py)。原 test_collapse_diff_shows_line_counts
「不 dump 任何行内容」的断言随语义换防, 已迁移为「摘要行 + 有界正文」。

守卫策略 (静态, 无 TTY 依赖):
  ① cli/enhanced_cli 源码中存在 _collapse_preview 函数
  ② _permission_ask_cb 调用 _collapse_preview (而非直传 pv)
  ③ 导入 _collapse_preview 直接验证行为 (diff / command / url / None 四支)
"""
import inspect
import re


def test_collapse_preview_function_exists():
    """_collapse_preview 应在 enhanced_cli 源码中定义"""
    import cli.enhanced_cli as ec
    src = inspect.getsource(ec._import_core_services)
    assert "_collapse_preview" in src, \
        "_import_core_services 应定义 _collapse_preview 折叠函数"


def test_permission_ask_cb_calls_collapse():
    """_permission_ask_cb 应调 _collapse_preview(pv) 而非直传 pv"""
    import cli.enhanced_cli as ec
    src = inspect.getsource(ec._import_core_services)
    # pv = _collapse_preview(...) 应在 _permission_ask_cb 内
    assert re.search(r"pv\s*=\s*_collapse_preview\(", src), \
        "_permission_ask_cb 应对 pv 调 _collapse_preview 折叠"


def _get_collapse():
    """获取 _collapse_preview 函数对象 (定义在 _import_core_services 内部)"""
    import textwrap
    import cli.enhanced_cli as ec
    src = inspect.getsource(ec._import_core_services)
    m = re.search(
        r"    def _collapse_preview\(pv\).*?(?=\n    def |\n    if CLARIFICATION)",
        src, re.DOTALL)
    assert m, "源码中找不到 _collapse_preview 定义"
    block = textwrap.dedent(m.group(0))
    ns: dict = {}
    exec(block, ns)
    return ns["_collapse_preview"]


def test_collapse_diff_shows_line_counts():
    """diff preview → 第一行 "+N/-M 行" 摘要 + 有界正文 (2026-11-10 迁移:
    旧语义"不 dump 任何行内容"换防为"正文有界" — 小 diff 保留全部行内容,
    让用户签前看见真实增删, 但 30 行 diff 仍不带出第 11 行之后, 见下例)"""
    cp = _get_collapse()
    diff_text = "\n".join([
        "--- a/main.py",
        "+++ b/main.py",
        "@@ -1,3 +1,3 @@",
        " def foo():",
        "-    return 1",
        "+    return 2",
        "+    return 3",
        " def bar():",
    ])
    out = cp({"kind": "diff", "text": diff_text})
    assert out is not None, "diff preview 应折叠返回非 None"
    lines = out["text"].splitlines()
    assert "+2/-1" in lines[0], f"首行应为 +N/-M 行统计, 实际: {lines[0]!r}"
    # 小 diff (7 行 ≤ body_max=10): 正文原样保留, 签前能看见真实增删行
    assert "return 1" in out["text"], "小 diff 的有界正文应保留行内容"
    assert not out["text"].rstrip().endswith("行)"), "未超上限不应有截断标记"


def test_collapse_diff_body_bounded_no_full_dump():
    """C7 刷屏防线 (迁移后不变): 30 行 diff → 摘要行 + 前 10 行正文 + 截断标记,
    第 11 行之后绝不带出 (旧语义: 全量都不带出; 新语义: 有界 10 行)"""
    cp = _get_collapse()
    lines = ["--- a/big.py", "+++ b/big.py", "@@ -1,30 +1,30 @@"]
    for i in range(30):
        lines.append(f"+added_line_{i}")
    out = cp({"kind": "diff", "text": "\n".join(lines)})
    got = out["text"].splitlines()
    assert "+30/-0" in got[0], f"首行摘要应含 +30/-0 统计, 实际: {got[0]!r}"
    # 正文 10 行里含 3 行 diff 头 (---/+++/@@), 故实际保留到 added_line_6
    assert "added_line_6" in out["text"], "有界正文应保留到第 10 行 (added_line_6)"
    assert "added_line_7" not in out["text"], "第 11 行之后必须被截断"
    assert any("另有" in ln and "行)" in ln for ln in got), \
        f"超上限应有截断标记, 实际: {got!r}"
    assert len(got) <= 12, f"合计不应超 popups.PREVIEW_MAX_LINES=12, 实际 {len(got)} 行"


def test_collapse_command_truncated():
    """command preview → 折叠到前 80 字符"""
    cp = _get_collapse()
    long_cmd = "echo " + "x" * 200
    out = cp({"kind": "command", "text": long_cmd})
    assert out is not None
    assert len(out["text"]) <= 82, f"command 折叠后应 ≤82 字符, 实际 {len(out['text'])}"
    assert out["text"].endswith("…"), "超长 command 应有截断标记"


def test_collapse_url_kept():
    """url preview → 原文保留"""
    cp = _get_collapse()
    out = cp({"kind": "url", "text": "https://example.com/very/long/path?x=1"})
    assert out is not None
    assert "https://example.com" in out["text"], "url 原文应保留"


def test_collapse_none_passthrough():
    """None preview → 直接返回 None (不折叠)"""
    cp = _get_collapse()
    assert cp(None) is None, "None preview 应原样返回"


def test_collapse_plain_string():
    """纯字符串 preview (非 dict) → 折叠到 200 字符"""
    cp = _get_collapse()
    out = cp("A" * 500)
    assert out is not None
    assert isinstance(out, dict), "字符串 preview 应转成 dict"
    assert len(out["text"]) <= 202, "纯文本折叠后应 ≤202 字符"

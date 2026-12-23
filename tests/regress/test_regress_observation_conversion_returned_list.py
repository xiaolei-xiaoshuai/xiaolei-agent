"""回归: _apply_vision_parts 的 observation→tool 转换结果必须随返回值送达 (断尾回归)。

根因 (2026-12-16 10:56 真机 cli.py agnes 实跑抓现): Agnes/Agnes New 网关 400
"unknown variant `observation`"。链路: 7dd090c5 (checkpoint 线「重新应用断点续跑
更改到 react_core.py」, 经 9a041a00 合入 main) 把 _apply_vision_parts 重写为
两段式——第一遍造新清单 converted (obs→tool 转换), 第二遍 (图片) 迭代 converted
但**写回 messages[i]、函数尾 return messages (未转换的原清单)** → 无图片时第二遍
整段 continue 跳过, 转换成果被整体丢弃, 原始 role="observation" 原样上网 → 400。

前史: e16f6848 (2026-12-15) 曾以 in-place 写法修过 observation 400 并两轮 e2e
验证通过; 7dd090c5 重写时没有「返回值必须是转换后清单」的回归守卫, 改坏无声。

修复位置: core/multi_agent_v2/agents/react_core.py::_apply_vision_parts
  1. 第二遍写回 converted[i] (不再 messages[i])
  2. 尾 return converted (不再 return messages)
  3. obs 条目的 _image 键随转换保留 (旧 in-place 版本与 7dd090c5 版都会把
     带图的 obs 摘要转成纯文本 tool 条目, 图片静默丢失——本次一并复原)

守卫口径 (先红后绿): 用例 1/2 在 7dd090c5 形态下必红 (返回值里 obs 未转换);
用例 4 在修复前也红 (带图 obs 的图被丢)。
"""
import re

from core.multi_agent_v2.agents.react_core import _apply_vision_parts


def _obs(content, with_image=False):
    d = {
        "role": "observation",
        "tool_call_id": "call_1",
        "name": "write_file",
        "content": content,
    }
    if with_image:
        d["_image"] = {
            "path": "/tmp/x.png", "mime": "image/png",
            "width": 10, "height": 10, "size_bytes": 100, "base64": "aGk=",
        }
    return d


def _obs_dict_content():
    return {
        "tool": "write_file",
        "arguments": {"path": "x.py"},
        "result": {"chars": 150},
        "success": True,
        "error": None,
        "summary": "写入 x.py (150 字符)",
        "timestamp": 0,
    }


def test_obs_dict_content_converted_in_returned_list():
    """今日回归原形: 无图片, obs (dict content) 必须转换后随返回值送达。"""
    msgs = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "写个脚本"},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        _obs(_obs_dict_content()),
    ]
    out = _apply_vision_parts(msgs)
    assert out[4]["role"] == "tool", "observation 未转换 → 网关 400 (7dd090c5 断尾回归)"
    assert "write_file" in str(out[4]["content"])
    # 拷贝语义: 历史条目本身不改 (会话 JSON 落盘口径)
    assert msgs[4]["role"] == "observation"


def test_obs_string_content_converted():
    msgs = [_obs("工具执行结果(纯文本)")]
    out = _apply_vision_parts(msgs)
    assert out[0]["role"] == "tool"
    assert "工具执行结果" in str(out[0]["content"])


def test_vision_entry_still_processed_when_obs_present():
    """obs + 带图 tool 条目同场: 图处理与 obs 转换都不许丢。"""
    img_entry = {
        "role": "tool", "tool_call_id": "call_img",
        "content": "image file info",
        "_image": {"path": "/tmp/x.png", "mime": "image/png",
                   "width": 10, "height": 10, "size_bytes": 100, "base64": "aGk="},
    }
    msgs = [_obs(_obs_dict_content()), dict(img_entry)]
    out = _apply_vision_parts(msgs)
    assert out[0]["role"] == "tool", "obs 转换成果必须随返回值送达"
    # 图条目: _image 键已剥, content 被加工 (parts 或降级文本), 不再是原样
    assert "_image" not in out[1]
    assert out[1]["content"] != "image file info" or isinstance(out[1]["content"], list)


def test_obs_with_image_kept_for_vision():
    """带图 obs: 转成 tool 条目后 _image 必须保留, 图片处理照常。"""
    msgs = [_obs(_obs_dict_content(), with_image=True)]
    out = _apply_vision_parts(msgs)
    assert out[0]["role"] == "tool"
    assert "_image" not in out[0], "图片处理完 _image 键应被剥掉"
    # capable 与否二态之一: parts 列表 或 降级文本 (带「不支持视觉识别」注记)
    c = out[0]["content"]
    assert isinstance(c, list) or "不支持视觉识别" in str(c)


def test_plain_passthrough_no_gratuitous_copy():
    """无 obs 无图: 逐元素原样 (不 gratuitous 拷贝, 历史条目不改语义)。"""
    a, b = {"role": "user", "content": "x"}, {"role": "assistant", "content": "y"}
    out = _apply_vision_parts([a, b])
    assert out[0] is a and out[1] is b


def test_source_tail_returns_converted():
    """结构守卫: 尾返回的必须是第一遍造出的 converted 清单 (防再改回 return messages)。"""
    src = open("core/multi_agent_v2/agents/react_core.py").read()
    m = re.search(r"def _apply_vision_parts\(.*?\n(.*?)\n\ndef ", src, re.S)
    assert m, "_apply_vision_parts 函数体没抽到"
    body = m.group(1)
    # 尾必须是 return converted (函数最后一句, 不受 docstring 散文干扰)
    assert body.rstrip().endswith("return converted"), "尾必须 return converted (转换后清单)"
    assert "converted[i]" in body, "第二遍写回必须落到 converted 上"
    assert "messages[i] = nm" not in body, "写回落回 messages 原形 = 断尾回归"

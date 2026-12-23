// ── 上游摘要净化（2026-11-05，批 4 修⑪）─────────────────────────────
// 背景：$dag 把上游节点的答复**原文**塞进下游 ctx，而节点答复常以
// 「任务已完成，无需进一步操作 ✅」开头（那是它对自己那一棒的总结）。
// 下游模型读到这句会当成**自己**的任务已完成 → 直接收尾。
// 现场 run 1793803589：chess_logic 读了设计文档就收工、chess_ui 反复 ls 三轮后
// 放弃，两个节点收尾文本都是「本次任务未达成原始目标 / 未完成」，
// exit_reason=completion_contract_unmet、轮次 1/15。
//
// 只做两件事，不碰正文：
//   ① 剥掉**整行**的收尾语（任务已完成 / 如需继续 / 下一步建议 / 随时可以接手）；
//   ② 加一行抬头，明确「这是上游产物，不是你的结果」。
// 全被剥光 → 退回原文（宁可啰嗦，不可把上下文抹成空串）。
// `XIAOLEI_WF_UPSTREAM_SANITIZE=0` 时 Python 侧会注入恒等函数，本文件不加载。
globalThis._upstreamSummary = function (v) {
  if (typeof v !== 'string' || !v.trim()) return v;

  // 只认「整行就是收尾语」的形态；行内提到「任务完成的标志是…」不算。
  var META = [
    /^(任务已完成|任务完成|已完成)[。！!，,]/,
    /^(任务已完成|任务完成|已完成)$/,
    /^以上[,，]?\s*(任务)?已完成$/,
    /^如需继续/,
    /^如需进一步/,
    /^下一步建议/,
    /^随时可以接手/,
    /^后续可(以)?接着/
  ];

  var lines = v.split('\n');
  var kept = [];
  var stripped = 0;
  for (var i = 0; i < lines.length; i++) {
    var ln = lines[i];
    var t = ln.trim().replace(/^[>*\-]+\s*/, '').replace(/^[✅✔✓]\s*/, '');
    if (t) {
      var isMeta = false;
      for (var j = 0; j < META.length; j++) {
        if (META[j].test(t)) { isMeta = true; break; }
      }
      if (isMeta) { stripped++; continue; }
    }
    kept.push(ln);
  }

  // 一行都没剥 → 原样返回（JSON / 纯数据类输出绝不能被加前缀，
  // 脚本里 `JSON.parse(ctx["node"])` 这种用法必须继续工作）。
  if (stripped === 0) return v;

  var body = kept.join('\n').trim();
  if (!body) return v;  // 整段都是收尾语 → 退回原文

  return '【上游节点产物 · 不是本任务的结果，本任务仍需自己完成】\n' + body;
};

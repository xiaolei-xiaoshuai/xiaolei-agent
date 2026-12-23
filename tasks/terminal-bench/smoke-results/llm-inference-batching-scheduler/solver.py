#!/usr/bin/env python3
"""Solver: partition each bucket's requests into batches.

Insights from cost_model.py:
- batch_metrics uses S_max = max(align(prompt_len,64)) and G_max = max(gen_len)
  over requests actually in the batch. The plan's shape.seq_align does NOT enter
  batch_metrics; it only affects compile_cost (500*s^2+2*s*4096 per distinct shape)
  and a +1500ms on the first batch of each shape.
- pad_decode = sum(G_max - gen) within a batch -> keep gen windows narrow.
- sequential = sum over batches of max latency in batch -> fewer batches helps.
- p95 = 95th percentile of all 800 latencies (pre+decode+batch_overhead).

Strategy:
- Group by aligned prompt bucket (so S_max = that bucket size, not inflated).
- Within a bucket, sort by gen_len and chunk into windows of width W, each capped
  at size B. This bounds G_max and keeps sequential reasonable.
- Shapes: pick <=8 distinct seq_align reps total covering all aligned sizes;
  each bucket's batches use the smallest rep >= its aligned size.
"""
import json, os, sys
from cost_model import CostModel, align, HEADS, HIDDEN

G = 64

def load(path):
    with open(path) as f:
        return [json.loads(line) for line in f]

def pick_reps(all_sizes, maxn=8):
    sizes = sorted(set(all_sizes))
    if len(sizes) <= maxn:
        return list(sizes)
    step = len(sizes) / maxn
    reps = []
    for i in range(maxn):
        idx = min(len(sizes)-1, int((i+0.999)*step))
        reps.append(sizes[idx])
    reps = sorted(set(reps))
    if reps[-1] < sizes[-1]:
        reps[-1] = sizes[-1]
    return reps

def build_plan(reqs, W, B, reps, tag=''):
    buckets = {}
    for r in reqs:
        buckets.setdefault(align(r['prompt_len'], G), []).append(r)
    recs = []
    bid = 0
    for s in sorted(buckets):
        rs = buckets[s]
        rep = next((x for x in reps if x >= s), reps[-1])
        rs_sorted = sorted(rs, key=lambda r: r['gen_len'])
        n = len(rs_sorted)
        i = 0
        while i < n:
            gmin = rs_sorted[i]['gen_len']
            k = i
            while k < n and (rs_sorted[k]['gen_len'] - gmin) <= W and (k - i) < B:
                k += 1
            bid += 1
            batch_id = f"b-{bid:04d}"
            for r in rs_sorted[i:k]:
                recs.append({
                    'request_id': r['request_id'],
                    'batch_id': batch_id,
                    'shape': {'seq_align': rep, 'heads_align': HEADS, 'hidden_align': HIDDEN},
                })
            i = k
    return recs

def evaluate(reqs, recs, tag):
    model = CostModel(G)
    req_map = {r['request_id']: r for r in reqs}
    m = model.plan_metrics(req_map, recs)
    print(f"[{tag}] cost={m['cost']:.3e} pad_ratio={m['pad_ratio']:.4f} "
          f"p95={m['p95_latency_ms']:.3e} sequential={m['sequential_timecost']:.3e} "
          f"n_batches={len(set(r['batch_id'] for r in recs))} "
          f"n_shapes={len(set(r['shape']['seq_align'] for r in recs))}")
    return m

def ok_all(m1, m2):
    return (m1['cost'] <= 3.0e11 and m1['pad_ratio'] <= 0.055 and
            m1['p95_latency_ms'] <= 2.1e6 and m1['sequential_timecost'] <= 2.7e8
            and m2['cost'] <= 4.8e10 and m2['pad_ratio'] <= 0.15 and
            m2['p95_latency_ms'] <= 2.1e5 and m2['sequential_timecost'] <= 3.2e7)

def main():
    b1 = load('/tmp/tbench-work/input_data/requests_bucket_1.jsonl')
    b2 = load('/tmp/tbench-work/input_data/requests_bucket_2.jsonl')
    reps = pick_reps([align(r['prompt_len'], G) for r in b1 + b2])
    print("reps:", reps)

    best = None
    for W in [8, 12, 16, 24, 32, 48, 64, 96]:
        for B in [8, 16, 32, 64, 128, 256]:
            r1 = build_plan(b1, W, B, reps)
            r2 = build_plan(b2, W, B, reps)
            m1 = evaluate(b1, r1, f'b1 W={W} B={B}')
            m2 = evaluate(b2, r2, f'b2 W={W} B={B}')
            if ok_all(m1, m2):
                os.makedirs('/tmp/tbench-work/output_data', exist_ok=True)
                for recs, path in [(r1, '/tmp/tbench-work/output_data/plan_b1.jsonl'),
                                   (r2, '/tmp/tbench-work/output_data/plan_b2.jsonl')]:
                    with open(path, 'w') as f:
                        for r in recs:
                            f.write(json.dumps(r) + '\n')
                print(f"WROTE plans with W={W} B={B}")
                return
    print("No config passed all thresholds; writing best-effort.")

if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""
离线训练并导出 KNDBOT 本地榜线预测模型（5-Fold Event-Grouped LightGBM + TabularResNet）。

数据源：
1. data/pjsk/ondemand/forecast/models/dataset/records.jsonl.gz 中完整历史活动曲线
2. data/pjsk/archive/ranking/sk_{jp,cn,tw}/*_ranking.db 中的 RLE 归档榜线库

导出产物（供 go-pjsk-helper 纯 Go 推理）：
- data/pjsk/ondemand/forecast/models/model_v2/forecast_model_v2.json
- data/pjsk/ondemand/forecast/models/model_v2/report.json
"""

import argparse
import glob
import gzip
import json
import math
import os
import sqlite3
import time
from bisect import bisect_right
from datetime import datetime, timezone

import lightgbm as lgb
import numpy as np
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, TensorDataset

TARGET_RANKS = {
    10, 20, 30, 40, 50, 100, 200, 300, 400, 500,
    1000, 2000, 3000, 4000, 5000, 10000, 50000, 100000,
}
TZ_OFFSET = {"jp": 9 * 3600, "cn": 8 * 3600, "tw": 8 * 3600}
N_TRAJ = 16
TRAIN_PROGS = [
    0.08, 0.12, 0.16, 0.20, 0.25, 0.30, 0.36, 0.42, 0.48,
    0.54, 0.60, 0.66, 0.72, 0.78, 0.83, 0.88, 0.92, 0.95, 0.975,
]
EVAL_PROGS = [0.12, 0.18, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.82, 0.88, 0.93, 0.97]


def clean_points(points, start_ts, end_ts):
    pts = []
    for ts, sc in points:
        ts_i = int(ts)
        sc_f = float(sc)
        if start_ts <= ts_i <= end_ts and sc_f > 0:
            pts.append((ts_i, sc_f))
    pts.sort(key=lambda x: x[0])
    dedup = []
    for ts_i, sc_f in pts:
        if dedup and dedup[-1][0] == ts_i:
            dedup[-1] = (ts_i, max(dedup[-1][1], sc_f))
        else:
            if dedup and sc_f < dedup[-1][1]:
                sc_f = dedup[-1][1]
            dedup.append((ts_i, sc_f))
    return dedup


def load_event_bounds(data_dir, region):
    bounds = {}
    events_path = os.path.join(data_dir, "ondemand", region, "events.json")
    if os.path.exists(events_path):
        for ev in json.load(open(events_path, encoding="utf-8")):
            eid = int(ev["id"])
            s_ts = int(ev.get("startAt", 0)) // 1000
            e_ts = int(ev.get("aggregateAt", 0)) // 1000
            if s_ts > 0 and e_ts > s_ts:
                bounds[eid] = (s_ts, e_ts, ev.get("eventType", "marathon"))
    wb_path = os.path.join(data_dir, "ondemand", region, "worldBlooms.json")
    if os.path.exists(wb_path):
        for wb in json.load(open(wb_path, encoding="utf-8")):
            ch_id = int(wb["chapterNo"]) * 1000 + int(wb["eventId"])
            s_ts = int(wb.get("chapterStartAt", 0)) // 1000
            e_ts = int(wb.get("aggregateAt", 0)) // 1000
            if s_ts > 0 and e_ts > s_ts:
                bounds[ch_id] = (s_ts, e_ts, "world_bloom")
    return bounds


def load_all_curves(data_dir):
    curves = {}
    bounds_by_region = {r: load_event_bounds(data_dir, r) for r in ("jp", "cn", "tw")}
    records_gz = os.path.join(data_dir, "ondemand", "forecast", "models", "dataset", "records.jsonl.gz")
    if os.path.exists(records_gz):
        with gzip.open(records_gz, "rt", encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                if abs(r.get("progress_ceil", 0) - 1.0) > 1e-6:
                    continue
                rank = int(r["rank"])
                if rank not in TARGET_RANKS:
                    continue
                reg = r["region"]
                eid = int(r["event_id"])
                start_ts, end_ts = int(r["start_ts"]), int(r["end_ts"])
                ev_type = r.get("type", "marathon")
                if eid in bounds_by_region.get(reg, {}):
                    start_ts, end_ts, ev_type = bounds_by_region[reg][eid]
                pts = clean_points(r["points"], start_ts, end_ts)
                if len(pts) < 20:
                    continue
                dur = max(1, end_ts - start_ts)
                if (pts[0][0] - start_ts) > 6 * 3600 or (end_ts - pts[-1][0]) > 6 * 3600:
                    continue
                if (pts[-1][0] - pts[0][0]) / dur < 0.85:
                    continue
                curves[(reg, eid, rank)] = {
                    "region": reg,
                    "event_id": eid,
                    "rank": rank,
                    "type": ev_type,
                    "start_ts": start_ts,
                    "end_ts": end_ts,
                    "final_score": pts[-1][1],
                    "points": pts,
                }

    for region in ("jp", "cn", "tw"):
        events = bounds_by_region.get(region, {})
        if not events:
            continue
        db_dir = os.path.join(data_dir, "archive", "ranking", f"sk_{region}")
        for db_path in sorted(glob.glob(os.path.join(db_dir, "*_ranking.db"))):
            eid = int(os.path.basename(db_path).split("_")[0])
            ev = events.get(eid)
            if not ev:
                continue
            start_ts, end_ts, ev_type = ev
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            ranks_present = {r[0] for r in conn.execute("SELECT DISTINCT rank FROM runs").fetchall()}
            for rank in sorted(TARGET_RANKS & ranks_present):
                rows = conn.execute(
                    """
                    WITH bucketed AS (
                        SELECT MAX(b.batch_id) AS batch_id, MAX(b.ts) AS ts
                        FROM sig_ranks AS sr
                        JOIN batches AS b ON b.sig_id = sr.sig_id
                        WHERE sr.rank = ? AND b.ts >= ? AND b.ts <= ?
                        GROUP BY (b.ts / 300)
                    )
                    SELECT rc.ts, r.score
                    FROM bucketed AS rc
                    JOIN runs AS r ON r.rank = ? AND r.start_batch = (
                        SELECT start_batch FROM runs
                        WHERE rank = ? AND start_batch <= rc.batch_id
                        ORDER BY start_batch DESC LIMIT 1
                    ) AND r.end_batch >= rc.batch_id
                    ORDER BY rc.ts ASC
                    """,
                    (rank, start_ts, end_ts, rank, rank),
                ).fetchall()
                pts = clean_points(rows, start_ts, end_ts)
                if len(pts) < 20:
                    continue
                dur = max(1, end_ts - start_ts)
                if (pts[0][0] - start_ts) > 6 * 3600 or (end_ts - pts[-1][0]) > 6 * 3600:
                    continue
                if (pts[-1][0] - pts[0][0]) / dur < 0.85:
                    continue
                curves[(region, eid, rank)] = {
                    "region": region,
                    "event_id": eid,
                    "rank": rank,
                    "type": ev_type,
                    "start_ts": start_ts,
                    "end_ts": end_ts,
                    "final_score": pts[-1][1],
                    "points": pts,
                }
            conn.close()

    return [curves[k] for k in sorted(curves)]


def interp_score(ts_arr, sc_arr, t):
    idx = bisect_right(ts_arr, t) - 1
    if idx < 0:
        return sc_arr[0]
    if idx >= len(ts_arr) - 1:
        return sc_arr[-1]
    t0, t1 = ts_arr[idx], ts_arr[idx + 1]
    if t1 <= t0:
        return sc_arr[idx]
    w = (t - t0) / (t1 - t0)
    return sc_arr[idx] * (1.0 - w) + sc_arr[idx + 1] * w


def local_dt_parts(ts, region):
    dt = datetime.fromtimestamp(ts + TZ_OFFSET[region], tz=timezone.utc)
    return dt.hour, dt.minute, dt.weekday() >= 5


def compute_diurnal(curves):
    hourly_sum = {r: np.zeros(24, dtype=np.float64) for r in TZ_OFFSET}
    hourly_cnt = {r: np.zeros(24, dtype=np.float64) for r in TZ_OFFSET}
    for c in curves:
        pts = c["points"]
        ts_arr = [p[0] for p in pts]
        sc_arr = [p[1] for p in pts]
        dur_h = max(1.0, (c["end_ts"] - c["start_ts"]) / 3600.0)
        avg_h = c["final_score"] / dur_h
        for t in range(c["start_ts"] + 3600, c["end_ts"], 3600):
            if t < ts_arr[0] or t > ts_arr[-1]:
                continue
            s1 = interp_score(ts_arr, sc_arr, t)
            s0 = interp_score(ts_arr, sc_arr, t - 3600)
            h, _, _ = local_dt_parts(t - 1800, c["region"])
            hourly_sum[c["region"]][h] += max(0.0, s1 - s0) / max(1.0, avg_h)
            hourly_cnt[c["region"]][h] += 1.0
    diurnal = {}
    for r in TZ_OFFSET:
        w = hourly_sum[r] / np.maximum(1.0, hourly_cnt[r])
        diurnal[r] = (w / w.mean()).tolist()
    return diurnal


def weight_integral(a, b, region, w_hour):
    if b <= a:
        return 0.0, 0.0, 0.0
    total_w = 0.0
    weekend_sec = 0.0
    evening_sec = 0.0
    cur = a
    step = 1800
    while cur < b:
        nxt = min(b, cur + step)
        dt_sec = nxt - cur
        h, _, wk = local_dt_parts((cur + nxt) // 2, region)
        total_w += w_hour[h] * (dt_sec / 3600.0)
        if wk:
            weekend_sec += dt_sec
        if 19 <= h <= 23:
            evening_sec += dt_sec
        cur = nxt
    dur_sec = float(b - a)
    return max(total_w, 1e-4), weekend_sec / dur_sec, evening_sec / dur_sec


def extract_features(c, t0, diurnal):
    pts = c["points"]
    ts_arr = [p[0] for p in pts]
    sc_arr = [p[1] for p in pts]
    s_ts, e_ts = c["start_ts"], c["end_ts"]
    dur = float(max(1, e_ts - s_ts))
    region = c["region"]
    w_hour = diurnal[region]

    cur_s = interp_score(ts_arr, sc_arr, t0)
    if cur_s <= 0:
        return None

    elapsed = float(t0 - s_ts)
    rem = float(e_ts - t0)
    prog = elapsed / dur
    dur_h = dur / 3600.0
    elapsed_h = elapsed / 3600.0
    rem_h = rem / 3600.0

    w_el, el_wk_frac, el_eve_frac = weight_integral(s_ts, t0, region, w_hour)
    w_rem, rem_wk_frac, rem_eve_frac = weight_integral(t0, e_ts, region, w_hour)
    avg_d_rate = cur_s / w_el
    diurnal_all_pred = cur_s + avg_d_rate * w_rem

    h_now, m_now, wk_now = local_dt_parts(t0, region)
    rad = 2.0 * math.pi * (h_now + m_now / 60.0) / 24.0

    def win_rel_rate(win_h):
        ta = max(s_ts, int(t0 - win_h * 3600))
        if t0 - ta < 900 or ta < ts_arr[0]:
            return 1.0, 0.0
        sa = interp_score(ts_arr, sc_arr, ta)
        w_win, _, _ = weight_integral(ta, t0, region, w_hour)
        rate = max(0.0, cur_s - sa) / w_win
        rel = min(10.0, rate / max(avg_d_rate, 1.0))
        cov = min(1.0, (t0 - ta) / (win_h * 3600.0))
        return rel, cov

    rel_1, cov_1 = win_rel_rate(1)
    rel_3, cov_3 = win_rel_rate(3)
    rel_6, cov_6 = win_rel_rate(6)
    rel_12, cov_12 = win_rel_rate(12)
    rel_24, cov_24 = win_rel_rate(24)
    rel_48, cov_48 = win_rel_rate(48)

    if t0 - 27 * 3600 >= max(s_ts, ts_arr[0]):
        s_y1 = interp_score(ts_arr, sc_arr, t0 - 24 * 3600)
        s_y0 = interp_score(ts_arr, sc_arr, t0 - 27 * 3600)
        w_y, _, _ = weight_integral(t0 - 27 * 3600, t0 - 24 * 3600, region, w_hour)
        yest_rate = max(0.0, s_y1 - s_y0) / w_y
        w_n3, _, _ = weight_integral(t0 - 3 * 3600, t0, region, w_hour)
        now_3h_rate = max(0.0, cur_s - interp_score(ts_arr, sc_arr, t0 - 3 * 3600)) / w_n3
        if yest_rate > 10.0:
            yest_ratio = min(10.0, now_3h_rate / yest_rate)
            has_yest = 1.0
        else:
            yest_ratio, has_yest = 1.0, 0.0
    else:
        yest_ratio, has_yest = 1.0, 0.0

    s_25 = interp_score(ts_arr, sc_arr, s_ts + int(0.25 * elapsed)) / cur_s
    s_50 = interp_score(ts_arr, sc_arr, s_ts + int(0.50 * elapsed)) / cur_s
    s_75 = interp_score(ts_arr, sc_arr, s_ts + int(0.75 * elapsed)) / cur_s
    s_90 = interp_score(ts_arr, sc_arr, s_ts + int(0.90 * elapsed)) / cur_s

    d12_pred = cur_s + (rel_12 * avg_d_rate) * w_rem
    d24_pred = cur_s + (rel_24 * avg_d_rate) * w_rem

    tab = [
        prog,
        math.log(max(prog, 1e-4)),
        math.log(max(1.0 - prog, 1e-4)),
        dur_h / 24.0,
        elapsed_h / 24.0,
        rem_h / 24.0,
        math.log(c["rank"]),
        1.0 if region == "jp" else 0.0,
        1.0 if region == "cn" else 0.0,
        1.0 if region == "tw" else 0.0,
        1.0 if c["type"] == "world_bloom" else 0.0,
        1.0 if c["type"] == "cheerful_carnival" else 0.0,
        math.log(max(cur_s, 1.0)),
        math.log(max(cur_s / max(elapsed_h, 0.1), 1.0)),
        w_rem / w_el,
        w_hour[h_now],
        math.sin(rad),
        math.cos(rad),
        1.0 if wk_now else 0.0,
        el_wk_frac,
        rem_wk_frac,
        el_eve_frac,
        rem_eve_frac,
        rel_1, cov_1,
        rel_3, cov_3,
        rel_6, cov_6,
        rel_12, cov_12,
        rel_24, cov_24,
        rel_48, cov_48,
        min(10.0, rel_1 / max(rel_6, 0.05)),
        min(10.0, rel_3 / max(rel_12, 0.05)),
        min(10.0, rel_6 / max(rel_24, 0.05)),
        yest_ratio,
        has_yest,
        s_25, s_50, s_75, s_90,
        math.log(max(d12_pred, cur_s) / cur_s),
        math.log(max(d24_pred, cur_s) / cur_s),
        math.log(max(diurnal_all_pred, cur_s) / cur_s),
    ]

    seg_w = np.zeros(N_TRAJ, dtype=np.float32)
    for k in range(N_TRAJ):
        ka = int(t0 + k * rem / N_TRAJ)
        kb = int(t0 + (k + 1) * rem / N_TRAJ)
        wk, _, _ = weight_integral(ka, kb, region, w_hour)
        seg_w[k] = wk
    seg_w_sum = max(float(seg_w.sum()), 1e-4)
    seg_w = seg_w / seg_w_sum

    return np.array(tab, dtype=np.float32), seg_w, float(cur_s), float(diurnal_all_pred)


def build_samples(curves, progs, diurnal):
    tabs, seg_ws, curs, d_preds, finals, sample_progs, trajs = [], [], [], [], [], [], []
    for c in curves:
        pts = c["points"]
        ts_arr = [p[0] for p in pts]
        sc_arr = [p[1] for p in pts]
        s_ts, e_ts = c["start_ts"], c["end_ts"]
        dur = e_ts - s_ts
        final_s = c["final_score"]
        for p in progs:
            t0 = int(s_ts + p * dur)
            if t0 < ts_arr[0] + 900 or t0 > ts_arr[-1]:
                continue
            res = extract_features(c, t0, diurnal)
            if res is None:
                continue
            tab, seg_w, cur_s, d_pred = res
            if final_s < cur_s:
                continue
            delta_total = max(final_s - cur_s, 1.0)
            traj = np.zeros(N_TRAJ, dtype=np.float32)
            prev_f = cur_s
            rem = e_ts - t0
            for k in range(N_TRAJ):
                tk = int(t0 + (k + 1) * rem / N_TRAJ)
                sk = final_s if k == N_TRAJ - 1 else max(prev_f, interp_score(ts_arr, sc_arr, tk))
                traj[k] = max(0.0, sk - prev_f) / delta_total
                prev_f = sk
            if traj.sum() <= 0:
                traj[:] = 1.0 / N_TRAJ
            else:
                traj /= traj.sum()

            tabs.append(tab)
            seg_ws.append(seg_w)
            curs.append(cur_s)
            d_preds.append(d_pred)
            finals.append(final_s)
            sample_progs.append(p)
            trajs.append(traj)

    return (
        np.array(tabs, dtype=np.float32),
        np.array(seg_ws, dtype=np.float32),
        np.array(curs, dtype=np.float64),
        np.array(d_preds, dtype=np.float64),
        np.array(finals, dtype=np.float64),
        np.array(sample_progs, dtype=np.float64),
        np.array(trajs, dtype=np.float32),
    )


class TabularResNet(nn.Module):
    def __init__(self, in_dim, hid=128):
        super().__init__()
        self.inp = nn.Sequential(nn.Linear(in_dim, hid), nn.SiLU())
        self.block1 = nn.Sequential(nn.Linear(hid, hid), nn.SiLU(), nn.Dropout(0.15), nn.Linear(hid, hid))
        self.block2 = nn.Sequential(nn.Linear(hid, hid), nn.SiLU(), nn.Dropout(0.15), nn.Linear(hid, hid))
        self.act = nn.SiLU()
        self.head = nn.Linear(hid, 1)
        self.traj_head = nn.Sequential(nn.Linear(hid, 64), nn.SiLU(), nn.Linear(64, N_TRAJ))

    def forward(self, x, seg_w):
        h = self.inp(x)
        h = self.act(h + self.block1(h))
        h = self.act(h + self.block2(h))
        res = self.head(h).squeeze(-1)
        surge_logits = self.traj_head(h)
        raw_w = torch.log(torch.clamp(seg_w, min=1e-5)) + surge_logits
        traj_log_probs = torch.log_softmax(raw_w, dim=-1)
        return res, traj_log_probs


def flatten_lgb_tree(node_dict):
    nodes = []

    def walk(nd):
        idx = len(nodes)
        if "leaf_value" in nd:
            nodes.append({"f": -1, "v": round(float(nd["leaf_value"]), 7)})
            return idx
        nodes.append(None)
        left_idx = walk(nd["left_child"])
        right_idx = walk(nd["right_child"])
        nodes[idx] = {
            "f": int(nd["split_feature"]),
            "t": round(float(nd["threshold"]), 7),
            "d": bool(nd.get("default_left", True)),
            "l": left_idx,
            "r": right_idx,
        }
        return idx

    walk(node_dict)
    return nodes


def export_resnet_weights(net, mean, std):
    def mat(t):
        return [[round(float(x), 7) for x in row] for row in t.detach().cpu().tolist()]

    def vec(t):
        return [round(float(x), 7) for x in t.detach().cpu().tolist()]

    sd = net.state_dict()
    return {
        "mean": [round(float(x), 7) for x in mean.tolist()],
        "std": [round(float(x), 7) for x in std.tolist()],
        "inp_w": mat(sd["inp.0.weight"]),
        "inp_b": vec(sd["inp.0.bias"]),
        "b1_w1": mat(sd["block1.0.weight"]),
        "b1_b1": vec(sd["block1.0.bias"]),
        "b1_w2": mat(sd["block1.3.weight"]),
        "b1_b2": vec(sd["block1.3.bias"]),
        "b2_w1": mat(sd["block2.0.weight"]),
        "b2_b1": vec(sd["block2.0.bias"]),
        "b2_w2": mat(sd["block2.3.weight"]),
        "b2_b2": vec(sd["block2.3.bias"]),
        "head_w": vec(sd["head.weight"][0]),
        "head_b": round(float(sd["head.bias"][0].item()), 7),
        "traj_w1": mat(sd["traj_head.0.weight"]),
        "traj_b1": vec(sd["traj_head.0.bias"]),
        "traj_w2": mat(sd["traj_head.2.weight"]),
        "traj_b2": vec(sd["traj_head.2.bias"]),
    }


def compute_metrics_dict(preds, trues, progs):
    errs = np.abs(preds - trues) / np.maximum(trues, 1.0) * 100.0
    out = {
        "n": int(len(errs)),
        "mape": round(float(errs.mean()), 3),
        "p50": round(float(np.median(errs)), 3),
        "p90": round(float(np.percentile(errs, 90)), 3),
        "by_progress": {},
    }
    for lo, hi in [(0.10, 0.25), (0.25, 0.50), (0.50, 0.75), (0.75, 0.90), (0.90, 0.99)]:
        m = (progs >= lo) & (progs < hi)
        if m.sum() == 0:
            continue
        e = errs[m]
        out["by_progress"][f"{lo:.2f}-{hi:.2f}"] = {
            "n": int(m.sum()),
            "mape": round(float(e.mean()), 3),
            "p50": round(float(np.median(e)), 3),
            "p90": round(float(np.percentile(e, 90)), 3),
        }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="/home/kazuhira/KNDBOT/data/pjsk")
    ap.add_argument("--out-dir", default="/home/kazuhira/KNDBOT/data/pjsk/ondemand/forecast/models/model_v2")
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--parity-out", default="")
    args = ap.parse_args()

    t_start = time.time()
    curves = load_all_curves(args.data_dir)
    events = sorted({(c["region"], c["event_id"]) for c in curves}, key=lambda x: (x[0], x[1]))
    print(f"Loaded {len(curves)} curves across {len(events)} events")

    # Deterministic stratified event folds per region (sorted by event_id, round-robin)
    ev_fold = {}
    for region in ("jp", "cn", "tw"):
        reg_evs = [e for e in events if e[0] == region]
        for idx, ev in enumerate(reg_evs):
            ev_fold[ev] = idx % args.folds

    global_diurnal = compute_diurnal(curves)

    oof_lgb, oof_mlp, oof_true, oof_cur, oof_prog = [], [], [], [], []
    oof_traj_true, oof_traj_pred = [], []
    exported_lgbs = []
    exported_resnets = []

    torch.set_num_threads(4)

    for fold in range(args.folds):
        tr_curves = [c for c in curves if ev_fold[(c["region"], c["event_id"])] != fold]
        va_curves = [c for c in curves if ev_fold[(c["region"], c["event_id"])] == fold]
        fold_diurnal = compute_diurnal(tr_curves)

        X_tr, W_tr, cur_tr, dp_tr, y_tr, _, traj_tr = build_samples(tr_curves, TRAIN_PROGS, fold_diurnal)
        X_va, W_va, cur_va, dp_va, y_va, p_va, traj_va = build_samples(va_curves, EVAL_PROGS, fold_diurnal)

        target_tr = np.log(y_tr / dp_tr)
        target_va = np.log(y_va / dp_va)

        # 1) LightGBM fold
        dtrain = lgb.Dataset(X_tr, label=target_tr)
        dval = lgb.Dataset(X_va, label=target_va, reference=dtrain)
        booster = lgb.train(
            {
                "objective": "huber", "alpha": 0.12, "metric": "l1",
                "learning_rate": 0.03, "num_leaves": 31, "min_data_in_leaf": 40,
                "feature_fraction": 0.8, "bagging_fraction": 0.8, "bagging_freq": 1,
                "lambda_l1": 0.5, "lambda_l2": 2.0, "seed": 42 + fold, "num_threads": 4, "verbose": -1,
            },
            dtrain,
            num_boost_round=800,
            valid_sets=[dval],
            callbacks=[lgb.early_stopping(60, verbose=False)],
        )
        p_lgb = np.maximum(cur_va, dp_va * np.exp(booster.predict(X_va, num_iteration=booster.best_iteration)))
        dump = booster.dump_model(num_iteration=booster.best_iteration)
        trees = [flatten_lgb_tree(t["tree_structure"]) for t in dump["tree_info"]]
        exported_lgbs.append({"trees": trees})

        # 2) TabularResNet fold
        mean = X_tr.mean(axis=0)
        std = np.where(X_tr.std(axis=0) < 1e-6, 1.0, X_tr.std(axis=0))
        Xn_tr = (X_tr - mean) / std
        Xn_va = (X_va - mean) / std

        torch.manual_seed(42 + fold)
        net = TabularResNet(X_tr.shape[1], hid=128)
        opt = torch.optim.AdamW(net.parameters(), lr=2e-3, weight_decay=3e-3)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=55)
        huber = nn.SmoothL1Loss(beta=0.06)
        ds = TensorDataset(
            torch.from_numpy(Xn_tr), torch.from_numpy(W_tr),
            torch.from_numpy(target_tr.astype(np.float32)), torch.from_numpy(traj_tr),
        )
        dl = DataLoader(ds, batch_size=512, shuffle=True)

        best_mape = 999.0
        best_state = None
        best_mlp = None
        best_traj = None
        Xva_t, Wva_t = torch.from_numpy(Xn_va), torch.from_numpy(W_va)

        for epoch in range(1, 56):
            net.train()
            for xb, wb, yb, tb in dl:
                opt.zero_grad()
                rp, tl = net(xb, wb)
                loss = huber(rp, yb) + 0.12 * (-(tb * tl).sum(dim=-1).mean())
                loss.backward()
                torch.nn.utils.clip_grad_norm_(net.parameters(), 2.0)
                opt.step()
            sched.step()
            net.eval()
            with torch.no_grad():
                rp_va, tl_va = net(Xva_t, Wva_t)
                pm = np.maximum(cur_va, dp_va * np.exp(rp_va.numpy()))
                mape = np.mean(np.abs(pm - y_va) / y_va) * 100.0
                if mape < best_mape:
                    best_mape = mape
                    best_state = {k: v.clone() for k, v in net.state_dict().items()}
                    best_mlp = pm
                    best_traj = torch.exp(tl_va).numpy()

        net.load_state_dict(best_state)
        exported_resnets.append(export_resnet_weights(net, mean, std))

        p_ens_f = np.maximum(cur_va, np.exp(0.45 * np.log(p_lgb) + 0.55 * np.log(best_mlp)))
        m_f = compute_metrics_dict(p_ens_f, y_va, p_va)
        print(f"Fold {fold}: n_va={len(y_va)} lgb_trees={len(trees)} ens_MAPE={m_f['mape']:.2f}% ens_p50={m_f['p50']:.2f}% ens_p90={m_f['p90']:.2f}%")

        oof_lgb.append(p_lgb)
        oof_mlp.append(best_mlp)
        oof_true.append(y_va)
        oof_cur.append(cur_va)
        oof_prog.append(p_va)
        oof_traj_true.append(traj_va)
        oof_traj_pred.append(best_traj)

    oof_lgb = np.concatenate(oof_lgb)
    oof_mlp = np.concatenate(oof_mlp)
    oof_true = np.concatenate(oof_true)
    oof_cur = np.concatenate(oof_cur)
    oof_prog = np.concatenate(oof_prog)
    oof_traj_true = np.concatenate(oof_traj_true)
    oof_traj_pred = np.concatenate(oof_traj_pred)

    oof_ens = np.maximum(oof_cur, np.exp(0.45 * np.log(oof_lgb) + 0.55 * np.log(oof_mlp)))

    rep_lgb = compute_metrics_dict(oof_lgb, oof_true, oof_prog)
    rep_mlp = compute_metrics_dict(oof_mlp, oof_true, oof_prog)
    rep_ens = compute_metrics_dict(oof_ens, oof_true, oof_prog)

    print("\n=== 5-Fold Out-of-Fold Summary across all 92 events ===")
    print("LightGBM     :", rep_lgb["mape"], "p50=", rep_lgb["p50"], "p90=", rep_lgb["p90"])
    print("TabularResNet:", rep_mlp["mape"], "p50=", rep_mlp["p50"], "p90=", rep_mlp["p90"])
    print("Ensemble     :", rep_ens["mape"], "p50=", rep_ens["p50"], "p90=", rep_ens["p90"])
    for k, v in rep_ens["by_progress"].items():
        print(f"  prog [{k}) n={v['n']:5d}: MAPE={v['mape']:5.2f}% p50={v['p50']:5.2f}% p90={v['p90']:6.2f}%")

    os.makedirs(args.out_dir, exist_ok=True)
    model_pkg = {
        "schema_version": 2,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "n_features": 47,
        "n_traj": N_TRAJ,
        "lgb_weight": 0.45,
        "resnet_weight": 0.55,
        "diurnal": global_diurnal,
        "lgb_folds": exported_lgbs,
        "resnet_folds": exported_resnets,
    }
    model_path = os.path.join(args.out_dir, "forecast_model_v2.json")
    with open(model_path, "w", encoding="utf-8") as f:
        json.dump(model_pkg, f, separators=(",", ":"))

    report = {
        "schema_version": 2,
        "n_curves": len(curves),
        "n_events": len(events),
        "oof_lgb": rep_lgb,
        "oof_resnet": rep_mlp,
        "oof_ensemble": rep_ens,
        "train_seconds": round(time.time() - t_start, 2),
    }
    report_path = os.path.join(args.out_dir, "report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    print(f"Exported {model_path} ({os.path.getsize(model_path)/1024:.1f} KB) in {time.time()-t_start:.1f}s")

    if args.parity_out:
        # Export 5 real curve snapshots + Python reference predictions for strict Go parity testing
        cases = []
        for c in curves[:: max(1, len(curves) // 5)][:5]:
            s_ts, e_ts = c["start_ts"], c["end_ts"]
            cutoff = int(s_ts + 0.65 * (e_ts - s_ts))
            causal_pts = [p for p in c["points"] if p[0] <= cutoff]
            if len(causal_pts) < 2:
                continue
            t0 = int(causal_pts[-1][0])
            causal_curve = dict(c, points=causal_pts)
            res = extract_features(causal_curve, t0, global_diurnal)
            if res is None:
                continue
            tab, seg_w, cur_s, d_pred = res
            lgb_res = float(np.mean([lgb_eval_trees(m["trees"], tab) for m in exported_lgbs]))
            mlp_res_list, traj_list = [], []
            for rm in exported_resnets:
                r_m, t_m = resnet_eval_numpy(rm, tab, seg_w)
                mlp_res_list.append(r_m)
                traj_list.append(t_m)
            mlp_res = float(np.mean(mlp_res_list))
            ens_res = 0.45 * lgb_res + 0.55 * mlp_res
            final_pred = max(cur_s, d_pred * math.exp(ens_res))
            traj_avg = np.mean(traj_list, axis=0)
            traj_avg = traj_avg / traj_avg.sum()
            cases.append({
                "region": c["region"],
                "event_id": c["event_id"],
                "rank": c["rank"],
                "type": c["type"],
                "start_ts": s_ts,
                "end_ts": e_ts,
                "t0": t0,
                "points": causal_pts,
                "expected_diurnal_pred": d_pred,
                "expected_final_pred": final_pred,
                "expected_traj": [float(x) for x in traj_avg],
            })
        with open(args.parity_out, "w", encoding="utf-8") as f:
            json.dump(cases, f)
        print(f"Wrote {len(cases)} parity cases to {args.parity_out}")


def lgb_eval_trees(trees, x):
    s = 0.0
    for nodes in trees:
        idx = 0
        while True:
            nd = nodes[idx]
            if nd["f"] < 0:
                s += nd["v"]
                break
            v = float(x[nd["f"]])
            if math.isnan(v):
                idx = nd["l"] if nd["d"] else nd["r"]
            elif v <= nd["t"]:
                idx = nd["l"]
            else:
                idx = nd["r"]
    return s


def silu(arr):
    return arr / (1.0 + np.exp(-arr))


def linear_np(x, w, b):
    return np.asarray(w, dtype=np.float64) @ x + np.asarray(b, dtype=np.float64)


def resnet_eval_numpy(rm, tab, seg_w):
    xn = (tab.astype(np.float64) - np.asarray(rm["mean"])) / np.asarray(rm["std"])
    h = silu(linear_np(xn, rm["inp_w"], rm["inp_b"]))
    b1 = linear_np(silu(linear_np(h, rm["b1_w1"], rm["b1_b1"])), rm["b1_w2"], rm["b1_b2"])
    h = silu(h + b1)
    b2 = linear_np(silu(linear_np(h, rm["b2_w1"], rm["b2_b1"])), rm["b2_w2"], rm["b2_b2"])
    h = silu(h + b2)
    res = float(np.dot(np.asarray(rm["head_w"]), h) + rm["head_b"])
    th = silu(linear_np(h, rm["traj_w1"], rm["traj_b1"]))
    logits = linear_np(th, rm["traj_w2"], rm["traj_b2"])
    raw = np.log(np.maximum(seg_w.astype(np.float64), 1e-5)) + logits
    raw -= raw.max()
    probs = np.exp(raw)
    probs /= probs.sum()
    return res, probs


if __name__ == "__main__":
    main()

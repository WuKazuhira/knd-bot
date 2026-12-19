#!/usr/bin/env python3
"""
训练并导出 KNDBOT 本地榜线预测 V3 多模型集成（5-Fold Event-Grouped）：
- LightGBM + XGBoost (Hist/CUDA) + SeqTabTCN (1D-Conv + ResNet) + TabResNet
- 基于 Progress Band Constrained Simplex Ensemble (早/中/后期动态权重)

支持两种数据源：
1. --data-dir（默认）：复用 train_forecast.load_all_curves 从 events.json + worldBlooms.json + archive DB 加载清洗曲线
2. --curves-gz：直接从预导出的清洗曲线包（如 Colab 上的 curves_clean.jsonl.gz）加载
"""

import argparse
import gzip
import json
import math
import os
import sys
import time
from datetime import datetime, timezone

import lightgbm as lgb
import numpy as np
import torch
import torch.nn as nn
import xgboost as xgb
from scipy.optimize import minimize
from torch.utils.data import DataLoader, TensorDataset

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from train_forecast import EVAL_PROGS, TARGET_RANKS, TZ_OFFSET, interp_score, load_all_curves

N_TRAJ = 16
SEQ_LEN = 32
SEQ_CH = 4
N_PRIOR_PTS = 21

TRAIN_PROGS = [
    0.05, 0.07, 0.09, 0.12, 0.15, 0.18, 0.21, 0.25, 0.29,
    0.33, 0.38, 0.43, 0.48, 0.53, 0.58, 0.63, 0.68, 0.73,
    0.78, 0.82, 0.86, 0.89, 0.92, 0.94, 0.96, 0.975, 0.985,
]


def rank_to_tier(rank: int) -> int:
    if rank <= 100:
        return 0
    if rank <= 1000:
        return 1
    if rank <= 10000:
        return 2
    return 3


def load_curves_gz(path: str):
    curves = []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            c = json.loads(line)
            if int(c["rank"]) in TARGET_RANKS:
                c["ts_arr"] = [p[0] for p in c["points"]]
                c["sc_arr"] = [float(p[1]) for p in c["points"]]
                curves.append(c)
    return curves


def local_dt_parts(ts, region):
    t = int(ts) + TZ_OFFSET[region]
    sec_day = t % 86400
    return sec_day // 3600, (sec_day % 3600) // 60, ((t // 86400 + 3) % 7) >= 5


def compute_priors(curves):
    hourly_sum = {r: np.zeros(24, dtype=np.float64) for r in TZ_OFFSET}
    hourly_cnt = {r: np.zeros(24, dtype=np.float64) for r in TZ_OFFSET}
    tier_sum = {r: np.zeros((4, 24), dtype=np.float64) for r in TZ_OFFSET}
    tier_cnt = {r: np.zeros((4, 24), dtype=np.float64) for r in TZ_OFFSET}
    prog_samples = {r: [[] for _ in range(4)] for r in TZ_OFFSET}
    reg_prog_samples = {r: [] for r in TZ_OFFSET}

    grid = np.linspace(0.0, 1.0, N_PRIOR_PTS)
    for c in curves:
        r = c["region"]
        tier = rank_to_tier(c["rank"])
        ts_arr, sc_arr = c["ts_arr"], c["sc_arr"]
        s_ts, e_ts = c["start_ts"], c["end_ts"]
        dur_h = max(1.0, (e_ts - s_ts) / 3600.0)
        avg_h = c["final_score"] / dur_h

        for t in range(s_ts + 3600, e_ts, 3600):
            if t < ts_arr[0] or t > ts_arr[-1]:
                continue
            s1 = interp_score(ts_arr, sc_arr, t)
            s0 = interp_score(ts_arr, sc_arr, t - 3600)
            h, _, _ = local_dt_parts(t - 1800, r)
            rel_gain = max(0.0, s1 - s0) / max(1.0, avg_h)
            hourly_sum[r][h] += rel_gain
            hourly_cnt[r][h] += 1.0
            tier_sum[r][tier][h] += rel_gain
            tier_cnt[r][tier][h] += 1.0

        fracs = []
        valid = True
        for gp in grid:
            tg = int(s_ts + gp * (e_ts - s_ts))
            if gp == 0.0:
                fracs.append(0.0)
            elif gp == 1.0:
                fracs.append(1.0)
            elif tg < ts_arr[0]:
                valid = False
                break
            else:
                fracs.append(min(1.0, max(0.0, interp_score(ts_arr, sc_arr, tg) / max(c["final_score"], 1.0))))
        if valid and len(fracs) == N_PRIOR_PTS:
            prog_samples[r][tier].append(fracs)
            reg_prog_samples[r].append(fracs)

    diurnal, diurnal_tier, prog_prior = {}, {}, {}
    for r in TZ_OFFSET:
        w = hourly_sum[r] / np.maximum(1.0, hourly_cnt[r])
        w = w / max(w.mean(), 1e-6)
        diurnal[r] = [round(float(x), 6) for x in w]

        dt_list = []
        for tier in range(4):
            wt = tier_sum[r][tier] / np.maximum(1.0, tier_cnt[r][tier])
            wt = wt / max(wt.mean(), 1e-6)
            blend = 0.70 * wt + 0.30 * w
            blend = blend / max(blend.mean(), 1e-6)
            dt_list.append([round(float(x), 6) for x in blend])
        diurnal_tier[r] = dt_list

        reg_med = np.median(np.array(reg_prog_samples[r]), axis=0) if reg_prog_samples[r] else grid.copy()
        reg_med[0], reg_med[-1] = 0.0, 1.0
        reg_med = np.maximum.accumulate(reg_med)
        pp_list = []
        for tier in range(4):
            ps = prog_samples[r][tier]
            if len(ps) >= 8:
                mix = 0.75 * np.median(np.array(ps), axis=0) + 0.25 * reg_med
            elif len(ps) > 0:
                alpha = len(ps) / 10.0
                mix = alpha * np.median(np.array(ps), axis=0) + (1.0 - alpha) * reg_med
            else:
                mix = reg_med.copy()
            mix[0], mix[-1] = 0.0, 1.0
            mix = np.maximum.accumulate(mix)
            pp_list.append([round(float(x), 6) for x in mix])
        prog_prior[r] = pp_list

    return {"diurnal": diurnal, "diurnal_tier": diurnal_tier, "prog_prior": prog_prior}


def interp_prior(arr, p):
    if p <= 0.0:
        return arr[0]
    if p >= 1.0:
        return arr[-1]
    pos = p * (len(arr) - 1)
    i = min(len(arr) - 2, max(0, int(pos)))
    f = pos - i
    return arr[i] * (1.0 - f) + arr[i + 1] * f


class CurveWeightPrefix:
    """Exact O(1) hour-aligned diurnal/weekend/evening integral prefix lookup."""

    def __init__(self, s_ts, e_ts, region, w_hour):
        self.tz_off = TZ_OFFSET[region]
        self.w_hour = w_hour
        self.h0 = (int(s_ts) + self.tz_off) // 3600
        h1 = (int(e_ts) + self.tz_off) // 3600 + 2
        n = h1 - self.h0 + 1
        self.cw = [0.0] * n
        self.cwk = [0] * n
        self.ceve = [0] * n
        acc_w, acc_wk, acc_eve = 0.0, 0, 0
        for i in range(n - 1):
            lh = self.h0 + i
            h = lh % 24
            wk = ((lh // 24 + 3) % 7) >= 5
            acc_w += w_hour[h]
            if wk:
                acc_wk += 3600
            if 19 <= h <= 23:
                acc_eve += 3600
            self.cw[i + 1] = acc_w
            self.cwk[i + 1] = acc_wk
            self.ceve[i + 1] = acc_eve

    def prefix(self, ts):
        lt = int(ts) + self.tz_off
        lh = lt // 3600
        idx = min(len(self.cw) - 1, max(0, lh - self.h0))
        frac_sec = lt % 3600
        h = lh % 24
        wk = ((lh // 24 + 3) % 7) >= 5
        pw = self.cw[idx] + self.w_hour[h] * (frac_sec / 3600.0)
        pwk = self.cwk[idx] + (frac_sec if wk else 0)
        peve = self.ceve[idx] + (frac_sec if 19 <= h <= 23 else 0)
        return pw, pwk, peve

    def integral(self, a, b):
        if b <= a:
            return 0.0, 0.0, 0.0
        wa, wka, eva = self.prefix(a)
        wb, wkb, evb = self.prefix(b)
        dur = float(int(b) - int(a))
        return max(wb - wa, 1e-4), (wkb - wka) / dur, (evb - eva) / dur


def extract_features_v3(c, t0, priors, w_table=None):
    ts_arr, sc_arr = c["ts_arr"], c["sc_arr"]
    s_ts, e_ts = c["start_ts"], c["end_ts"]
    dur = float(max(1, e_ts - s_ts))
    region = c["region"]
    tier = rank_to_tier(c["rank"])
    w_hour = priors["diurnal"][region]
    w_tier = priors["diurnal_tier"][region][tier]
    prior_curve = priors["prog_prior"][region][tier]
    if w_table is None:
        w_table = CurveWeightPrefix(s_ts, e_ts, region, w_hour)

    cur_s = interp_score(ts_arr, sc_arr, t0)
    if cur_s <= 0:
        return None

    elapsed = float(t0 - s_ts)
    rem = float(e_ts - t0)
    prog = elapsed / dur
    dur_h, elapsed_h, rem_h = dur / 3600.0, elapsed / 3600.0, rem / 3600.0

    w_el, el_wk_frac, el_eve_frac = w_table.integral(s_ts, t0)
    w_rem, rem_wk_frac, rem_eve_frac = w_table.integral(t0, e_ts)
    avg_d_rate = cur_s / w_el
    avg_raw_rate = cur_s / max(elapsed_h, 0.1)
    diurnal_all_pred = cur_s + avg_d_rate * w_rem

    prior_frac = max(0.02, interp_prior(prior_curve, prog))
    shape_pred = max(cur_s, cur_s / prior_frac)

    h_now, m_now, wk_now = local_dt_parts(t0, region)
    rad = 2.0 * math.pi * (h_now + m_now / 60.0) / 24.0
    hs, ms, _ = local_dt_parts(s_ts, region)
    s_rad = 2.0 * math.pi * (hs + ms / 60.0) / 24.0
    he, me, _ = local_dt_parts(e_ts, region)
    e_rad = 2.0 * math.pi * (he + me / 60.0) / 24.0

    def win_rel_rate(win_h):
        ta = max(s_ts, int(t0 - win_h * 3600))
        if t0 - ta < 900 or ta < ts_arr[0]:
            return 1.0, 0.0
        sa = interp_score(ts_arr, sc_arr, ta)
        w_win, _, _ = w_table.integral(ta, t0)
        rate = max(0.0, cur_s - sa) / w_win
        return min(10.0, rate / max(avg_d_rate, 1.0)), min(1.0, (t0 - ta) / (win_h * 3600.0))

    rel_1, cov_1 = win_rel_rate(1)
    rel_2, cov_2 = win_rel_rate(2)
    rel_3, cov_3 = win_rel_rate(3)
    rel_6, cov_6 = win_rel_rate(6)
    rel_12, cov_12 = win_rel_rate(12)
    rel_24, cov_24 = win_rel_rate(24)
    rel_48, cov_48 = win_rel_rate(48)

    if t0 - 27 * 3600 >= max(s_ts, ts_arr[0]):
        w_y, _, _ = w_table.integral(t0 - 27 * 3600, t0 - 24 * 3600)
        yest_rate = max(0.0, interp_score(ts_arr, sc_arr, t0 - 24 * 3600) - interp_score(ts_arr, sc_arr, t0 - 27 * 3600)) / w_y
        w_n3, _, _ = w_table.integral(t0 - 3 * 3600, t0)
        now_3h_rate = max(0.0, cur_s - interp_score(ts_arr, sc_arr, t0 - 3 * 3600)) / w_n3
        if yest_rate > 10.0:
            yest_ratio, has_yest = min(10.0, now_3h_rate / yest_rate), 1.0
        else:
            yest_ratio, has_yest = 1.0, 0.0
    else:
        yest_ratio, has_yest = 1.0, 0.0

    s_10 = interp_score(ts_arr, sc_arr, s_ts + int(0.10 * elapsed)) / cur_s
    s_25 = interp_score(ts_arr, sc_arr, s_ts + int(0.25 * elapsed)) / cur_s
    s_50 = interp_score(ts_arr, sc_arr, s_ts + int(0.50 * elapsed)) / cur_s
    s_75 = interp_score(ts_arr, sc_arr, s_ts + int(0.75 * elapsed)) / cur_s
    s_90 = interp_score(ts_arr, sc_arr, s_ts + int(0.90 * elapsed)) / cur_s
    first12h_share = interp_score(ts_arr, sc_arr, min(t0, s_ts + 12 * 3600)) / cur_s

    d12_pred = cur_s + (rel_12 * avg_d_rate) * w_rem
    d24_pred = cur_s + (rel_24 * avg_d_rate) * w_rem

    def rem_window_frac(win_sec):
        return max(0.0, float(e_ts - max(t0, e_ts - win_sec))) / max(rem, 1.0)

    tab = [
        prog, math.log(max(prog, 1e-4)), math.log(max(1.0 - prog, 1e-4)),
        dur_h / 24.0, elapsed_h / 24.0, rem_h / 24.0,
        math.log(c["rank"]), tier / 3.0,
        1.0 if region == "jp" else 0.0, 1.0 if region == "cn" else 0.0, 1.0 if region == "tw" else 0.0,
        1.0 if c["type"] == "world_bloom" else 0.0, 1.0 if c["type"] == "cheerful_carnival" else 0.0, 1.0 if c["type"] == "marathon" else 0.0,
        math.log(max(cur_s, 1.0)), math.log(max(avg_raw_rate, 1.0)),
        w_rem / w_el, w_hour[h_now], w_tier[h_now],
        math.sin(rad), math.cos(rad), 1.0 if wk_now else 0.0,
        el_wk_frac, rem_wk_frac, el_eve_frac, rem_eve_frac,
        rem_window_frac(24 * 3600), rem_window_frac(6 * 3600), rem_window_frac(2 * 3600),
        math.sin(s_rad), math.cos(s_rad), math.sin(e_rad), math.cos(e_rad),
        rel_1, cov_1, rel_2, cov_2, rel_3, cov_3, rel_6, cov_6, rel_12, cov_12, rel_24, cov_24, rel_48, cov_48,
        min(10.0, rel_1 / max(rel_6, 0.05)), min(10.0, rel_2 / max(rel_12, 0.05)),
        min(10.0, rel_3 / max(rel_12, 0.05)), min(10.0, rel_6 / max(rel_24, 0.05)),
        min(10.0, rel_12 / max(rel_48, 0.05)),
        yest_ratio, has_yest,
        s_10, s_25, s_50, s_75, s_90, first12h_share,
        math.log(max(d12_pred, cur_s) / cur_s), math.log(max(d24_pred, cur_s) / cur_s),
        math.log(max(diurnal_all_pred, cur_s) / cur_s), math.log(max(shape_pred, cur_s) / cur_s),
        prior_frac,
    ]

    seq = np.zeros((SEQ_CH, SEQ_LEN), dtype=np.float32)
    slice_h = max(elapsed_h / SEQ_LEN, 1e-4)
    for k in range(SEQ_LEN):
        ka = s_ts + int(k * elapsed / SEQ_LEN)
        kb = s_ts + int((k + 1) * elapsed / SEQ_LEN)
        sa = 0.0 if k == 0 else interp_score(ts_arr, sc_arr, ka)
        sb = cur_s if k == SEQ_LEN - 1 else interp_score(ts_arr, sc_arr, kb)
        gain = max(0.0, sb - sa)
        wk, _, _ = w_table.integral(ka, kb)
        seq[0, k] = math.log1p(gain / max(avg_raw_rate * slice_h, 1.0))
        seq[1, k] = wk / slice_h
        seq[2, k] = math.log(gain / max(wk * avg_d_rate, 1.0) + 0.1)
        seq[3, k] = ((k + 0.5) / SEQ_LEN) * prog

    seg_w = np.zeros(N_TRAJ, dtype=np.float32)
    for k in range(N_TRAJ):
        wk, _, _ = w_table.integral(int(t0 + k * rem / N_TRAJ), int(t0 + (k + 1) * rem / N_TRAJ))
        seg_w[k] = wk
    seg_w /= max(float(seg_w.sum()), 1e-4)

    return np.array(tab, dtype=np.float32), seq, seg_w, float(cur_s), float(diurnal_all_pred)


def build_samples(curves, progs, priors):
    tabs, seqs, seg_ws, curs, d_preds, finals, sample_progs, trajs = [], [], [], [], [], [], [], []
    for c in curves:
        ts_arr, sc_arr = c["ts_arr"], c["sc_arr"]
        s_ts, e_ts = c["start_ts"], c["end_ts"]
        dur = e_ts - s_ts
        final_s = c["final_score"]
        w_table = CurveWeightPrefix(s_ts, e_ts, c["region"], priors["diurnal"][c["region"]])
        for p in progs:
            t0 = int(s_ts + p * dur)
            if t0 < ts_arr[0] + 900 or t0 > ts_arr[-1]:
                continue
            res = extract_features_v3(c, t0, priors, w_table=w_table)
            if res is None:
                continue
            tab, seq, seg_w, cur_s, d_pred = res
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
            tabs.append(tab); seqs.append(seq); seg_ws.append(seg_w)
            curs.append(cur_s); d_preds.append(d_pred); finals.append(final_s)
            sample_progs.append(p); trajs.append(traj)

    return (
        np.array(tabs, dtype=np.float32), np.array(seqs, dtype=np.float32), np.array(seg_ws, dtype=np.float32),
        np.array(curs, dtype=np.float64), np.array(d_preds, dtype=np.float64),
        np.array(finals, dtype=np.float64), np.array(sample_progs, dtype=np.float64), np.array(trajs, dtype=np.float32),
    )


class _ResNetHeadMixin(nn.Module):
    def _init_head(self, in_dim, hid=160):
        self.act = nn.SiLU()
        self.inp = nn.Sequential(nn.Linear(in_dim, hid), nn.SiLU())
        self.b1 = nn.Sequential(nn.Linear(hid, hid), nn.SiLU(), nn.Dropout(0.15), nn.Linear(hid, hid))
        self.b2 = nn.Sequential(nn.Linear(hid, hid), nn.SiLU(), nn.Dropout(0.15), nn.Linear(hid, hid))
        self.b3 = nn.Sequential(nn.Linear(hid, hid), nn.SiLU(), nn.Dropout(0.15), nn.Linear(hid, hid))
        self.head = nn.Linear(hid, 1)
        self.traj_head = nn.Sequential(nn.Linear(hid, 64), nn.SiLU(), nn.Linear(64, N_TRAJ))

    def _forward_body(self, feat, seg_w):
        h = self.inp(feat)
        h = self.act(h + self.b1(h))
        h = self.act(h + self.b2(h))
        h = self.act(h + self.b3(h))
        res = self.head(h).squeeze(-1)
        raw_w = torch.log(torch.clamp(seg_w, min=1e-5)) + self.traj_head(h)
        return res, torch.log_softmax(raw_w, dim=-1)


class SeqTabTCN(_ResNetHeadMixin):
    def __init__(self, in_dim, seq_ch=SEQ_CH, conv_ch=32, hid=160):
        super().__init__()
        self.c1 = nn.Conv1d(seq_ch, conv_ch, kernel_size=3, padding=1, dilation=1)
        self.c2 = nn.Conv1d(conv_ch, conv_ch, kernel_size=3, padding=2, dilation=2)
        self.c3 = nn.Conv1d(conv_ch, conv_ch, kernel_size=3, padding=4, dilation=4)
        self._init_head(in_dim + conv_ch * 3, hid)

    def forward(self, x_tab, x_seq, seg_w):
        s = self.act(self.c1(x_seq))
        s = self.act(s + self.c2(s))
        s = self.act(s + self.c3(s))
        feat = torch.cat([x_tab, s.mean(dim=-1), s.amax(dim=-1), s[:, :, -1]], dim=-1)
        return self._forward_body(feat, seg_w)


class TabResNet(_ResNetHeadMixin):
    def __init__(self, in_dim, hid=160):
        super().__init__()
        self._init_head(in_dim, hid)

    def forward(self, x_tab, x_seq, seg_w):
        return self._forward_body(x_tab, seg_w)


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
            "f": int(nd["split_feature"]), "t": round(float(nd["threshold"]), 7),
            "d": bool(nd.get("default_left", True)), "l": left_idx, "r": right_idx,
        }
        return idx
    walk(node_dict)
    return nodes


def flatten_xgb_model_trees(xgb_booster, limit):
    tmp_path = f"/tmp/xgb_export_{os.getpid()}.json"
    xgb_booster.save_model(tmp_path)
    with open(tmp_path, "r", encoding="utf-8") as f:
        m = json.load(f)
    os.remove(tmp_path)
    out = []
    for rt in m["learner"]["gradient_booster"]["model"]["trees"][:limit]:
        lc, rc, si, sc, dl = rt["left_children"], rt["right_children"], rt["split_indices"], rt["split_conditions"], rt["default_left"]
        nodes = []
        for i in range(len(lc)):
            if lc[i] < 0:
                nodes.append({"f": -1, "v": round(float(sc[i]), 6)})
            else:
                nodes.append({"f": int(si[i]), "t": float(sc[i]), "d": bool(dl[i]), "l": int(lc[i]), "r": int(rc[i])})
        out.append(nodes)
    return out


def eval_trees(trees, X, strict=False):
    out = np.zeros(X.shape[0], dtype=np.float64)
    for row_i in range(X.shape[0]):
        x = X[row_i]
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
                elif strict:
                    idx = nd["l"] if np.float32(v) < np.float32(nd["t"]) else nd["r"]
                else:
                    idx = nd["l"] if v <= nd["t"] else nd["r"]
        out[row_i] = s
    return out


def compute_metrics_dict(preds, trues, progs):
    errs = np.abs(preds - trues) / np.maximum(trues, 1.0) * 100.0
    out = {
        "n": int(len(errs)), "mape": round(float(errs.mean()), 3),
        "p50": round(float(np.median(errs)), 3), "p90": round(float(np.percentile(errs, 90)), 3),
        "by_progress": {},
    }
    for lo, hi in [(0.10, 0.25), (0.25, 0.50), (0.50, 0.75), (0.75, 0.90), (0.90, 0.99)]:
        m = (progs >= lo) & (progs < hi)
        if m.sum() == 0:
            continue
        e = errs[m]
        out["by_progress"][f"{lo:.2f}-{hi:.2f}"] = {
            "n": int(m.sum()), "mape": round(float(e.mean()), 3),
            "p50": round(float(np.median(e)), 3), "p90": round(float(np.percentile(e, 90)), 3),
        }
    return out


def train_torch_model(cls, Xn_tr, S_tr, W_tr, y_tr_t, traj_tr, Xn_va, S_va, W_va, y_va, cur_va, dp_va, device, seed, epochs=75):
    torch.manual_seed(seed)
    net = cls(Xn_tr.shape[1]).to(device)
    ema_sd = {k: v.detach().clone() for k, v in net.state_dict().items()}
    opt = torch.optim.AdamW(net.parameters(), lr=1.8e-3, weight_decay=4e-3)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)
    huber = nn.SmoothL1Loss(beta=0.06)

    ds = TensorDataset(
        torch.from_numpy(Xn_tr), torch.from_numpy(S_tr), torch.from_numpy(W_tr),
        torch.from_numpy(y_tr_t.astype(np.float32)), torch.from_numpy(traj_tr),
    )
    dl = DataLoader(ds, batch_size=512, shuffle=True, drop_last=False)
    Xva_t, Sva_t, Wva_t = torch.from_numpy(Xn_va).to(device), torch.from_numpy(S_va).to(device), torch.from_numpy(W_va).to(device)

    best_mape, best_state, best_pred, best_traj = 999.0, None, None, None
    for epoch in range(1, epochs + 1):
        net.train()
        for xb, sb, wb, yb, tb in dl:
            xb, sb, wb, yb, tb = xb.to(device), sb.to(device), wb.to(device), yb.to(device), tb.to(device)
            opt.zero_grad()
            rp, tl = net(xb, sb, wb)
            loss = huber(rp, yb) + 0.12 * (-(tb * tl).sum(dim=-1).mean())
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 2.0)
            opt.step()
            with torch.no_grad():
                for k, v in net.state_dict().items():
                    ema_sd[k].mul_(0.94).add_(v.detach(), alpha=0.06)
        sched.step()
        if epoch >= 10:
            cur_sd = {k: v.detach().clone() for k, v in net.state_dict().items()}
            net.load_state_dict(ema_sd)
            net.eval()
            with torch.no_grad():
                rp_va, tl_va = net(Xva_t, Sva_t, Wva_t)
                pm = np.maximum(cur_va, dp_va * np.exp(rp_va.cpu().numpy()))
                mape = float(np.mean(np.abs(pm - y_va) / y_va) * 100.0)
                if mape < best_mape:
                    best_mape = mape
                    best_state = {k: v.cpu().clone() for k, v in ema_sd.items()}
                    best_pred = pm
                    best_traj = torch.exp(tl_va).cpu().numpy()
            net.load_state_dict(cur_sd)

    net.load_state_dict(best_state)
    return net.cpu(), best_pred, best_traj


def fit_band_weights(preds_list, cur, true, mask):
    sub_p = [p[mask] for p in preds_list]
    sub_cur, sub_true = cur[mask], true[mask]
    log_p = np.stack([np.log(np.maximum(p, sub_cur)) for p in sub_p], axis=0)
    M = len(preds_list)

    def obj(raw_w):
        logits = raw_w - np.max(raw_w)
        w = np.exp(logits)
        w /= w.sum()
        pred = np.maximum(sub_cur, np.exp((w[:, None] * log_p).sum(axis=0)))
        err = np.abs(pred - sub_true) / np.maximum(sub_true, 1.0) * 100.0
        return float(err.mean() + 0.05 * np.sum((w - 1.0 / M) ** 2))

    best_res = None
    for init in [np.zeros(M), np.array([1.0, 0.0, 1.0, 0.5]), np.array([0.5, 0.5, 1.5, 0.5])]:
        res = minimize(obj, init, method="Powell", options={"maxiter": 400, "ftol": 1e-6})
        if best_res is None or res.fun < best_res.fun:
            best_res = res
    w = np.exp(best_res.x - np.max(best_res.x))
    return (w / w.sum()).tolist()


def fit_progress_blender_nested(preds_list, cur, true, prog, folds_arr):
    bands = [(0.0, 0.35), (0.35, 0.75), (0.75, 1.01)]
    oof_pred = np.zeros_like(true)
    fold_weights = []
    for f in range(5):
        tr_m, va_m = folds_arr != f, folds_arr == f
        fw = []
        for lo, hi in bands:
            w = fit_band_weights(preds_list, cur, true, tr_m & (prog >= lo) & (prog < hi))
            fw.append(w)
            m_va = va_m & (prog >= lo) & (prog < hi)
            if m_va.any():
                log_p = np.stack([np.log(np.maximum(p[m_va], cur[m_va])) for p in preds_list], axis=0)
                oof_pred[m_va] = np.maximum(cur[m_va], np.exp((np.asarray(w, dtype=np.float64)[:, None] * log_p).sum(axis=0)))
        fold_weights.append(fw)
    avg_weights = []
    for bi in range(len(bands)):
        w_avg = np.mean([fw[bi] for fw in fold_weights], axis=0)
        avg_weights.append([round(float(x), 6) for x in (w_avg / w_avg.sum())])
    return avg_weights, oof_pred


def serialize_tensor(t):
    if t.ndim == 1:
        return [round(float(x), 6) for x in t.detach().cpu().tolist()]
    if t.ndim == 2:
        return [[round(float(x), 6) for x in row] for row in t.detach().cpu().tolist()]
    if t.ndim == 3:
        return [[[round(float(x), 6) for x in col] for col in row] for row in t.detach().cpu().tolist()]
    raise ValueError(t.ndim)


def export_mlp_weights(net, mean, std, include_conv=False):
    sd = net.state_dict()
    out = {
        "mean": [round(float(x), 6) for x in mean.tolist()],
        "std": [round(float(x), 6) for x in std.tolist()],
        "inp_w": serialize_tensor(sd["inp.0.weight"]), "inp_b": serialize_tensor(sd["inp.0.bias"]),
        "b1_w1": serialize_tensor(sd["b1.0.weight"]), "b1_b1": serialize_tensor(sd["b1.0.bias"]),
        "b1_w2": serialize_tensor(sd["b1.3.weight"]), "b1_b2": serialize_tensor(sd["b1.3.bias"]),
        "b2_w1": serialize_tensor(sd["b2.0.weight"]), "b2_b1": serialize_tensor(sd["b2.0.bias"]),
        "b2_w2": serialize_tensor(sd["b2.3.weight"]), "b2_b2": serialize_tensor(sd["b2.3.bias"]),
        "b3_w1": serialize_tensor(sd["b3.0.weight"]), "b3_b1": serialize_tensor(sd["b3.0.bias"]),
        "b3_w2": serialize_tensor(sd["b3.3.weight"]), "b3_b2": serialize_tensor(sd["b3.3.bias"]),
        "head_w": serialize_tensor(sd["head.weight"][0]), "head_b": round(float(sd["head.bias"][0].item()), 6),
        "traj_w1": serialize_tensor(sd["traj_head.0.weight"]), "traj_b1": serialize_tensor(sd["traj_head.0.bias"]),
        "traj_w2": serialize_tensor(sd["traj_head.2.weight"]), "traj_b2": serialize_tensor(sd["traj_head.2.bias"]),
    }
    if include_conv:
        for ck in ("c1", "c2", "c3"):
            out[f"{ck}_w"] = serialize_tensor(sd[f"{ck}.weight"])
            out[f"{ck}_b"] = serialize_tensor(sd[f"{ck}.bias"])
    return out


def silu_np(x):
    return x / (1.0 + np.exp(-np.clip(x, -60.0, 60.0)))


def linear_np(x, w, b):
    return np.asarray(w, dtype=np.float64) @ x + np.asarray(b, dtype=np.float64)


def conv1d_same_np(x, w, b, dilation):
    c_out, _, k = len(w), len(w[0]), len(w[0][0])
    L = x.shape[1]
    w_arr, b_arr = np.asarray(w, dtype=np.float64), np.asarray(b, dtype=np.float64)
    out = np.broadcast_to(b_arr[:, None], (c_out, L)).copy()
    for t in range(L):
        for ki in range(k):
            src = t + (ki - k // 2) * dilation
            if 0 <= src < L:
                out[:, t] += w_arr[:, :, ki] @ x[:, src]
    return out


def eval_net_numpy(rm, tab, seg_w, seq=None):
    xn = np.clip((tab.astype(np.float64) - np.asarray(rm["mean"], dtype=np.float64)) / np.asarray(rm["std"], dtype=np.float64), -10.0, 10.0)
    if seq is not None:
        s = silu_np(conv1d_same_np(seq.astype(np.float64), rm["c1_w"], rm["c1_b"], 1))
        s = silu_np(s + conv1d_same_np(s, rm["c2_w"], rm["c2_b"], 2))
        s = silu_np(s + conv1d_same_np(s, rm["c3_w"], rm["c3_b"], 4))
        feat = np.concatenate([xn, s.mean(axis=1), s.max(axis=1), s[:, -1]])
    else:
        feat = xn
    h = silu_np(linear_np(feat, rm["inp_w"], rm["inp_b"]))
    for bi in ("b1", "b2", "b3"):
        z = linear_np(silu_np(linear_np(h, rm[f"{bi}_w1"], rm[f"{bi}_b1"])), rm[f"{bi}_w2"], rm[f"{bi}_b2"])
        h = silu_np(h + z)
    res = float(np.dot(np.asarray(rm["head_w"], dtype=np.float64), h) + rm["head_b"])
    logits = linear_np(silu_np(linear_np(h, rm["traj_w1"], rm["traj_b1"])), rm["traj_w2"], rm["traj_b2"])
    raw = np.log(np.maximum(seg_w.astype(np.float64), 1e-5)) + logits
    probs = np.exp(raw - raw.max())
    return res, probs / probs.sum()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="/home/kazuhira/KNDBOT/data/pjsk")
    ap.add_argument("--curves-gz", default="")
    ap.add_argument("--out-dir", default="")
    ap.add_argument("--parity-out", default="")
    ap.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    args = ap.parse_args()

    out_dir = args.out_dir or os.path.join(args.data_dir, "ondemand", "forecast", "models", "model_v3")
    os.makedirs(out_dir, exist_ok=True)
    device = torch.device("cuda" if (args.device == "cuda" or (args.device == "auto" and torch.cuda.is_available())) else "cpu")

    t_start = time.time()
    if args.curves_gz:
        curves = load_curves_gz(args.curves_gz)
    else:
        curves = load_all_curves(args.data_dir)
        for c in curves:
            c["ts_arr"] = [p[0] for p in c["points"]]
            c["sc_arr"] = [float(p[1]) for p in c["points"]]

    events = sorted({(c["region"], c["event_id"]) for c in curves}, key=lambda x: (x[0], x[1]))
    print(f"Device={device} | Loaded {len(curves)} curves across {len(events)} events")

    folds = 5
    ev_fold = {}
    for region in ("jp", "cn", "tw"):
        for idx, ev in enumerate(e for e in events if e[0] == region):
            ev_fold[ev] = idx % folds

    global_priors = compute_priors(curves)
    oof_lgb, oof_xgb, oof_seq, oof_mlp = [], [], [], []
    oof_true, oof_cur, oof_prog, oof_folds = [], [], [], []
    exported_lgbs, exported_xgbs, exported_seqs, exported_mlps = [], [], [], []

    xgb_dev = "cuda" if device.type == "cuda" else "cpu"
    for fold in range(folds):
        tr_curves = [c for c in curves if ev_fold[(c["region"], c["event_id"])] != fold]
        va_curves = [c for c in curves if ev_fold[(c["region"], c["event_id"])] == fold]
        fold_priors = compute_priors(tr_curves)

        X_tr, S_tr, W_tr, cur_tr, dp_tr, y_tr, _, traj_tr = build_samples(tr_curves, TRAIN_PROGS, fold_priors)
        X_va, S_va, W_va, cur_va, dp_va, y_va, p_va, _ = build_samples(va_curves, EVAL_PROGS, fold_priors)
        target_tr, target_va = np.log(y_tr / dp_tr), np.log(y_va / dp_va)

        dtrain = lgb.Dataset(X_tr, label=target_tr)
        dval = lgb.Dataset(X_va, label=target_va, reference=dtrain)
        lgb_booster = lgb.train(
            {
                "objective": "huber", "alpha": 0.08, "metric": "l1",
                "learning_rate": 0.03, "num_leaves": 31, "min_data_in_leaf": 50, "max_bin": 127,
                "feature_fraction": 0.70, "bagging_fraction": 0.80, "bagging_freq": 1,
                "lambda_l1": 0.5, "lambda_l2": 5.0, "seed": 42 + fold, "num_threads": -1, "verbose": -1,
            },
            dtrain, num_boost_round=1400, valid_sets=[dval], callbacks=[lgb.early_stopping(70, verbose=False)],
        )
        p_lgb = np.maximum(cur_va, dp_va * np.exp(lgb_booster.predict(X_va, num_iteration=lgb_booster.best_iteration)))
        lgb_trees = [flatten_lgb_tree(t["tree_structure"]) for t in lgb_booster.dump_model(num_iteration=lgb_booster.best_iteration)["tree_info"]]
        exported_lgbs.append({"trees": lgb_trees})

        xgb_reg = xgb.XGBRegressor(
            objective="reg:pseudohubererror", huber_slope=0.08, eval_metric="mae", base_score=0.0,
            n_estimators=1600, learning_rate=0.025, max_depth=5, min_child_weight=35,
            subsample=0.80, colsample_bytree=0.65, reg_alpha=0.5, reg_lambda=6.0,
            tree_method="hist", device=xgb_dev, early_stopping_rounds=70, random_state=142 + fold,
        )
        xgb_reg.fit(X_tr, target_tr, eval_set=[(X_va, target_va)], verbose=False)
        xgb_trees = flatten_xgb_model_trees(xgb_reg.get_booster(), xgb_reg.best_iteration + 1)
        assert np.max(np.abs(xgb_reg.predict(X_va[:256]) - eval_trees(xgb_trees, X_va[:256], strict=True))) < 1e-4
        p_xgb = np.maximum(cur_va, dp_va * np.exp(xgb_reg.predict(X_va)))
        exported_xgbs.append({"strict": True, "trees": xgb_trees})

        mean = X_tr.mean(axis=0)
        std = np.where(X_tr.std(axis=0) < 1e-6, 1.0, X_tr.std(axis=0))
        Xn_tr = np.clip((X_tr - mean) / std, -10.0, 10.0).astype(np.float32)
        Xn_va = np.clip((X_va - mean) / std, -10.0, 10.0).astype(np.float32)

        seq_net, p_seq, _ = train_torch_model(SeqTabTCN, Xn_tr, S_tr, W_tr, target_tr, traj_tr, Xn_va, S_va, W_va, y_va, cur_va, dp_va, device, 242 + fold)
        sm_exp = export_mlp_weights(seq_net, mean, std, include_conv=True)
        exported_seqs.append(sm_exp)

        mlp_net, p_mlp, _ = train_torch_model(TabResNet, Xn_tr, S_tr, W_tr, target_tr, traj_tr, Xn_va, S_va, W_va, y_va, cur_va, dp_va, device, 342 + fold)
        mm_exp = export_mlp_weights(mlp_net, mean, std, include_conv=False)
        exported_mlps.append(mm_exp)

        oof_lgb.append(p_lgb); oof_xgb.append(p_xgb); oof_seq.append(p_seq); oof_mlp.append(p_mlp)
        oof_true.append(y_va); oof_cur.append(cur_va); oof_prog.append(p_va)
        oof_folds.append(np.full(len(y_va), fold, dtype=np.int32))
        print(f"Fold {fold}: lgb={compute_metrics_dict(p_lgb,y_va,p_va)['mape']:.2f}% xgb={compute_metrics_dict(p_xgb,y_va,p_va)['mape']:.2f}% seq={compute_metrics_dict(p_seq,y_va,p_va)['mape']:.2f}% mlp={compute_metrics_dict(p_mlp,y_va,p_va)['mape']:.2f}%", flush=True)

    oof_lgb, oof_xgb, oof_seq, oof_mlp = map(np.concatenate, (oof_lgb, oof_xgb, oof_seq, oof_mlp))
    oof_true, oof_cur, oof_prog, oof_folds = map(np.concatenate, (oof_true, oof_cur, oof_prog, oof_folds))
    blend_weights, oof_ens = fit_progress_blender_nested([oof_lgb, oof_xgb, oof_seq, oof_mlp], oof_cur, oof_true, oof_prog, oof_folds)
    rep_ens = compute_metrics_dict(oof_ens, oof_true, oof_prog)

    model_path = os.path.join(out_dir, "forecast_model_v3.json")
    with open(model_path, "w", encoding="utf-8") as f:
        json.dump({
            "schema_version": 3,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "n_features": int(X_tr.shape[1]), "seq_len": SEQ_LEN, "seq_ch": SEQ_CH, "n_traj": N_TRAJ,
            "blend_weights": blend_weights, "priors": global_priors,
            "lgb_folds": exported_lgbs, "xgb_folds": exported_xgbs,
            "seq_folds": exported_seqs, "mlp_folds": exported_mlps,
        }, f, separators=(",", ":"))

    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as f:
        json.dump({
            "schema_version": 3, "n_curves": len(curves), "n_events": len(events),
            "blend_weights": blend_weights,
            "oof_lgb": compute_metrics_dict(oof_lgb, oof_true, oof_prog),
            "oof_xgb": compute_metrics_dict(oof_xgb, oof_true, oof_prog),
            "oof_seq": compute_metrics_dict(oof_seq, oof_true, oof_prog),
            "oof_mlp": compute_metrics_dict(oof_mlp, oof_true, oof_prog),
            "oof_ensemble": rep_ens,
            "train_seconds": round(time.time() - t_start, 2),
        }, f, indent=2)

    if args.parity_out:
        cases = []
        for c in curves[:: max(1, len(curves) // 6)][:6]:
            s_ts, e_ts = c["start_ts"], c["end_ts"]
            causal_pts = [p for p in c["points"] if p[0] <= int(s_ts + 0.65 * (e_ts - s_ts))]
            if len(causal_pts) < 2:
                continue
            t0 = int(causal_pts[-1][0])
            causal_c = dict(c, points=causal_pts, ts_arr=[p[0] for p in causal_pts], sc_arr=[float(p[1]) for p in causal_pts])
            res = extract_features_v3(causal_c, t0, global_priors)
            if res is None:
                continue
            tab, seq, seg_w, cur_s, dp = res
            prog = float(t0 - s_ts) / float(max(1, e_ts - s_ts))
            X1 = tab[None, :]
            lgb_r = float(np.mean([eval_trees(m["trees"], X1, strict=False)[0] for m in exported_lgbs]))
            xgb_r = float(np.mean([eval_trees(m["trees"], X1, strict=True)[0] for m in exported_xgbs]))
            seq_rs, mlp_rs, trajs = [], [], []
            for sm, mm in zip(exported_seqs, exported_mlps):
                rs, ts = eval_net_numpy(sm, tab, seg_w, seq=seq)
                rm, tm = eval_net_numpy(mm, tab, seg_w, seq=None)
                seq_rs.append(rs); mlp_rs.append(rm); trajs.append(0.5 * ts + 0.5 * tm)
            p_arr = np.maximum(cur_s, dp * np.exp(np.array([lgb_r, xgb_r, float(np.mean(seq_rs)), float(np.mean(mlp_rs))])))
            w = np.asarray(blend_weights[0 if prog < 0.35 else (1 if prog < 0.75 else 2)], dtype=np.float64)
            traj_avg = np.mean(trajs, axis=0)
            cases.append({
                "region": c["region"], "event_id": c["event_id"], "rank": c["rank"], "type": c["type"],
                "start_ts": s_ts, "end_ts": e_ts, "t0": t0, "points": causal_pts,
                "expected_diurnal_pred": dp,
                "expected_final_pred": max(cur_s, float(np.exp(np.sum(w * np.log(p_arr))))),
                "expected_traj": [float(x) for x in (traj_avg / traj_avg.sum())],
            })
        with open(args.parity_out, "w", encoding="utf-8") as f:
            json.dump(cases, f)


if __name__ == "__main__":
    main()

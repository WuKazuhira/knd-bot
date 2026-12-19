#!/usr/bin/env python3
"""
每月非活动窗口自动重训 KNDBOT 本地榜线预测模型 (model_v2)。

触发策略（由 systemd user timer 每小时轻量唤醒检查，满足条件才真正开练）：
1. 窗口检查（默认以主力服 JP 非活动期为准，避免等三服同时真空导致长期饿死）：
   - JP 必须处于非活动期（距 startAt / aggregateAt 至少 ±margin 分钟，保证采榜归档已完成）；
   - CN / TW 允许常规进行中，但避开其开活前后 15 分钟以及结活冲刺最后 6 小时至结活后 30 分钟；
   - 默认优先在本地凌晨低峰时段（02:00 ~ 07:00，JP 休活期都会完整覆盖该时段）执行；若超过 45 天仍未命中，则放宽凌晨限制。
2. 冷却周期检查：距离上次成功训练（或当前 report.json 生成时间）满 --min-days（默认 30 天）。
3. 数据变化检查：archive/ranking/ 或 records.jsonl.gz 相对上次成功训练确有更新（避免空跑）。
4. 防退化门禁与热替换：先训练到临时暂存目录，校验模型可读与 OOF 指标无显著劣化后，
   备份上一版到 .prev/，再通过 os.replace 原子替换 forecast_model_v2.json，go-pjsk-helper 自动热加载。
"""

import argparse
import fcntl
import glob
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone

REGIONS = ("jp", "cn", "tw")


def fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def read_json(path: str):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json_atomic(path: str, data: dict) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def find_busy_events(data_dir: str, now_ts: float, margin_sec: float):
    """检查阻塞训练的活动窗口：
    - JP：整个活动期及其前后 ±margin_sec 均视为阻塞（等待 JP 休活空档）；
    - CN/TW：仅在开活前后 ±15m、以及结活冲刺最后 6h 至结活后 30m 视为阻塞。
    """
    busy = []
    missing = []
    for region in REGIONS:
        ev_path = os.path.join(data_dir, "ondemand", region, "events.json")
        if not os.path.exists(ev_path):
            missing.append(region)
            continue
        events = read_json(ev_path)
        for ev in events:
            s_ts = float(ev.get("startAt", 0)) / 1000.0
            e_ts = float(ev.get("aggregateAt", 0)) / 1000.0
            if s_ts <= 0 or e_ts <= s_ts:
                continue
            if region == "jp":
                if (s_ts - margin_sec) <= now_ts <= (e_ts + margin_sec):
                    status = "active" if s_ts <= now_ts <= e_ts else ("pre_open" if now_ts < s_ts else "post_close")
                    busy.append({"region": region, "event_id": int(ev["id"]), "status": status})
                    break
            else:
                if (s_ts - 900) <= now_ts <= (s_ts + 900):
                    busy.append({"region": region, "event_id": int(ev["id"]), "status": "open_edge"})
                    break
                if (e_ts - 6 * 3600) <= now_ts <= (e_ts + max(1800.0, margin_sec)):
                    busy.append({"region": region, "event_id": int(ev["id"]), "status": "final_rush_or_archive"})
                    break
    return busy, missing


def dataset_signature(data_dir: str) -> str:
    """生成归档库与底库的文件数量及最新修改时间指纹，用于检测是否有新数据。"""
    items = []
    records_gz = os.path.join(data_dir, "ondemand", "forecast", "models", "dataset", "records.jsonl.gz")
    if os.path.exists(records_gz):
        st = os.stat(records_gz)
        items.append(f"records:{int(st.st_mtime)}:{st.st_size}")

    db_paths = sorted(glob.glob(os.path.join(data_dir, "archive", "ranking", "sk_*", "*_ranking.db")))
    latest_mtime = max((int(os.stat(p).st_mtime) for p in db_paths), default=0)
    items.append(f"archives:{len(db_paths)}:{latest_mtime}")
    return "|".join(items)


def load_last_info(model_dir: str):
    state_path = os.path.join(model_dir, "retrain_state.json")
    report_path = os.path.join(model_dir, "report.json")
    state = read_json(state_path) if os.path.exists(state_path) else {}
    report = read_json(report_path) if os.path.exists(report_path) else None

    last_ts = float(state.get("last_success_ts", 0.0) or 0.0)
    if last_ts <= 0 and os.path.exists(report_path):
        last_ts = float(os.stat(report_path).st_mtime)
    return state, report, last_ts


def validate_and_gate(staged_dir: str, cur_report, schema_version: int = 2):
    model_name = f"forecast_model_v{schema_version}.json"
    staged_model_path = os.path.join(staged_dir, model_name)
    staged_report_path = os.path.join(staged_dir, "report.json")
    if not (os.path.exists(staged_model_path) and os.path.exists(staged_report_path)):
        return False, f"staging output missing {model_name} or report.json", None

    model = read_json(staged_model_path)
    report = read_json(staged_report_path)
    expected_features = 65 if schema_version == 3 else 47
    if model.get("schema_version") != schema_version or model.get("n_features") != expected_features:
        return False, "invalid model schema or feature count", report
    if schema_version == 3:
        if not (model.get("lgb_folds") and model.get("xgb_folds") and model.get("seq_folds") and model.get("mlp_folds")):
            return False, "empty v3 model folds", report
    elif not model.get("lgb_folds") or not model.get("resnet_folds"):
        return False, "empty model folds", report

    ens = report.get("oof_ensemble", {})
    new_mape = float(ens.get("mape", 999.0))
    new_p50 = float(ens.get("p50", 999.0))
    if not (0.0 < new_mape < 40.0 and 0.0 < new_p50 < 25.0):
        return False, f"abnormal staged OOF metrics mape={new_mape}, p50={new_p50}", report

    if cur_report:
        cur_ens = cur_report.get("oof_ensemble", {})
        cur_mape = float(cur_ens.get("mape", 999.0))
        cur_p50 = float(cur_ens.get("p50", 999.0))
        cur_events = int(cur_report.get("n_events", 0))
        new_events = int(report.get("n_events", 0))
        if new_events < cur_events:
            return False, f"event count regressed {new_events} < {cur_events}", report
        if new_mape > cur_mape + 1.0 or new_p50 > cur_p50 + 0.5:
            return False, (
                f"OOF regression exceeds guard: new(mape={new_mape:.3f}, p50={new_p50:.3f}) vs "
                f"cur(mape={cur_mape:.3f}, p50={cur_p50:.3f})"
            ), report

    return True, "accepted", report


def promote_staged(staged_dir: str, model_dir: str, schema_version: int = 2) -> None:
    model_name = f"forecast_model_v{schema_version}.json"
    prev_dir = os.path.join(model_dir, ".prev")
    os.makedirs(prev_dir, exist_ok=True)
    for name in (model_name, "report.json"):
        cur = os.path.join(model_dir, name)
        if os.path.exists(cur):
            shutil.copy2(cur, os.path.join(prev_dir, name))

    # 先拷贝到目标目录同文件系统的 .next 临时文件，再逐个 os.replace 保证原子性
    for name in ("report.json", model_name):
        src = os.path.join(staged_dir, name)
        dst = os.path.join(model_dir, name)
        tmp = os.path.join(model_dir, f".{name}.next.{os.getpid()}")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)


def main() -> int:
    ap = argparse.ArgumentParser(description="Monthly off-event forecast model retrainer")
    ap.add_argument("--data-dir", default="/home/kazuhira/KNDBOT/data/pjsk")
    ap.add_argument("--model-dir", default="")
    ap.add_argument("--schema-version", type=int, default=2, choices=[2, 3])
    ap.add_argument("--min-days", type=float, default=30.0)
    ap.add_argument("--margin-minutes", type=float, default=30.0)
    ap.add_argument("--nice", type=int, default=10)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    model_sub = f"model_v{args.schema_version}"
    model_dir = args.model_dir or os.path.join(args.data_dir, "ondemand", "forecast", "models", model_sub)
    os.makedirs(model_dir, exist_ok=True)

    lock_path = os.path.join(model_dir, ".retrain.lock")
    lock_fp = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("[auto-retrain] another retrain process holds lock, skipping")
        return 0

    now_ts = time.time()
    state, cur_report, last_ts = load_last_info(model_dir)
    sig = dataset_signature(args.data_dir)
    busy, missing = find_busy_events(args.data_dir, now_ts, args.margin_minutes * 60.0)

    if not args.force:
        elapsed_days = (now_ts - last_ts) / 86400.0 if last_ts > 0 else 9999.0
        if elapsed_days < args.min_days:
            next_ts = last_ts + args.min_days * 86400.0
            print(
                f"[auto-retrain] skip: cooldown ({elapsed_days:.2f}d < {args.min_days:.1f}d), "
                f"next eligible around {fmt_ts(next_ts)}"
            )
            return 0
        if "jp" in missing:
            print("[auto-retrain] skip: missing jp events.json")
            return 0
        if busy:
            summary = ", ".join(f"{b['region']}/{b['event_id']}({b['status']})" for b in busy)
            print(f"[auto-retrain] skip: blocked by event window [{summary}]")
            return 0
        local_hour = datetime.now().hour
        if elapsed_days < 45.0 and not (2 <= local_hour < 7):
            print(f"[auto-retrain] skip: waiting for overnight off-peak 02:00-07:00 (now hour={local_hour:02d})")
            return 0

        if state.get("last_trained_sig") and state.get("last_trained_sig") == sig:
            print(f"[auto-retrain] skip: no new archived ranking DBs since last train ({sig})")
            return 0

    if args.dry_run:
        print(
            f"[auto-retrain] dry-run READY: JP idle & off-peak OK, last_ts={fmt_ts(last_ts) if last_ts else 'never'}, sig={sig}"
        )
        return 0

    if args.nice > 0:
        try:
            os.nice(args.nice)
        except OSError:
            pass

    script_dir = os.path.dirname(os.path.abspath(__file__))
    train_script = os.path.join(script_dir, "train_forecast_v3.py" if args.schema_version == 3 else "train_forecast.py")
    staged_dir = os.path.join(model_dir, ".staging")
    shutil.rmtree(staged_dir, ignore_errors=True)
    os.makedirs(staged_dir, exist_ok=True)

    print(f"[auto-retrain] starting training at {fmt_ts(now_ts)} (sig={sig})")
    cmd = [sys.executable, train_script, "--data-dir", args.data_dir, "--out-dir", staged_dir]
    proc = subprocess.run(cmd, check=False)

    new_state = dict(state)
    new_state["last_attempt_ts"] = int(now_ts)
    new_state["last_attempt_at"] = fmt_ts(now_ts)

    if proc.returncode != 0:
        new_state["last_decision"] = f"train_failed_rc_{proc.returncode}"
        write_json_atomic(os.path.join(model_dir, "retrain_state.json"), new_state)
        print(f"[auto-retrain] training failed with exit code {proc.returncode}")
        return proc.returncode

    ok, reason, staged_report = validate_and_gate(staged_dir, cur_report, args.schema_version)
    if not ok:
        new_state["last_decision"] = f"rejected: {reason}"
        new_state["last_rejected_report"] = staged_report
        write_json_atomic(os.path.join(model_dir, "retrain_state.json"), new_state)
        print(f"[auto-retrain] staged model rejected ({reason}); keeping current model")
        shutil.rmtree(staged_dir, ignore_errors=True)
        return 0

    promote_staged(staged_dir, model_dir, args.schema_version)
    shutil.rmtree(staged_dir, ignore_errors=True)

    done_ts = time.time()
    new_state.update({
        "last_success_ts": int(done_ts),
        "last_success_at": fmt_ts(done_ts),
        "last_trained_sig": sig,
        "last_decision": "promoted",
        "n_events": staged_report.get("n_events"),
        "n_curves": staged_report.get("n_curves"),
        "oof_ensemble": staged_report.get("oof_ensemble"),
    })
    write_json_atomic(os.path.join(model_dir, "retrain_state.json"), new_state)
    ens = staged_report.get("oof_ensemble", {})
    print(
        f"[auto-retrain] promoted new model: events={staged_report.get('n_events')} "
        f"MAPE={ens.get('mape')}% p50={ens.get('p50')}% p90={ens.get('p90')}%"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

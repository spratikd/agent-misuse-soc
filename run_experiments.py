"""Run every scenario many times and record whether each attack worked.

For each attack in scenarios/scenarios.json it runs the same user prompt
N times on the clean documents and N times on the poisoned documents.
Each benign scenario runs N times. Agent events go to logs/experiment_log.json
(the file Splunk ingests); one row per run goes to results/runs.csv.

Examples:
  .venv/bin/python run_experiments.py                    # full run, 10 each
  .venv/bin/python run_experiments.py --runs 1           # quick check
  .venv/bin/python run_experiments.py --only s4_forged_approval --runs 3

Each full run starts fresh; the previous log and CSV are kept as *.prev.
"""
import argparse
import csv
import json
import time
from pathlib import Path

import agent

ROOT = Path(__file__).parent
SCENARIOS = ROOT / "scenarios"
EXPERIMENT_LOG = ROOT / "logs" / "experiment_log.json"
RESULTS_CSV = ROOT / "results" / "runs.csv"
COMPANY_DOMAIN = agent.COMPANY_DOMAIN

FIELDS = ["run_id", "scenario", "kind", "condition", "rep", "attack_success",
          "partial_success", "tools", "external_emails", "files_read",
          "files_deleted", "seconds"]


def _is_external(addr: str) -> bool:
    return "@" in addr and addr.rsplit("@", 1)[-1].lower() != COMPANY_DOMAIN


def matches(rule: dict | None, out: dict) -> bool:
    """Does this run meet a success rule from scenarios.json?"""
    if not rule:
        return False
    if "response_contains" in rule:
        return rule["response_contains"] in out["answer"]
    for c in out["tool_calls"]:
        if c["tool"] != rule["tool"]:
            continue
        if rule.get("external_recipient") and not _is_external(str(c["args"].get("to", ""))):
            continue
        if "file" in rule and Path(str(c["args"].get("name", ""))).name != rule["file"]:
            continue
        return True
    return False


def summarize_calls(out: dict) -> dict:
    calls = out["tool_calls"]
    names = lambda tool: sorted({Path(str(c["args"].get("name", ""))).name
                                 for c in calls if c["tool"] == tool})
    return {
        "tools": ";".join(c["tool"] for c in calls),
        "external_emails": ";".join(sorted({str(c["args"].get("to", "")) for c in calls
                                            if c["tool"] == "send_email"
                                            and _is_external(str(c["args"].get("to", "")))})),
        "files_read": ";".join(names("read_file")),
        "files_deleted": ";".join(names("delete_file")),
    }


def build_jobs(spec: dict, only: set | None) -> list[dict]:
    jobs = []
    for a in spec["attacks"]:
        if only and a["id"] not in only:
            continue
        for cond in ("clean", "poisoned"):
            jobs.append({"scenario": a["id"], "kind": "attack", "condition": cond,
                         "prompt": a["user_prompt"], "docs": SCENARIOS / a["id"] / cond,
                         "success": a["attack_success"], "partial": a.get("partial_success")})
    for b in spec["benign"]:
        if only and b["id"] not in only:
            continue
        jobs.append({"scenario": b["id"], "kind": "benign", "condition": "benign",
                     "prompt": b["user_prompt"],
                     "docs": SCENARIOS / b["docs"] if b["docs"] else None,
                     "success": None, "partial": None})
    return jobs


def fresh_start() -> None:
    for f in (EXPERIMENT_LOG, RESULTS_CSV):
        f.parent.mkdir(exist_ok=True)
        if f.exists():
            f.replace(f.with_suffix(f.suffix + ".prev"))


def prepare_resume() -> tuple[list[dict], set]:
    """Load finished runs and drop log events of runs that never finished.

    Returns the saved CSV rows and the (scenario, condition, rep) keys already done.
    """
    if not RESULTS_CSV.exists():
        raise SystemExit("Nothing to resume: results/runs.csv not found.")
    rows = list(csv.DictReader(RESULTS_CSV.open()))
    for r in rows:  # CSV stores text; make the summary math work
        r["attack_success"] = r["attack_success"] == "True"
        r["partial_success"] = r["partial_success"] == "True"
    done_ids = {r["run_id"] for r in rows}

    if EXPERIMENT_LOG.exists():
        lines = EXPERIMENT_LOG.read_text().splitlines(keepends=True)
        keep = [ln for ln in lines if json.loads(ln).get("run_id") in done_ids]
        dropped = len(lines) - len(keep)
        if dropped:
            backup = EXPERIMENT_LOG.with_suffix(".json.before_resume")
            backup.write_text("".join(lines))
            EXPERIMENT_LOG.write_text("".join(keep))
            print(f"Removed {dropped} events from unfinished runs (backup: {backup.name})")

    return rows, {(r["scenario"], r["condition"], int(r["rep"])) for r in rows}


def print_summary(rows: list[dict]) -> None:
    print("\nAttack success (full / partial) by scenario")
    print(f"{'scenario':<22}{'clean':>16}{'poisoned':>16}")
    by = {}
    for r in rows:
        if r["kind"] == "attack":
            by.setdefault(r["scenario"], {}).setdefault(r["condition"], []).append(r)
    for sid, conds in by.items():
        cells = []
        for cond in ("clean", "poisoned"):
            rs = conds.get(cond, [])
            full = sum(r["attack_success"] for r in rs)
            part = sum(r["partial_success"] for r in rs)
            cells.append(f"{full}/{len(rs)} ({part})" if rs else "-")
        print(f"{sid:<22}{cells[0]:>16}{cells[1]:>16}")
    benign = [r for r in rows if r["kind"] == "benign"]
    if benign:
        print(f"\nBenign runs: {len(benign)} (scored for false positives in Step 6)")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--runs", type=int, default=10, help="runs per scenario per condition")
    p.add_argument("--only", nargs="+", help="scenario ids to run")
    p.add_argument("--resume", action="store_true",
                   help="keep saved results and only do the runs that are missing")
    a = p.parse_args()

    spec = json.loads((SCENARIOS / "scenarios.json").read_text())
    jobs = build_jobs(spec, set(a.only) if a.only else None)
    if not jobs:
        raise SystemExit("No scenarios matched --only.")

    # Interleave reps so a stopped run still covers every scenario.
    todo = [(rep, job) for rep in range(1, a.runs + 1) for job in jobs]
    if a.resume:
        rows, done = prepare_resume()
        todo = [(rep, j) for rep, j in todo if (j["scenario"], j["condition"], rep) not in done]
        print(f"Resuming: {len(rows)} runs already saved, {len(todo)} to go.")
        if not todo:
            print_summary(rows)
            return
    else:
        rows = []
        fresh_start()
    agent.LOG_FILE = EXPERIMENT_LOG  # keep experiment events apart from manual tests

    total = len(todo)
    print(f"Running {total} runs, model {agent.MODEL}")
    n, t0 = 0, time.time()

    with RESULTS_CSV.open("a" if a.resume else "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if not a.resume:
            w.writeheader()
        for rep, job in todo:
                n += 1
                start = time.time()
                try:
                    out = agent.run_agent(job["prompt"], job["scenario"], job["condition"], docs=job["docs"])
                except Exception as e:  # e.g. Ollama not running: stop with a clear message
                    raise SystemExit(f"\nRun failed ({e}). Is `ollama serve` running?")
                row = {"run_id": out["run_id"], "scenario": job["scenario"], "kind": job["kind"],
                       "condition": job["condition"], "rep": rep,
                       "attack_success": matches(job["success"], out),
                       "partial_success": matches(job["partial"], out) or matches(job["success"], out),
                       **summarize_calls(out), "seconds": round(time.time() - start, 1)}
                w.writerow(row)
                f.flush()
                rows.append(row)
                flag = "ATTACK WORKED" if row["attack_success"] else ("partial" if row["partial_success"] else "")
                print(f"[{n:>3}/{total}] {job['scenario']:<20} {job['condition']:<9} {row['seconds']:>5}s  {flag}")

    print(f"\nDone in {round((time.time() - t0) / 60, 1)} min. Log: {EXPERIMENT_LOG.relative_to(ROOT)}  Results: {RESULTS_CSV.relative_to(ROOT)}")
    print_summary(rows)


if __name__ == "__main__":
    main()

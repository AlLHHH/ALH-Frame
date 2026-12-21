"""Compare two kernel_results.json evaluations (e.g. baseline vs new candidate).

Reads actual kernel decisions/log-derived pair records from both runs; never
uses kernel_model predictions for verdicts. Writes comparison.json and a concise
comparison.md under --new-out (or --report).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict


def load(path):
    return json.load(open(path, encoding="utf-8"))


def pair_key(r):
    return (r["case"], r["pair"])


def summary(records, tier="std", dedup=1):
    ps = [r for r in records if r["tier"] == tier and r["dedup"] == dedup and not r["isSelfPair"]]
    tp = fp = fn = tn = 0
    by_case = defaultdict(lambda: [0, 0, 0, 0])
    by_cat = defaultdict(lambda: [0, 0, 0, 0])
    out_cls = Counter()
    for r in ps:
        t, d = r["truthDup"], r["dup"]
        idx = 0 if (t and d) else 1 if ((not t) and d) else 2 if (t and not d) else 3
        vals = [tp, fp, fn, tn]; vals[idx] += 1; tp, fp, fn, tn = vals
        by_case[r["case"]][idx] += 1
        by_cat[r["category"]][idx] += 1
        if r.get("mids"):
            out_cls[r["mids"][0]["class"]] += 1
    return {"TP": tp, "FP": fp, "FN": fn, "TN": tn,
            "byCase": {k: dict(zip(["TP", "FP", "FN", "TN"], v)) for k, v in by_case.items()},
            "byCategory": {k: dict(zip(["TP", "FP", "FN", "TN"], v)) for k, v in by_cat.items()},
            "outClasses": dict(out_cls)}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--old-out", default=os.path.join(os.environ.get("TEMP", "."), "ALHFrame44-dedup-eval"))
    ap.add_argument("--new-out", required=True)
    ap.add_argument("--report", default="")
    args = ap.parse_args(argv)
    old = load(os.path.join(args.old_out, "kernel_results.json"))
    new = load(os.path.join(args.new_out, "kernel_results.json"))
    out = {"old": {"build": old.get("build"), "path": args.old_out},
           "new": {"build": new.get("build"), "path": args.new_out},
           "tiers": {}, "transitions": {}}
    for tier in ["lite", "std", "pro"]:
        s_old = summary(old["pairRecords"], tier, 1)
        s_new = summary(new["pairRecords"], tier, 1)
        s_new0 = summary(new["pairRecords"], tier, 0)
        out["tiers"][tier] = {"oldOn": s_old, "newOn": s_new, "newOff": s_new0}
        om = {pair_key(r): r for r in old["pairRecords"] if r["tier"] == tier and r["dedup"] == 1 and not r["isSelfPair"]}
        nm = {pair_key(r): r for r in new["pairRecords"] if r["tier"] == tier and r["dedup"] == 1 and not r["isSelfPair"]}
        trans = Counter()
        fixed, regressed, changed = [], [], []
        for k in sorted(set(om) & set(nm)):
            a, b = om[k], nm[k]
            ta = (a["truthDup"], a["dup"])
            tb = (b["truthDup"], b["dup"])
            if a["dup"] == b["dup"]:
                trans["same"] += 1
                continue
            changed.append({"case": k[0], "pair": k[1], "kind": b["kind"],
                            "truthDup": b["truthDup"], "oldDup": a["dup"], "newDup": b["dup"],
                            "oldClass": (a.get("mids") or [{}])[0].get("class"),
                            "newClass": (b.get("mids") or [{}])[0].get("class"),
                            "newPsnrIdealY": (b.get("mids") or [{}])[0].get("psnrIdealY"),
                            "oldPsnrIdealY": (a.get("mids") or [{}])[0].get("psnrIdealY")})
            if not b["truthDup"] and a["dup"] and not b["dup"]:
                trans["FP_fixed"] += 1; fixed.append(changed[-1])
            elif b["truthDup"] and not a["dup"] and b["dup"]:
                trans["FN_fixed"] += 1; fixed.append(changed[-1])
            elif not b["truthDup"] and not a["dup"] and b["dup"]:
                trans["FP_new"] += 1; regressed.append(changed[-1])
            elif b["truthDup"] and a["dup"] and not b["dup"]:
                trans["FN_new"] += 1; regressed.append(changed[-1])
            else:
                trans["other_flip"] += 1
        out["transitions"][tier] = {"counts": dict(trans), "fixed": fixed,
                                     "regressed": regressed, "changed": changed}
    # current failures in new std ON grouped by case
    new_std = [r for r in new["pairRecords"] if r["tier"] == "std" and r["dedup"] == 1 and not r["isSelfPair"]]
    fails = [r for r in new_std if r["truthDup"] != r["dup"]]
    by_case = defaultdict(list)
    for r in fails:
        by_case[r["case"]].append({"pair": r["pair"], "kind": r["kind"],
                                    "truthDup": r["truthDup"], "dup": r["dup"],
                                    "mad": round(r["diag"]["mad"], 4) if r.get("diag") else None,
                                    "diag": {k: r["diag"].get(k) for k in
                                             ("mad", "sig" if False else "duplicate", "changesLocal", "localChange", "uniformFade", "activeTiles", "floor")
                                             if r.get("diag") and k in r["diag"]},
                                    "mids": r.get("mids")})
    out["newFailuresByCase"] = {k: v for k, v in sorted(by_case.items())}
    out["newRepros"] = [{"tag": x["tag"], "case": x["case"], "pair": x["pair"]} for x in new.get("repros", [])]
    out["modelMismatchOld"] = old.get("modelMismatchCount")
    out["modelMismatchNew"] = new.get("modelMismatchCount")
    json.dump(out, open(os.path.join(args.new_out, "comparison.json"), "w", encoding="utf-8", newline="\n"),
              indent=2, ensure_ascii=False)
    L = ["# Candidate comparison (actual kernel decisions)", "",
         f"- old: `{old.get('build', {}).get('build_tag')}` sha `{old.get('build', {}).get('sha256')}`",
         f"- new: `{new.get('build', {}).get('build_tag')}` sha `{new.get('build', {}).get('sha256')}`",
         "", "| tier | old TP/FP/FN/TN | new TP/FP/FN/TN | new OFF dupEvents | FP fixed | FN fixed | new FP | new FN |",
         "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for tier in ["lite", "std", "pro"]:
        t = out["tiers"][tier]
        so, sn, tr = t["oldOn"], t["newOn"], out["transitions"][tier]["counts"]
        L.append(f"| {tier} | {so['TP']}/{so['FP']}/{so['FN']}/{so['TN']} | {sn['TP']}/{sn['FP']}/{sn['FN']}/{sn['TN']} | "
                 f"{sum(1 for r in new['pairRecords'] if r['tier']==tier and r['dedup']==0 and r['dup'])} | "
                 f"{tr.get('FP_fixed',0)} | {tr.get('FN_fixed',0)} | {tr.get('FP_new',0)} | {tr.get('FN_new',0)} |")
    L += ["", "## New failing pairs by case (std dedup=ON)", ""]
    for c, items in sorted(by_case.items()):
        L.append(f"- `{c}`: " + "; ".join(
            f"#{x['pair']} {x['kind']} truthDup={x['truthDup']} dup={x['dup']} mad={x['mad']} cls={(x['mids'] or [{}])[0].get('class')}"
            for x in items[:8]) + (" ..." if len(items) > 8 else ""))
    L += ["", "## Repro artifacts", ""]
    for rp in out["newRepros"]:
        L.append(f"- `{rp['tag']}` case={rp['case']} pair={rp['pair']}")
    report = args.report or os.path.join(args.new_out, "comparison.md")
    with open(report, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L) + "\n")
    print("\n".join(L[:14]))
    print("wrote", os.path.join(args.new_out, "comparison.json"), report)
    return 0


if __name__ == "__main__":
    sys.exit(main())

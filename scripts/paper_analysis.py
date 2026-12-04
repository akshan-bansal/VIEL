"""Reproduce the figures and tables of the research paper
"Venue Integrity Audit: Localising a Venue-Dependent Order-Classification Defect
and Its Effect on Smart Order Routing".

Simulation mode only: every number comes from the synthetic scenario, audited
with the package's own pipeline functions. Nothing here connects to a trading
session.

    python scripts/paper_analysis.py figures     --out paper_output   # Figures 2-6, Sections 6.1-6.6
    python scripts/paper_analysis.py replication --out paper_output   # Section 7.3 table
    python scripts/paper_analysis.py all         --out paper_output

Outputs (JSON, keys sorted):
    figures.json      primary seed 20261123: localisation, intervention, contamination
                      series, venue TCA with bootstrap CIs, lead-lag edges, influence,
                      regimes, router-feature rows, reconstruction, shadow evaluation
    replication.json  one row per seed (20261123, 11, 23, 99, 2024), including the
                      feature-integrity detection and false-flag counts
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np

from venue_integrity.execution.legacy_classifier import LEGACY_LABEL, LegacyNormalizer, legacy_alias_table
from venue_integrity.identity.mapping_history import MappingChangeManager
from venue_integrity.pipeline import AuditPipeline
from venue_integrity.router.decision_reconstruction import ReconstructionStatus
from venue_integrity.simulation.generator import SimulationBundle, generate_scenario
from venue_integrity.simulation.outcome_model import SimulatedOutcomeModel
from venue_integrity.simulation.scenario import ScenarioConfig
from venue_integrity.tca.engine import TcaEngine

PRIMARY_SEED = 20261123
REPLICATION_SEEDS = (20261123, 11, 23, 99, 2024)
BOOTSTRAP_SAMPLES = 2000
BOOTSTRAP_SEED = 0
LIT_VENUES = ("VENUE_C", "VENUE_A", "VENUE_B")


@dataclass
class AuditRun:
    """One fully audited scenario: the registry before and after the fix, and every analysis."""

    config: ScenarioConfig
    bundle: SimulationBundle
    pipeline: AuditPipeline
    before: Any  # NormalizationResult under registry v2.0
    after: Any  # NormalizationResult under the corrected registry
    registry_v21: Any
    registry: Any  # corrected registry (v2.2)
    report: Any
    tca: Any
    graph: Any
    localisation: dict[str, Any]
    contamination: Any
    feature_integrity: dict[str, Any]
    shadow: Any | None
    reconstructions: list | None


def corrected_registries(pipeline: AuditPipeline, cfg: ScenarioConfig):
    """Apply the two maker-checker changes from the paper (Section 9, item 1).

    v2.1 registers BROKER_A's ABC_ROUTER alias for VENUE_C; v2.2 withdraws the
    erroneous BROKER_B 'SMART' row for VENUE_D."""
    at = cfg.session_start(cfg.sessions - 1)
    manager = MappingChangeManager(pipeline.registry, pipeline.mic_reference)
    request = manager.propose(
        proposed_by="refdata.analyst", at=at,
        description=f"Register BROKER_A destination alias {cfg.new_alias} for VENUE_C",
        evidence="broker routing release notes",
        add_records=[{"venue_id": "VENUE_C", "mic": "XABC", "operating_mic": "XABC",
                      "broker_aliases": {"BROKER_A": [cfg.new_alias]}, "venue_type": "EXCHANGE",
                      "country": "CA", "valid_from": cfg.new_alias_valid_from, "status": "ACTIVE"}],
    )
    v21, _ = manager.approve(request.request_id, approved_by="refdata.controller", new_version="2.1", at=at)
    smart_d = next(r for r in v21.records_at(None)
                   if r.venue_id == "VENUE_D" and "SMART" in r.broker_aliases.get("BROKER_B", ()))
    request2 = manager.propose(proposed_by="refdata.analyst", at=at, description="Withdraw SMART row for VENUE_D",
                               evidence="broker confirmation", supersede=[smart_d])
    v22, _ = manager.approve(request2.request_id, approved_by="refdata.controller", new_version="2.2", at=at)
    return v21, v22


def run_audit(seed: int, *, with_shadow: bool = True, with_reconstruction: bool = True) -> AuditRun:
    cfg = ScenarioConfig(seed=seed)
    bundle = generate_scenario(cfg)
    pipeline = AuditPipeline(mode="simulation")
    pipeline.ingest(bundle.captures)
    before = pipeline.normalize()
    v21, registry = corrected_registries(pipeline, cfg)
    after = pipeline.normalize(registry=registry, raise_exceptions=False)
    report = pipeline.reconcile(after)
    tca = pipeline.run_tca(bundle.market_data, report)
    graph = pipeline.run_graph(bundle.market_data)
    localisation = pipeline.localise_defect(pipeline.legacy_stage_records(before, "2.0"))
    contamination = pipeline.contamination(before, "2.0", registry, graph.influence.scores,
                                           bundle.session_windows, bundle.change_events, report)
    feature_integrity = pipeline.feature_integrity(bundle.decisions, tca=tca, graph=graph,
                                                   market_data=bundle.market_data,
                                                   decision_session=bundle.decision_session)
    reconstructions = pipeline.reconstruct_decisions(bundle.decisions, report, tca) if with_reconstruction else None
    shadow = None
    if with_shadow:
        shadow = pipeline.shadow_evaluation(bundle.decisions, tca=tca, graph=graph, market_data=bundle.market_data,
                                            decision_session=bundle.decision_session,
                                            outcome_model=SimulatedOutcomeModel(cfg))
    return AuditRun(cfg, bundle, pipeline, before, after, v21, registry, report, tca, graph, localisation,
                    contamination, feature_integrity, shadow, reconstructions)


# --------------------------------------------------------------------------- statistics
def weighted_bootstrap_ci(values, weights, *, samples: int = BOOTSTRAP_SAMPLES, seed: int = BOOTSTRAP_SEED,
                          level: float = 0.95) -> tuple[float, float]:
    """Percentile CI of a weighted mean, resampling observations (fills) with replacement."""
    values, weights = np.asarray(values, dtype=float), np.asarray(weights, dtype=float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(values), size=(samples, len(values)))
    means = (values[idx] * weights[idx]).sum(axis=1) / weights[idx].sum(axis=1)
    lo, hi = np.percentile(means, [(1 - level) / 2 * 100, (1 + level) / 2 * 100])
    return float(lo), float(hi)


def markouts_with_ci(tca) -> dict[str, list[dict[str, Any]]]:
    """Figure 3: quantity-weighted adverse selection per venue and horizon, with bootstrap CIs."""
    out = {}
    for venue in LIT_VENUES:
        rows = []
        for h in tca.horizons_ms:
            fills = [f for f in tca.fills
                     if f.included and f.venue_key == venue and f.horizons[h].adverse_selection_bps is not None]
            values = [f.horizons[h].adverse_selection_bps for f in fills]
            weights = [f.quantity for f in fills]
            lo, hi = weighted_bootstrap_ci(values, weights)
            rows.append({"h_ms": h, "as_bps": float(np.average(values, weights=weights)), "lo": lo, "hi": hi,
                         "n": len(fills)})
        out[venue] = rows
    return out


def effective_spread_with_ci(tca) -> dict[str, dict[str, Any]]:
    """Section 6.3 table: quantity-weighted effective spread per actual venue, with bootstrap CIs."""
    out = {}
    for venue, vt in sorted(tca.venues.items()):
        fills = [f for f in tca.fills if f.included and f.venue_key == venue]
        values = [f.effective_spread_bps for f in fills]
        weights = [f.quantity for f in fills]
        lo, hi = weighted_bootstrap_ci(values, weights)
        out[venue] = {"fills": len(fills), "effective_spread_bps": float(np.average(values, weights=weights)),
                      "lo": lo, "hi": hi, "one_way_cost_bps": vt.effective_cost_bps,
                      "fee_adjusted_cost_bps": vt.fee_adjusted_cost_bps,
                      "impact_beyond_touch_bps": vt.impact_beyond_touch_bps}
    return out


# --------------------------------------------------------------------------- analyses
def intervention(run: AuditRun) -> dict[str, Any]:
    """Section 6.1: legacy labels on identical raw events under registry v2.0 and v2.1,
    and the venue-independent classifier under v2.0 and the corrected registry."""
    counts = {}
    for version, registry in (("2.0", run.pipeline.registry), ("2.1", run.registry_v21)):
        legacy = LegacyNormalizer(legacy_alias_table(registry, version))
        labels = Counter(legacy.classify(o.raw_ord_type, o.raw_ex_destination) for o in run.before.orders)
        counts[version] = {"legacy_labelled": labels.get(LEGACY_LABEL, 0), "labels": dict(sorted(labels.items()))}
    before = {o.event_id: o.classification for o in run.before.orders}
    changed = sum(1 for o in run.after.orders if before.get(o.event_id) is not o.classification)
    return {"legacy_path": counts, "audit_classifier_changes": changed}


def production_view(run: AuditRun) -> dict[str, Any]:
    """Section 6.3: VENUE_C as production venue analytics saw it, with the LEGACY bucket excluded."""
    legacy = LegacyNormalizer(legacy_alias_table(run.pipeline.registry, "2.0"))
    legacy_children = {o.cl_ord_id for o in run.before.orders
                       if legacy.classify(o.raw_ord_type, o.raw_ex_destination) == LEGACY_LABEL}
    kept = replace(run.report, executions=[e for e in run.report.executions if e.child_order_id not in legacy_children])
    t = run.pipeline.settings.tca
    engine = TcaEngine(run.bundle.market_data, horizons_ms=[int(h) for h in t["horizons_ms"]],
                       reference_horizon_ms=int(t["reference_horizon_ms"]),
                       max_staleness_ms=int(t["max_midpoint_staleness_ms"]),
                       fee_schedule_bps={k: float(v) for k, v in t["fee_schedule_bps"].items()})
    view = engine.run(kept).venues["VENUE_C"]
    full = run.tca.venues["VENUE_C"]
    ref = run.tca.reference_horizon_ms
    return {"fills_production_view": view.fills, "fills_corrected": full.fills,
            "share_retained": view.fills / full.fills,
            "as_bps_production_view": view.as_bps(ref), "as_bps_corrected": full.as_bps(ref)}


def feature_integrity_detail(rows: list[dict[str, Any]], onset: int) -> dict[str, Any]:
    """Section 7.3: detections on the contaminated venue after onset, false flags everywhere else."""
    per_venue = {}
    for venue in LIT_VENUES:
        vr = [r for r in rows if r["venue"] == venue]
        pre, post = [r for r in vr if r["session"] < onset], [r for r in vr if r["session"] >= onset]
        per_venue[venue] = {
            "pre_flagged": sum(r["flagged"] for r in pre), "pre_cells": len(pre),
            "post_flagged": sum(r["flagged"] for r in post), "post_cells": len(post),
            "pre_mean_gap": float(np.mean([r["gap"] for r in pre])) if pre else None,
            "post_mean_gap": float(np.mean([r["gap"] for r in post])) if post else None,
            "flagged_sessions": [r["session"] for r in vr if r["flagged"]],
        }
    c = per_venue["VENUE_C"]
    clean_cells = c["pre_cells"] + sum(v["pre_cells"] + v["post_cells"] for k, v in per_venue.items() if k != "VENUE_C")
    false_flags = c["pre_flagged"] + sum(v["pre_flagged"] + v["post_flagged"] for k, v in per_venue.items()
                                         if k != "VENUE_C")
    return {"per_venue": per_venue, "detected": c["post_flagged"], "contaminated_cells": c["post_cells"],
            "false_flags": false_flags, "clean_cells": clean_cells}


def figures(seed: int = PRIMARY_SEED) -> dict[str, Any]:
    run = run_audit(seed)
    ref = run.tca.reference_horizon_ms
    recon = Counter(r.status.value for r in run.reconstructions)
    return {
        "seed": seed,
        "scenario": {"orders": len(run.after.orders), "decisions": len(run.bundle.decisions),
                     "ingestion": run.pipeline.ingestion.to_dict(),
                     "planted_faults": {k: len(v) for k, v in run.bundle.ground_truth["planted_faults"].items()}},
        "localisation": run.localisation,  # Section 6.1 table
        "intervention": intervention(run),  # Section 6.1
        "contamination": run.contamination.to_dict(),  # Figure 2, Section 6.2
        "effective_spread": effective_spread_with_ci(run.tca),  # Section 6.3 table
        "markouts": markouts_with_ci(run.tca),  # Figure 3
        "reference_horizon_ms": ref,
        "production_view_venue_c": production_view(run),  # Section 6.3
        "tca_coverage": run.tca.coverage,
        "reconciliation_kpis": run.report.kpis,
        "lead_lag": run.graph.lead_lag.to_dict(),  # Figure 4, Section 6.4 table
        "influence": run.graph.influence.to_dict(),
        "session_regimes": {str(k): v.value for k, v in run.graph.regimes.items()},
        "session_realised_vol": {str(k): v for k, v in run.graph.session_vol.items()},
        "feature_integrity": run.feature_integrity,  # Figure 5
        "feature_integrity_detail": feature_integrity_detail(run.feature_integrity["rows"], run.config.alias_change_session),
        "reconstruction": {"status_counts": dict(sorted(recon.items())),
                           "non_reproduced": [r.to_dict() for r in run.reconstructions
                                              if r.status is not ReconstructionStatus.REPRODUCED]},
        "shadow": run.shadow.to_dict(),  # Figure 6, Section 6.6 table
        "exceptions": run.pipeline.exceptions.summary(),
    }


def replication(seeds=REPLICATION_SEEDS) -> list[dict[str, Any]]:
    rows = []
    for seed in seeds:
        run = run_audit(seed, with_reconstruction=False)
        market = run.localisation["classification_venue_independence"]["1"]
        as_ref = {v: run.tca.venues[v].as_bps(run.tca.reference_horizon_ms) for v in LIT_VENUES}
        lags = {v.venue_id: v.quote_lag_ticks for v in run.config.venues}
        onset = [c["bucket"] for c in run.contamination.change_points if c["method"] == "rolling_zscore"]
        cmp_ = run.shadow.comparisons
        rows.append({
            "seed": seed,
            "market_unmapped": market["venue_unmapped"], "market_mapped": market["venue_mapped"],
            "fisher_exact_p": market["fisher_exact_p"],
            "earliest_divergence_stage": run.localisation["earliest_divergence_stage"],
            "onset_session": onset[0] if onset else None,
            "edges": len(run.graph.lead_lag.edges),
            "edges_follow_quote_lag": all(lags[e.source_venue] < lags[e.target_venue] for e in run.graph.lead_lag.edges),
            "top_influence": max(run.graph.influence.scores, key=run.graph.influence.scores.get),
            "top_adverse_selection": max(as_ref, key=as_ref.get),
            "venue_c_as_bps": as_ref["VENUE_C"],
            "feature_integrity": feature_integrity_detail(run.feature_integrity["rows"], run.config.alias_change_session),
            "delta_is_corrected": {k: cmp_["integrity_corrected"][k] for k in ("mean_delta_is_bps", "ci")},
            "delta_is_graph_enhanced": {k: cmp_["graph_enhanced"][k] for k in ("mean_delta_is_bps", "ci")},
            "tca_coverage": run.tca.coverage["coverage_ratio"],
        })
        print(f"seed {seed}: done", file=sys.stderr, flush=True)
    return rows


def write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, sort_keys=True, default=str) + "\n", encoding="utf-8")
    print(f"wrote {path}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("what", choices=["figures", "replication", "all"])
    parser.add_argument("--out", default="paper_output", help="output directory (default: paper_output)")
    parser.add_argument("--seed", type=int, default=PRIMARY_SEED, help="seed for the figures run")
    args = parser.parse_args(argv)
    out = Path(args.out)
    if args.what in ("figures", "all"):
        write(out / "figures.json", figures(args.seed))
    if args.what in ("replication", "all"):
        write(out / "replication.json", replication())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

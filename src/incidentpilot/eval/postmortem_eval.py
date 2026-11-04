"""E5: postmortem quality on replayed held-out incidents. The timeline and the citation share
are checked by code against the audit log and the narrative statistics; only the root-cause
rating uses a judge, which is chosen so that it never grades its own model's output."""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from incidentpilot.common.audit import read_audit
from incidentpilot.common.config import load_config
from incidentpilot.common.results import write_results
from incidentpilot.common.settings import REPO_ROOT, get_settings
from incidentpilot.eval.clients import new_client
from incidentpilot.eval.judge import RootCauseRating, rate_root_cause, select_independent_judge
from incidentpilot.eval.manifest import FaultManifestEntry, load_fault_catalog
from incidentpilot.eval.replay_runner import pinned_eval_ts, recorded_alerts, run_evidence_first
from incidentpilot.eval.scoring import rate
from incidentpilot.graph.postmortem import expected_timeline, parse_timeline, section_text
from incidentpilot.graph.runtime import build_retriever
from incidentpilot.replay.backend import Recording, list_recordings, replay_prometheus

logger = logging.getLogger(__name__)

# ============= Constants =============

POSTMORTEM_DIR = REPO_ROOT / ".tmp" / "eval-postmortems"
RATINGS_LIST = ["correct", "partially_correct", "incorrect"]
FALLBACK_END_SECONDS = 600


# ============= Checks =============


def fault_description(entry: FaultManifestEntry) -> str:
    """One-line helper describing the injected fault for the judge, from the manifest only."""
    catalog_dict = load_fault_catalog()["faults"][entry.fault_id]
    return (
        f"{catalog_dict['name']} ({entry.fault_id}); root cause category "
        f"{entry.expected_root_cause_category}; injected parameters {entry.params}"
    )


def score_postmortem(
    markdown: str,
    audit_rows_list: list[dict],
    narrative_stats: dict,
    entry: FaultManifestEntry,
    judge_fn: Callable[[str, str], RootCauseRating | None],
) -> dict:
    """
    Score one postmortem.

    Parameters
    ----------
    markdown : str
        Postmortem text.
    audit_rows_list : list[dict]
        Audit rows of the incident.
    narrative_stats : dict
        `claims_generated`, `claims_valid` and `fallback_sections` from the audit event.
    entry : FaultManifestEntry
        Ground truth.
    judge_fn : Callable[[str, str], RootCauseRating | None]
        Rates a stated root cause against a fault description.

    Returns
    -------
    row_dict : dict
        `timeline_exact_match`, claim counts, `used_fallback` and the judge `rating`.
    """
    rating = judge_fn(section_text(markdown, "Root cause"), fault_description(entry))
    return {
        "incident_id": entry.incident_id,
        "fault_id": entry.fault_id,
        "timeline_exact_match": parse_timeline(markdown) == expected_timeline(audit_rows_list),
        "claims_generated": int(narrative_stats.get("claims_generated") or 0),
        "claims_valid": int(narrative_stats.get("claims_valid") or 0),
        "used_fallback": bool(narrative_stats.get("fallback_sections")),
        "rating": rating.rating if rating is not None else None,
    }


def aggregate_postmortems(rows_list: list[dict]) -> dict:
    """
    Aggregate scored postmortems with Wilson intervals.

    Parameters
    ----------
    rows_list : list[dict]
        Rows from `score_postmortem`.

    Returns
    -------
    metrics_dict : dict
        Timeline exact-match rate, the share of generated narrative claims with valid
        evidence ids, incidents that needed a fallback, and the judge rating shares over the
        rated incidents.
    """
    rated_list = [row for row in rows_list if row["rating"] is not None]
    return {
        "incidents": len(rows_list),
        "timeline_exact_match": rate(
            sum(1 for row in rows_list if row["timeline_exact_match"]), len(rows_list)
        ),
        "narrative_claims_valid": rate(
            sum(row["claims_valid"] for row in rows_list),
            sum(row["claims_generated"] for row in rows_list),
        ),
        "incidents_with_fallback": sum(1 for row in rows_list if row["used_fallback"]),
        "root_cause_rating": {
            **{
                name: rate(sum(1 for row in rated_list if row["rating"] == name), len(rated_list))
                for name in RATINGS_LIST
            },
            "unrated": len(rows_list) - len(rated_list),
        },
    }


# ============= Entry point =============


def incident_end_ts(recording: Recording, eval_ts: datetime) -> datetime:
    """
    Instant at which the recorded incident ended.

    Parameters
    ----------
    recording : Recording
        Recording with its manifest entry, live timing and webhook arrivals.
    eval_ts : datetime
        Pinned evaluation time, used when nothing later is recorded.

    Returns
    -------
    end_ts : datetime
        The manifest end time, else the last recorded webhook arrival, else a fixed margin
        after the evaluation time.
    """
    if recording.entry.ended_at is not None:
        return recording.entry.ended_at
    arrivals_list = [
        datetime.fromisoformat(webhook["received_at"]) for webhook in recording.webhooks_list
    ]
    if arrivals_list:
        return max(arrivals_list)
    return eval_ts + timedelta(seconds=FALLBACK_END_SECONDS)


def run_postmortem_eval(config_path: str = "eval/e5.yaml") -> Path:
    """
    Generate and score a postmortem for every held-out recording.

    Parameters
    ----------
    config_path : str
        E5 config naming the backend, split, profile and the model that investigates and
        writes the postmortem.

    Returns
    -------
    results_path : Path
        Path of `results/e5_postmortems.json`.
    """
    config_dict = load_config(config_path)
    settings = get_settings()
    model = config_dict["model"]
    judge_model = select_independent_judge([model])
    judge_client = new_client(settings)
    retriever = build_retriever(settings)
    recordings_list = list_recordings(
        REPO_ROOT / load_config("replay.yaml")["recordings_dir"],
        split=config_dict["split"],
        backend=config_dict["backend"],
    )
    if not recordings_list:
        raise SystemExit("no recordings for the configured split; record incidents first")

    def judge_fn(stated: str, fault: str) -> RootCauseRating | None:
        return rate_root_cause(judge_client, judge_model, stated, fault, generated_by=[model])

    rows_list: list[dict] = []
    for recording in recordings_list:
        eval_ts = pinned_eval_ts(recording, recorded_alerts(recording))
        with replay_prometheus(recording) as prometheus_url:
            run = run_evidence_first(
                recording,
                prometheus_url,
                retriever,
                new_client(settings),
                model,
                run_label="postmortem",
                profile=config_dict["profile"],
                postmortem_dir=POSTMORTEM_DIR,
                postmortem_end_ts=incident_end_ts(recording, eval_ts),
            )
        incident_id = f"{recording.entry.incident_id}-postmortem"
        audit_rows_list = read_audit(incident_id, db_path=run.db_path)
        written_list = [row for row in audit_rows_list if row["event"] == "postmortem_written"]
        if not written_list:
            logger.warning("no postmortem written for %s", recording.entry.incident_id)
            continue
        markdown = (POSTMORTEM_DIR / f"{incident_id}.md").read_text()
        rows_list.append(
            score_postmortem(
                markdown,
                audit_rows_list,
                written_list[0].get("detail") or {},
                recording.entry,
                judge_fn,
            )
        )
    return write_results(
        "e5_postmortems",
        {
            "model": model,
            "judge_model": judge_model,
            "split": config_dict["split"],
            "backend": config_dict["backend"],
            "recordings": len(recordings_list),
            **aggregate_postmortems(rows_list),
        },
        config_path,
        notes="Timeline correctness is an exact match of the (time, event) pairs of the "
        "postmortem against the audit log. The claim share is valid narrative claims over all "
        "generated before invalid ones are dropped. The judge rates only the root cause and "
        "was chosen so that it did not generate the postmortem.",
        extra={"incidents": rows_list},
    )

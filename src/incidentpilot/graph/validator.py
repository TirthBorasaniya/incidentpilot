"""Evidence-citation validation for diagnoses and postmortem narratives."""

from incidentpilot.graph.schemas import Claim, Diagnosis

# ============= Claims =============


def claim_errors(claims_list: list[Claim], known_ids: set[str], field_name: str) -> list[str]:
    """
    List citation problems in a set of claims.

    Parameters
    ----------
    claims_list : list[Claim]
        Claims to check.
    known_ids : set[str]
        Evidence ids actually retrieved in this incident.
    field_name : str
        Name used in error messages.

    Returns
    -------
    errors_list : list[str]
        One message per claim without ids or with unknown ids.
    """
    errors_list = []
    for index, claim in enumerate(claims_list):
        if not claim.evidence_ids:
            errors_list.append(f"{field_name}[{index}] cites no evidence id")
            continue
        unknown_list = sorted(set(claim.evidence_ids) - known_ids)
        if unknown_list:
            errors_list.append(
                f"{field_name}[{index}] cites unknown evidence ids {unknown_list}; "
                f"valid ids are {sorted(known_ids)}"
            )
    return errors_list


def supported_claims(claims_list: list[Claim], known_ids: set[str]) -> list[Claim]:
    """One-line helper keeping only claims whose ids are non-empty and all known."""
    return [
        claim
        for claim in claims_list
        if claim.evidence_ids and set(claim.evidence_ids) <= known_ids
    ]


# ============= Diagnosis =============


def diagnosis_errors(
    diagnosis: Diagnosis,
    known_ids: set[str],
    categories_set: set[str],
    runbook_ids_set: set[str],
    alert_names_set: set[str],
) -> list[str]:
    """
    Check a diagnosis against the evidence and vocabularies of this incident.

    Parameters
    ----------
    diagnosis : Diagnosis
        Parsed diagnosis.
    known_ids : set[str]
        Retrieved evidence ids.
    categories_set : set[str]
        Allowed root cause categories.
    runbook_ids_set : set[str]
        Runbooks known to the corpus.
    alert_names_set : set[str]
        Alerts in the incident group.

    Returns
    -------
    errors_list : list[str]
        Problems; empty when the diagnosis is valid.
    """
    errors_list = claim_errors(diagnosis.claims, known_ids, "claims")
    if diagnosis.root_cause_category not in categories_set:
        errors_list.append(f"root_cause_category must be one of {sorted(categories_set)}")
    if diagnosis.runbook_id not in runbook_ids_set:
        errors_list.append(f"runbook_id must be one of {sorted(runbook_ids_set)}")
    if diagnosis.root_alert not in alert_names_set:
        errors_list.append(f"root_alert must be one of {sorted(alert_names_set)}")
    stray_list = sorted(set(diagnosis.symptom_alerts) - alert_names_set)
    if stray_list:
        errors_list.append(f"symptom_alerts contains alerts not in the incident: {stray_list}")
    return errors_list

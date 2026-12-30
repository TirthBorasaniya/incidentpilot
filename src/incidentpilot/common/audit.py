"""SQLite persistence for incidents, raw webhook arrivals, action runs, model calls, and the
audit log."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from incidentpilot.common.settings import get_settings

# ============= Constants =============

# diagnosis, recommended_action, runbooks_used and tool_calls_log hold the runs of the first
# agent; nothing writes them any more, and the stored runs stay readable
SCHEMA_SQL_LIST = [
    """
    CREATE TABLE IF NOT EXISTS incidents (
        id                  TEXT PRIMARY KEY,
        alert_name          TEXT NOT NULL,
        alert_labels        TEXT NOT NULL,
        alert_annotations   TEXT NOT NULL,
        diagnosis           TEXT,
        recommended_action  TEXT,
        runbooks_used       TEXT,
        tool_calls_log      TEXT,
        status              TEXT DEFAULT 'open',
        created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        first_alert_at      TEXT,
        diagnosed_at        TEXT,
        closed_at           TEXT,
        services            TEXT DEFAULT '[]',
        alerts              TEXT DEFAULT '[]',
        state_json          TEXT,
        metrics_json        TEXT,
        approval_requested_at TEXT,
        group_key           TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS webhook_log (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        received_at     TEXT NOT NULL,
        source          TEXT,
        incident_id     TEXT,
        payload         TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        ts              TEXT NOT NULL,
        incident_id     TEXT NOT NULL,
        event           TEXT NOT NULL,
        action          TEXT,
        params          TEXT,
        approver        TEXT,
        result          TEXT,
        duration_ms     INTEGER,
        detail          TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS action_runs (
        incident_id     TEXT PRIMARY KEY,
        started_at      TEXT NOT NULL,
        finished_at     TEXT,
        result          TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS model_calls (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        ts              TEXT NOT NULL,
        incident_id     TEXT NOT NULL,
        node            TEXT NOT NULL,
        model           TEXT NOT NULL,
        attempt         INTEGER NOT NULL,
        messages        TEXT NOT NULL,
        reply           TEXT,
        error           TEXT,
        usage           TEXT,
        seconds         REAL,
        cached          INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS audit_incident ON audit_log (incident_id, id)",
    "CREATE INDEX IF NOT EXISTS model_calls_incident ON model_calls (incident_id, id)",
    "CREATE INDEX IF NOT EXISTS webhook_received ON webhook_log (received_at)",
]
# columns added after the first schema; existing databases gain them on startup
ADDED_INCIDENT_COLUMNS_LIST = [
    "first_alert_at",
    "diagnosed_at",
    "closed_at",
    "services",
    "alerts",
    "state_json",
    "metrics_json",
    "approval_requested_at",
    "group_key",
]
JSON_COLUMNS = frozenset(
    {
        "alert_labels",
        "alert_annotations",
        "runbooks_used",
        "tool_calls_log",
        "services",
        "alerts",
        "state_json",
        "metrics_json",
        "params",
        "result",
        "detail",
        "payload",
        "messages",
        "usage",
    }
)


def utc_now_iso() -> str:
    """One-line helper returning the current UTC time in ISO 8601 with offset."""
    return datetime.now(UTC).isoformat()


def _db_path(db_path: str | Path | None) -> Path:
    """One-line helper resolving the database path from the argument or settings."""
    return Path(db_path) if db_path is not None else get_settings().db_path


def _connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open a connection with row access by column name."""
    connection = sqlite3.connect(_db_path(db_path))
    connection.row_factory = sqlite3.Row
    return connection


def _decode_row(row: sqlite3.Row) -> dict:
    """Convert a row to a dict, decoding JSON columns."""
    row_dict = dict(row)
    for key, value in row_dict.items():
        if key in JSON_COLUMNS and isinstance(value, str):
            try:
                row_dict[key] = json.loads(value)
            except json.JSONDecodeError:
                continue
    return row_dict


# ============= Schema =============


def init_db(db_path: str | Path | None = None) -> None:
    """
    Create every table if it does not already exist.

    Parameters
    ----------
    db_path : str | Path | None
        Filesystem path to the SQLite database file; settings when None.
    """
    path = _db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        for statement in SCHEMA_SQL_LIST:
            connection.execute(statement)
        existing_set = {row[1] for row in connection.execute("PRAGMA table_info(incidents)")}
        for column in ADDED_INCIDENT_COLUMNS_LIST:
            if column not in existing_set:
                connection.execute(f"ALTER TABLE incidents ADD COLUMN {column} TEXT")
        connection.commit()


# ============= Incidents =============


def log_incident(
    incident_id: str,
    alert_name: str,
    labels_dict: dict,
    annotations_dict: dict,
    first_alert_at: str | None = None,
    services_list: list[str] | None = None,
    alerts_list: list[dict] | None = None,
    db_path: str | Path | None = None,
) -> None:
    """
    Insert the initial incident record before the agent has produced a diagnosis.

    Parameters
    ----------
    incident_id : str
        Unique identifier for the incident.
    alert_name : str
        Name of the first fired Prometheus alert.
    labels_dict : dict
        Labels of the first alert.
    annotations_dict : dict
        Annotations of the first alert.
    first_alert_at : str | None
        ISO arrival time of the first alert; now when None.
    services_list : list[str] | None
        Services named by the alerts in the group.
    alerts_list : list[dict] | None
        Every alert in the group, `{alertname, service, received_at, fingerprint}`.
    db_path : str | Path | None
        Database path; settings when None.
    """
    with closing(_connect(db_path)) as connection:
        connection.execute(
            """
            INSERT INTO incidents (id, alert_name, alert_labels, alert_annotations,
                                   first_alert_at, services, alerts)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                incident_id,
                alert_name,
                json.dumps(labels_dict),
                json.dumps(annotations_dict),
                first_alert_at or utc_now_iso(),
                json.dumps(services_list or []),
                json.dumps(alerts_list or []),
            ),
        )
        connection.commit()


def update_incident_fields(
    incident_id: str, db_path: str | Path | None = None, **fields_dict: Any
) -> None:
    """
    Update arbitrary incident columns, JSON-encoding structured values.

    Parameters
    ----------
    incident_id : str
        Incident to update.
    db_path : str | Path | None
        Database path; settings when None.
    **fields_dict : Any
        Column names and values.
    """
    if not fields_dict:
        return
    column_list = sorted(fields_dict)
    assignments = ", ".join(f"{column} = ?" for column in column_list)
    values_list = [
        json.dumps(fields_dict[column]) if column in JSON_COLUMNS else fields_dict[column]
        for column in column_list
    ]
    with closing(_connect(db_path)) as connection:
        connection.execute(
            f"UPDATE incidents SET {assignments} WHERE id = ?", (*values_list, incident_id)
        )
        connection.commit()


def get_incident(incident_id: str, db_path: str | Path | None = None) -> dict | None:
    """
    Retrieve an incident record by id.

    Parameters
    ----------
    incident_id : str
        Unique identifier for the incident to retrieve.
    db_path : str | Path | None
        Database path; settings when None.

    Returns
    -------
    incident_dict : dict | None
        Incident record with JSON columns decoded, or None if not found.
    """
    with closing(_connect(db_path)) as connection:
        row = connection.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
    return _decode_row(row) if row is not None else None


def list_incidents(
    since_iso: str | None = None, status: str | None = None, db_path: str | Path | None = None
) -> list[dict]:
    """
    List incidents whose first alert arrived at or after a time.

    Parameters
    ----------
    since_iso : str | None
        Lower bound on `first_alert_at`; all incidents when None.
    status : str | None
        Filter on status.
    db_path : str | Path | None
        Database path; settings when None.

    Returns
    -------
    incidents_list : list[dict]
        Incident records ordered by first alert time.
    """
    query = "SELECT * FROM incidents WHERE 1 = 1"
    params_list: list[Any] = []
    if since_iso is not None:
        query += " AND first_alert_at >= ?"
        params_list.append(since_iso)
    if status is not None:
        query += " AND status = ?"
        params_list.append(status)
    query += " ORDER BY first_alert_at"
    with closing(_connect(db_path)) as connection:
        rows = connection.execute(query, params_list).fetchall()
    return [_decode_row(row) for row in rows]


# ============= Webhook log =============


def log_webhook(
    payload_dict: dict,
    received_at: str,
    source: str | None,
    incident_id: str | None,
    db_path: str | Path | None = None,
) -> None:
    """
    Store one raw webhook payload with its arrival time, for recording and replay.

    Parameters
    ----------
    payload_dict : dict
        Raw Alertmanager payload as received.
    received_at : str
        ISO arrival time.
    source : str | None
        Client address.
    incident_id : str | None
        Incident the payload was attached to.
    db_path : str | Path | None
        Database path; settings when None.
    """
    with closing(_connect(db_path)) as connection:
        connection.execute(
            "INSERT INTO webhook_log (received_at, source, incident_id, payload) "
            "VALUES (?, ?, ?, ?)",
            (received_at, source, incident_id, json.dumps(payload_dict)),
        )
        connection.commit()


def list_webhooks(start_iso: str, end_iso: str, db_path: str | Path | None = None) -> list[dict]:
    """
    Return webhook arrivals inside a time window, oldest first.

    Parameters
    ----------
    start_iso : str
        Inclusive lower bound on `received_at`.
    end_iso : str
        Inclusive upper bound on `received_at`.
    db_path : str | Path | None
        Database path; settings when None.

    Returns
    -------
    webhooks_list : list[dict]
        Rows with `received_at`, `source`, `incident_id`, `payload`.
    """
    with closing(_connect(db_path)) as connection:
        rows = connection.execute(
            "SELECT * FROM webhook_log WHERE received_at >= ? AND received_at <= ? ORDER BY id",
            (start_iso, end_iso),
        ).fetchall()
    return [_decode_row(row) for row in rows]


def webhook_alerts_for_incident(incident_id: str, db_path: str | Path | None = None) -> list[dict]:
    """
    Firing alerts of every webhook attached to an incident, deduplicated by fingerprint.

    Parameters
    ----------
    incident_id : str
        Incident the webhooks were attached to.
    db_path : str | Path | None
        Database path; settings when None.

    Returns
    -------
    alerts_list : list[dict]
        Alert dicts with `received_at` set to the arrival time of their webhook, in arrival
        order.
    """
    with closing(_connect(db_path)) as connection:
        rows = connection.execute(
            "SELECT * FROM webhook_log WHERE incident_id = ? ORDER BY id", (incident_id,)
        ).fetchall()
    alerts_list: list[dict] = []
    seen_set: set[str] = set()
    for row in rows:
        for alert in _decode_row(row)["payload"].get("alerts", []):
            if alert.get("status") != "firing" or alert.get("fingerprint") in seen_set:
                continue
            seen_set.add(alert.get("fingerprint"))
            alerts_list.append({**alert, "received_at": row["received_at"]})
    return alerts_list


# ============= Action runs =============


def get_action_run(incident_id: str, db_path: str | Path | None = None) -> dict | None:
    """One-line helper returning the action run of an incident, or None."""
    with closing(_connect(db_path)) as connection:
        row = connection.execute(
            "SELECT * FROM action_runs WHERE incident_id = ?", (incident_id,)
        ).fetchone()
    return _decode_row(row) if row is not None else None


def reserve_action(incident_id: str, db_path: str | Path | None = None) -> dict | None:
    """
    Reserve the one action of an incident before it runs. The primary key makes the
    reservation atomic, also between processes that share the database.

    Parameters
    ----------
    incident_id : str
        Incident whose action is about to start.
    db_path : str | Path | None
        Database path; settings when None.

    Returns
    -------
    earlier_dict : dict | None
        None when this call made the reservation, otherwise the earlier run
        `{started_at, finished_at, result}`; `finished_at` is None when it never reported.
    """
    with closing(_connect(db_path)) as connection:
        try:
            connection.execute(
                "INSERT INTO action_runs (incident_id, started_at) VALUES (?, ?)",
                (incident_id, utc_now_iso()),
            )
            connection.commit()
        except sqlite3.IntegrityError:
            pass
        else:
            return None
    return get_action_run(incident_id, db_path)


def finish_action(incident_id: str, result_dict: dict, db_path: str | Path | None = None) -> None:
    """One-line helper storing the result of a reserved action."""
    with closing(_connect(db_path)) as connection:
        connection.execute(
            "UPDATE action_runs SET finished_at = ?, result = ? WHERE incident_id = ?",
            (utc_now_iso(), json.dumps(result_dict), incident_id),
        )
        connection.commit()


# ============= Audit log =============


def write_audit(
    incident_id: str,
    event: str,
    action: str | None = None,
    params: dict | None = None,
    approver: str | None = None,
    result: Any = None,
    duration_ms: int | None = None,
    detail: Any = None,
    ts: str | None = None,
    db_path: str | Path | None = None,
) -> None:
    """
    Append one audit row. Execution writes a row before and after every action.

    Parameters
    ----------
    incident_id : str
        Incident the event belongs to.
    event : str
        Event name, for example `alert_received`, `diagnosis`, `approval`,
        `execution_started`, `execution_finished`, `verification`.
    action : str | None
        Remediation action, when relevant.
    params : dict | None
        Action parameters.
    approver : str | None
        Slack user id of the approver.
    result : Any
        Outcome, JSON-encoded.
    duration_ms : int | None
        Duration of the action.
    detail : Any
        Extra context, JSON-encoded.
    ts : str | None
        Event time; now when None.
    db_path : str | Path | None
        Database path; settings when None.
    """
    with closing(_connect(db_path)) as connection:
        connection.execute(
            """
            INSERT INTO audit_log (ts, incident_id, event, action, params, approver, result,
                                   duration_ms, detail)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts or utc_now_iso(),
                incident_id,
                event,
                action,
                json.dumps(params) if params is not None else None,
                approver,
                json.dumps(result) if result is not None else None,
                duration_ms,
                json.dumps(detail) if detail is not None else None,
            ),
        )
        connection.commit()


def read_audit(incident_id: str, db_path: str | Path | None = None) -> list[dict]:
    """
    Return the audit rows of an incident in insertion order.

    Parameters
    ----------
    incident_id : str
        Incident id.
    db_path : str | Path | None
        Database path; settings when None.

    Returns
    -------
    audit_list : list[dict]
        Rows with JSON columns decoded.
    """
    with closing(_connect(db_path)) as connection:
        rows = connection.execute(
            "SELECT * FROM audit_log WHERE incident_id = ? ORDER BY id", (incident_id,)
        ).fetchall()
    return [_decode_row(row) for row in rows]


# ============= Model calls =============


def record_model_calls(
    incident_id: str,
    node: str,
    model: str,
    calls_list: list[dict],
    db_path: str | Path | None = None,
) -> None:
    """
    Store the requests that a graph node made to its model, one row per attempt, so that a run
    can be read afterwards and each step's tokens and time are known.

    Parameters
    ----------
    incident_id : str
        Incident id.
    node : str
        Graph node.
    model : str
        Model id.
    calls_list : list[dict]
        `calls` of `LLMClient.structured`: `{messages, reply, usage, seconds, cached, error}`;
        `usage` is the provider's own count of input, cached, output and reasoning tokens.
    db_path : str | Path | None
        Database path; settings when None.
    """
    now = utc_now_iso()
    with closing(_connect(db_path)) as connection:
        connection.executemany(
            """
            INSERT INTO model_calls (ts, incident_id, node, model, attempt, messages, reply,
                                     error, usage, seconds, cached)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    now,
                    incident_id,
                    node,
                    model,
                    attempt,
                    json.dumps(call["messages"]),
                    call.get("reply"),
                    call.get("error"),
                    json.dumps(call["usage"]) if call.get("usage") is not None else None,
                    call.get("seconds"),
                    call.get("cached"),
                )
                for attempt, call in enumerate(calls_list, start=1)
            ],
        )
        connection.commit()


def read_model_calls(incident_id: str, db_path: str | Path | None = None) -> list[dict]:
    """
    Return the model calls of an incident in the order they were made.

    Parameters
    ----------
    incident_id : str
        Incident id.
    db_path : str | Path | None
        Database path; settings when None.

    Returns
    -------
    calls_list : list[dict]
        Rows with `messages` and `usage` decoded.
    """
    with closing(_connect(db_path)) as connection:
        rows = connection.execute(
            "SELECT * FROM model_calls WHERE incident_id = ? ORDER BY id", (incident_id,)
        ).fetchall()
    return [_decode_row(row) for row in rows]

"""HTTP client for the executor service, with the same `execute` signature as the
in-process executor."""

import httpx

# ============= Constants =============

EXECUTE_TIMEOUT_SECONDS = 240.0


class ExecutorClient:
    """Calls `POST /execute` on the executor service."""

    def __init__(self, base_url: str, token: str, http_client: httpx.Client | None = None):
        """
        Bind the client to the executor service.

        Parameters
        ----------
        base_url : str
            Executor service URL.
        token : str
            Shared executor token.
        http_client : httpx.Client | None
            Injected client for tests.
        """
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.http_client = http_client or httpx.Client(timeout=EXECUTE_TIMEOUT_SECONDS)

    def execute(
        self,
        incident_id: str,
        action: str,
        params: dict,
        approver: str | None,
        o_dry_run: bool = False,
        o_enable_boundary_validation: bool = True,
        approved_at: str | None = None,
    ) -> dict:
        """
        Request execution; transport failures become a failed result instead of raising.

        Parameters
        ----------
        incident_id : str
            Incident id.
        action : str
            Action name.
        params : dict
            Parameters.
        approver : str | None
            Approver id.
        o_dry_run : bool
            Dry run.
        o_enable_boundary_validation : bool
            Re-validation toggle.
        approved_at : str | None
            ISO time of the approval; the service refuses a request without it.

        Returns
        -------
        result : dict
            Executor result.
        """
        try:
            response = self.http_client.post(
                f"{self.base_url}/execute",
                json={
                    "incident_id": incident_id,
                    "action": action,
                    "params": params,
                    "approver": approver,
                    "o_dry_run": o_dry_run,
                    "o_enable_boundary_validation": o_enable_boundary_validation,
                    "approved_at": approved_at,
                },
                headers={"X-Executor-Token": self.token},
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            return {"ok": False, "action": action, "params": params, "error": str(error)}
        return response.json()

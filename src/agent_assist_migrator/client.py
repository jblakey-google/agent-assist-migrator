"""REST API client for Dialogflow v2beta1, Companion Workflows, and CES."""

from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

from agent_assist_migrator.auth import AuthMode, get_access_token


class ApiError(RuntimeError):
    """Represents an HTTP error returned by a Google Cloud REST endpoint."""

    def __init__(
        self,
        status_code: int,
        method: str,
        url: str,
        message: str,
        body: Optional[dict[str, Any]] = None,
    ) -> None:
        """Initializes an ApiError.

        Args:
            status_code: HTTP status code.
            method: HTTP method (GET, POST, PATCH, DELETE).
            url: Full request URL.
            message: Human-readable error summary.
            body: Optional parsed JSON error response.
        """
        super().__init__(f"{method} {url} failed ({status_code}): {message}")
        self.status_code = status_code
        self.method = method
        self.url = url
        self.message = message
        self.body = body or {}

    def is_not_found(self) -> bool:
        """Returns True if this error represents HTTP 404."""
        return self.status_code == 404

    def is_already_exists(self) -> bool:
        """Returns True if this error represents HTTP 409 ALREADY_EXISTS."""
        return self.status_code == 409

    def is_unimplemented(self) -> bool:
        """Returns True if endpoint is gated/unimplemented (404/501)."""
        if self.status_code == 501:
            return True
        if self.status_code == 404:
            err = self.body.get("error", {})
            status_str = str(err.get("status", "")).upper()
            msg_str = str(err.get("message", self.message)).upper()
            return ("UNIMPLEMENTED" in status_str or
                    "METHOD NOT FOUND" in msg_str or "NOT FOUND" in status_str)
        return False


def dialogflow_base_url(location: str) -> str:
    """Returns the Dialogflow REST base URL for a GCP location.

    Args:
        location: Dialogflow location (e.g. ``'global'``, ``'us'``,
            ``'northamerica-northeast1'``).

    Returns:
        HTTPS base URL without trailing slash.
    """
    if location == "global":
        return "https://dialogflow.googleapis.com"
    return f"https://{location}-dialogflow.googleapis.com"


def ces_base_url(location: str = "global") -> str:
    """Returns the CES REST base URL.

    Args:
        location: Unused; CES routes all regions through ``ces.googleapis.com``
            with the location embedded in the resource path.

    Returns:
        HTTPS base URL without trailing slash.
    """
    del location
    return "https://ces.googleapis.com"


def _build_ssl_context() -> ssl.SSLContext:
    """Builds an SSLContext honoring macOS ``/etc/ssl/cert.pem`` if present."""
    for cafile in ("/etc/ssl/cert.pem",):
        try:
            return ssl.create_default_context(cafile=cafile)
        except FileNotFoundError:
            continue
    return ssl.create_default_context()


class DialogflowRestClient:
    """Dependency-free REST client for Dialogflow v2beta1 and CES v1beta."""

    def __init__(
        self,
        project_id: str,
        location: str = "global",
        auth_mode: AuthMode = "auto",
        access_token: Optional[str] = None,
        quota_project: Optional[str] = None,
        timeout_seconds: float = 60.0,
        max_retries: int = 3,
        opener: Optional[Callable[..., Any]] = None,
    ) -> None:
        """Initializes the DialogflowRestClient.

        Args:
            project_id: Target/source GCP project ID.
            location: GCP region or multi-region (default: ``'global'``).
            auth_mode: Token resolution mode (``'auto'``, ``'adc'``,
                ``'user'``, or ``'env'``).
            access_token: Optional explicit OAuth 2.0 bearer token.
            quota_project: Optional ``x-goog-user-project`` override; defaults
                to ``project_id``.
            timeout_seconds: HTTP request timeout in seconds.
            max_retries: Maximum retries for transient 429/5xx failures.
            opener: Optional custom URL opener for unit testing.
        """
        self.project_id = project_id
        self.location = location
        self.quota_project = quota_project or project_id
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self._token = get_access_token(mode=auth_mode,
                                       explicit_token=access_token)
        self._base_url = dialogflow_base_url(location)
        self._ces_url = ces_base_url(location)
        self._ssl_ctx = _build_ssl_context()
        self._opener = opener
        self._project_number: Optional[str] = None
        self._project_number_checked = False

    def get_project_number(self) -> Optional[str]:
        """Returns the numeric GCP project number if resolvable, else None."""
        if self._project_number_checked:
            return self._project_number
        self._project_number_checked = True
        try:
            resp = self.request(
                "GET",
                f"/v1/projects/{self.project_id}",
                base_url="https://cloudresourcemanager.googleapis.com",
            )
            num = resp.get("projectNumber")
            if isinstance(num, str) and num:
                self._project_number = num
        except ApiError:
            self._project_number = None
        return self._project_number

    @property
    def parent(self) -> str:
        """Returns ``projects/{project_id}/locations/{location}``."""
        return f"projects/{self.project_id}/locations/{self.location}"

    def for_scope(self, project_id: str,
                  location: str) -> "DialogflowRestClient":
        """Returns a client sharing credentials/opener for another scope."""
        return DialogflowRestClient(
            project_id=project_id,
            location=location,
            access_token=self._token,
            quota_project=self.quota_project,
            timeout_seconds=self.timeout_seconds,
            max_retries=self.max_retries,
            opener=self._opener,
        )

    def request(
        self,
        method: str,
        path: str,
        query_params: Optional[dict[str, str]] = None,
        body: Optional[dict[str, Any]] = None,
        base_url: Optional[str] = None,
    ) -> dict[str, Any]:
        """Executes an authenticated REST call with transient retry support.

        Args:
            method: HTTP method.
            path: API path starting with ``/``.
            query_params: Optional query string parameters.
            body: Optional JSON request body.
            base_url: Optional base URL override (defaults to Dialogflow URL).

        Returns:
            Parsed JSON response dict (empty dict for empty responses).

        Raises:
            ApiError: If the server returns a non-2xx HTTP status.
        """
        root = base_url or self._base_url
        url = f"{root}{path}"
        if query_params:
            clean_params = {
                k: v for k, v in query_params.items() if v is not None
            }
            if clean_params:
                url = f"{url}?{urllib.parse.urlencode(clean_params)}"

        headers = {
            "Authorization": f"Bearer {self._token}",
            "x-goog-user-project": self.quota_project,
            "Accept": "application/json",
        }
        data: Optional[bytes] = None
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            data = json.dumps(body).encode("utf-8")

        attempt = 0
        while True:
            attempt += 1
            req = urllib.request.Request(url,
                                         data=data,
                                         headers=headers,
                                         method=method)
            try:
                if self._opener is not None:
                    resp = self._opener(req, timeout=self.timeout_seconds)
                    with resp:
                        raw = resp.read().decode("utf-8")
                else:
                    with urllib.request.urlopen(
                            req,
                            timeout=self.timeout_seconds,
                            context=self._ssl_ctx,
                    ) as resp:
                        raw = resp.read().decode("utf-8")
                if not raw:
                    return {}
                return json.loads(raw)
            except urllib.error.HTTPError as err:
                raw_err = err.read().decode("utf-8", errors="replace")
                parsed_err: dict[str, Any] = {}
                message = raw_err
                try:
                    parsed_err = json.loads(raw_err)
                    message = parsed_err.get("error",
                                             {}).get("message", raw_err)
                except json.JSONDecodeError:
                    pass

                if (err.code in (429, 500, 502, 503, 504) and
                        attempt <= self.max_retries):
                    time.sleep(min(2**(attempt - 1), 8))
                    continue

                raise ApiError(
                    status_code=err.code,
                    method=method,
                    url=url,
                    message=message,
                    body=parsed_err,
                ) from err

    def _list_paginated(
        self,
        path: str,
        item_keys: tuple[str, ...],
        extra_params: Optional[dict[str, str]] = None,
        base_url: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Fetches all pages from a standard GCP list endpoint."""
        items: list[dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            params = dict(extra_params or {})
            if page_token:
                params["pageToken"] = page_token
            resp = self.request("GET",
                                path,
                                query_params=params,
                                base_url=base_url)
            for key in item_keys:
                if key in resp and isinstance(resp[key], list):
                    items.extend(resp[key])
                    break
            page_token = resp.get("nextPageToken") or resp.get(
                "next_page_token")
            if not page_token:
                break
        return items

    # ------------------------------------------------------------------
    # Conversation Profiles
    # ------------------------------------------------------------------

    def list_conversation_profiles(self) -> list[dict[str, Any]]:
        """Lists all ConversationProfiles in ``parent``."""
        return self._list_paginated(
            f"/v2beta1/{self.parent}/conversationProfiles",
            ("conversationProfiles",),
        )

    def get_conversation_profile(self, name_or_id: str) -> dict[str, Any]:
        """Retrieves a single ConversationProfile."""
        profile_id = name_or_id.split("/")[-1]
        return self.request(
            "GET",
            f"/v2beta1/{self.parent}/conversationProfiles/{profile_id}",
        )

    def create_conversation_profile(self, payload: dict[str,
                                                        Any]) -> dict[str, Any]:
        """Creates a new ConversationProfile."""
        return self.request(
            "POST",
            f"/v2beta1/{self.parent}/conversationProfiles",
            body=payload,
        )

    def patch_conversation_profile(
        self,
        name_or_id: str,
        payload: dict[str, Any],
        update_mask: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Updates an existing ConversationProfile."""
        profile_id = name_or_id.split("/")[-1]
        params = ({
            "updateMask": ",".join(update_mask)
        } if update_mask else None)
        return self.request(
            "PATCH",
            f"/v2beta1/{self.parent}/conversationProfiles/{profile_id}",
            query_params=params,
            body=payload,
        )

    def delete_conversation_profile(self, name_or_id: str) -> dict[str, Any]:
        """Deletes a ConversationProfile."""
        profile_id = name_or_id.split("/")[-1]
        return self.request(
            "DELETE",
            f"/v2beta1/{self.parent}/conversationProfiles/{profile_id}",
        )

    # ------------------------------------------------------------------
    # Companion Agents
    # ------------------------------------------------------------------

    def list_companion_agents(self) -> list[dict[str, Any]]:
        """Lists all CompanionAgents in ``parent``."""
        return self._list_paginated(
            f"/v2beta1/{self.parent}/companionAgents",
            ("companionAgents",),
        )

    def get_companion_agent(self, name_or_id: str) -> dict[str, Any]:
        """Retrieves a single CompanionAgent."""
        agent_id = name_or_id.split("/")[-1]
        return self.request(
            "GET",
            f"/v2beta1/{self.parent}/companionAgents/{agent_id}",
        )

    def create_companion_agent(
        self,
        payload: dict[str, Any],
        companion_agent_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Creates a CompanionAgent, optionally with a custom ID."""
        params = ({
            "companionAgentId": companion_agent_id
        } if companion_agent_id else None)
        return self.request(
            "POST",
            f"/v2beta1/{self.parent}/companionAgents",
            query_params=params,
            body=payload,
        )

    def patch_companion_agent(
        self,
        name_or_id: str,
        payload: dict[str, Any],
        update_mask: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Updates an existing CompanionAgent."""
        agent_id = name_or_id.split("/")[-1]
        params = ({
            "updateMask": ",".join(update_mask)
        } if update_mask else None)
        return self.request(
            "PATCH",
            f"/v2beta1/{self.parent}/companionAgents/{agent_id}",
            query_params=params,
            body=payload,
        )

    def delete_companion_agent(self, name_or_id: str) -> dict[str, Any]:
        """Deletes a CompanionAgent."""
        agent_id = name_or_id.split("/")[-1]
        return self.request(
            "DELETE",
            f"/v2beta1/{self.parent}/companionAgents/{agent_id}",
        )

    # ------------------------------------------------------------------
    # Companion Agent Workflows (v2beta1 gated endpoint)
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_version_type(version_type: Optional[str]) -> Optional[str]:
        if not version_type:
            return None
        upper = version_type.strip().upper()
        if upper in ("LIVE", "VERSION_TYPE_LIVE"):
            return "COMPANION_AGENT_WORKFLOW_VERSION_TYPE_LIVE"
        if upper in ("DRAFT", "VERSION_TYPE_DRAFT"):
            return "COMPANION_AGENT_WORKFLOW_VERSION_TYPE_DRAFT"
        return version_type

    def list_workflows(
        self,
        version_type: Optional[str] = None,
        expand_nested_workflows: bool = False,
    ) -> list[dict[str, Any]]:
        """Lists CompanionAgentWorkflows in ``parent``."""
        params: dict[str, str] = {}
        norm_vt = self._normalize_version_type(version_type)
        if norm_vt:
            params["versionType"] = norm_vt
        if expand_nested_workflows:
            params["expandNestedWorkflows"] = "true"
        return self._list_paginated(
            f"/v2beta1/{self.parent}/companionAgentWorkflows",
            ("companionAgentWorkflows", "companion_agent_workflows"),
            extra_params=params or None,
        )

    def get_workflow(
        self,
        name_or_id: str,
        version_type: Optional[str] = None,
        expand_nested_workflows: bool = False,
    ) -> dict[str, Any]:
        """Retrieves a single CompanionAgentWorkflow."""
        wf_id = name_or_id.split("/")[-1]
        params: dict[str, str] = {}
        norm_vt = self._normalize_version_type(version_type)
        if norm_vt:
            params["versionType"] = norm_vt
        if expand_nested_workflows:
            params["expandNestedWorkflows"] = "true"
        return self.request(
            "GET",
            f"/v2beta1/{self.parent}/companionAgentWorkflows/{wf_id}",
            query_params=params or None,
        )

    def create_workflow(
        self,
        payload: dict[str, Any],
        workflow_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Creates a CompanionAgentWorkflow."""
        body = (payload.get("companion_agent_workflow") or
                payload.get("companionAgentWorkflow") or payload)
        params = ({
            "companionAgentWorkflowId": workflow_id
        } if workflow_id else None)
        return self.request(
            "POST",
            f"/v2beta1/{self.parent}/companionAgentWorkflows",
            query_params=params,
            body=body,
        )

    def patch_workflow(
        self,
        name_or_id: str,
        payload: dict[str, Any],
        update_mask: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Updates an existing CompanionAgentWorkflow."""
        wf_id = name_or_id.split("/")[-1]
        params = ({
            "updateMask": ",".join(update_mask)
        } if update_mask else None)
        return self.request(
            "PATCH",
            f"/v2beta1/{self.parent}/companionAgentWorkflows/{wf_id}",
            query_params=params,
            body=payload,
        )

    def publish_workflow(self,
                         name_or_id: str,
                         mark_live: bool = True) -> dict[str, Any]:
        """Publishes a CompanionAgentWorkflow draft version."""
        wf_id = name_or_id.split("/")[-1]
        return self.request(
            "POST",
            f"/v2beta1/{self.parent}/companionAgentWorkflows/{wf_id}:publish",
            body={"mark_live": mark_live},
        )

    def list_workflow_versions(self, name_or_id: str) -> list[dict[str, Any]]:
        """Lists published versions of a CompanionAgentWorkflow."""
        wf_id = name_or_id.split("/")[-1]
        return self._list_paginated(
            f"/v2beta1/{self.parent}/companionAgentWorkflows/{wf_id}/versions",
            ("companionAgentWorkflowVersions",
             "companion_agent_workflow_versions"),
        )

    def delete_workflow(self,
                        name_or_id: str,
                        force: bool = True) -> dict[str, Any]:
        """Deletes a CompanionAgentWorkflow (with versions if ``force``)."""
        wf_id = name_or_id.split("/")[-1]
        params = {"force": "true"} if force else None
        return self.request(
            "DELETE",
            f"/v2beta1/{self.parent}/companionAgentWorkflows/{wf_id}",
            query_params=params,
        )

    # ------------------------------------------------------------------
    # Generators
    # ------------------------------------------------------------------

    def list_generators(self) -> list[dict[str, Any]]:
        """Lists all Generators in ``parent``."""
        return self._list_paginated(
            f"/v2beta1/{self.parent}/generators",
            ("generators",),
        )

    def get_generator(self, name_or_id: str) -> dict[str, Any]:
        """Retrieves a single Generator."""
        gen_id = name_or_id.split("/")[-1]
        return self.request(
            "GET",
            f"/v2beta1/{self.parent}/generators/{gen_id}",
        )

    def create_generator(
        self,
        payload: dict[str, Any],
        generator_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Creates a Generator, optionally with a custom ID."""
        params = {"generatorId": generator_id} if generator_id else None
        return self.request(
            "POST",
            f"/v2beta1/{self.parent}/generators",
            query_params=params,
            body=payload,
        )

    def patch_generator(
        self,
        name_or_id: str,
        payload: dict[str, Any],
        update_mask: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Updates an existing Generator."""
        gen_id = name_or_id.split("/")[-1]
        params = ({
            "updateMask": ",".join(update_mask)
        } if update_mask else None)
        return self.request(
            "PATCH",
            f"/v2beta1/{self.parent}/generators/{gen_id}",
            query_params=params,
            body=payload,
        )

    def delete_generator(self, name_or_id: str) -> dict[str, Any]:
        """Deletes a Generator."""
        gen_id = name_or_id.split("/")[-1]
        return self.request(
            "DELETE",
            f"/v2beta1/{self.parent}/generators/{gen_id}",
        )

    # ------------------------------------------------------------------
    # Tools
    # ------------------------------------------------------------------

    def list_tools(self) -> list[dict[str, Any]]:
        """Lists all Dialogflow v2beta1 Tools in ``parent``."""
        return self._list_paginated(
            f"/v2beta1/{self.parent}/tools",
            ("tools",),
        )

    def get_tool(self, name_or_id: str) -> dict[str, Any]:
        """Retrieves a single Tool."""
        tool_id = name_or_id.split("/")[-1]
        return self.request(
            "GET",
            f"/v2beta1/{self.parent}/tools/{tool_id}",
        )

    def create_tool(
        self,
        payload: dict[str, Any],
        tool_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Creates a Tool, optionally with a custom ID."""
        params = {"toolId": tool_id} if tool_id else None
        return self.request(
            "POST",
            f"/v2beta1/{self.parent}/tools",
            query_params=params,
            body=payload,
        )

    def patch_tool(
        self,
        name_or_id: str,
        payload: dict[str, Any],
        update_mask: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Updates an existing Tool."""
        tool_id = name_or_id.split("/")[-1]
        params = ({
            "updateMask": ",".join(update_mask)
        } if update_mask else None)
        return self.request(
            "PATCH",
            f"/v2beta1/{self.parent}/tools/{tool_id}",
            query_params=params,
            body=payload,
        )

    def delete_tool(self, name_or_id: str) -> dict[str, Any]:
        """Deletes a Tool."""
        tool_id = name_or_id.split("/")[-1]
        return self.request(
            "DELETE",
            f"/v2beta1/{self.parent}/tools/{tool_id}",
        )

    # ------------------------------------------------------------------
    # Knowledge Bases & Documents
    # ------------------------------------------------------------------

    def list_knowledge_bases(self) -> list[dict[str, Any]]:
        """Lists all KnowledgeBases in ``parent``."""
        return self._list_paginated(
            f"/v2beta1/{self.parent}/knowledgeBases",
            ("knowledgeBases",),
        )

    def get_knowledge_base(self, name_or_id: str) -> dict[str, Any]:
        """Retrieves a single KnowledgeBase."""
        kb_id = name_or_id.split("/")[-1]
        return self.request(
            "GET",
            f"/v2beta1/{self.parent}/knowledgeBases/{kb_id}",
        )

    def create_knowledge_base(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Creates a KnowledgeBase."""
        return self.request(
            "POST",
            f"/v2beta1/{self.parent}/knowledgeBases",
            body=payload,
        )

    def patch_knowledge_base(
        self,
        name_or_id: str,
        payload: dict[str, Any],
        update_mask: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Updates an existing KnowledgeBase."""
        kb_id = name_or_id.split("/")[-1]
        params = ({
            "updateMask": ",".join(update_mask)
        } if update_mask else None)
        return self.request(
            "PATCH",
            f"/v2beta1/{self.parent}/knowledgeBases/{kb_id}",
            query_params=params,
            body=payload,
        )

    def delete_knowledge_base(self,
                              name_or_id: str,
                              force: bool = True) -> dict[str, Any]:
        """Deletes a KnowledgeBase (and documents when ``force=True``)."""
        kb_id = name_or_id.split("/")[-1]
        params = {"force": "true"} if force else None
        return self.request(
            "DELETE",
            f"/v2beta1/{self.parent}/knowledgeBases/{kb_id}",
            query_params=params,
        )

    def list_documents(self, kb_name_or_id: str) -> list[dict[str, Any]]:
        """Lists all Documents inside a KnowledgeBase."""
        kb_id = kb_name_or_id.split("/")[-1]
        return self._list_paginated(
            f"/v2beta1/{self.parent}/knowledgeBases/{kb_id}/documents",
            ("documents",),
        )

    def create_document(self, kb_name_or_id: str,
                        payload: dict[str, Any]) -> dict[str, Any]:
        """Creates a Document inside a KnowledgeBase."""
        kb_id = kb_name_or_id.split("/")[-1]
        return self.request(
            "POST",
            f"/v2beta1/{self.parent}/knowledgeBases/{kb_id}/documents",
            body=payload,
        )

    def delete_document(self, kb_name_or_id: str,
                        doc_name_or_id: str) -> dict[str, Any]:
        """Deletes a Document inside a KnowledgeBase."""
        kb_id = kb_name_or_id.split("/")[-1]
        doc_id = doc_name_or_id.split("/")[-1]
        return self.request(
            "DELETE",
            f"/v2beta1/{self.parent}/knowledgeBases/{kb_id}/documents/{doc_id}",
        )

    # ------------------------------------------------------------------
    # CES v1beta Apps (for referenced cesToolSpecs / toolsetTools)
    # ------------------------------------------------------------------

    def list_ces_apps(self) -> list[dict[str, Any]]:
        """Lists CES apps in ``parent``."""
        return self._list_paginated(
            f"/v1beta/{self.parent}/apps",
            ("apps",),
            base_url=self._ces_url,
        )

    def get_ces_app(self, app_name: str) -> dict[str, Any]:
        """Retrieves a CES app resource."""
        return self.request(
            "GET",
            f"/v1beta/{app_name}",
            base_url=self._ces_url,
        )

    def _poll_ces_operation(
        self,
        operation: dict[str, Any],
        poll_interval: float = 1.0,
        max_wait: float = 120.0,
    ) -> dict[str, Any]:
        """Polls a CES long-running operation until completion."""
        op_name = operation.get("name", "")
        deadline = time.monotonic() + max_wait
        current = operation
        while not current.get("done", False):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for CES operation {op_name}")
            time.sleep(poll_interval)
            current = self.request(
                "GET",
                f"/v1beta/{op_name}",
                base_url=self._ces_url,
            )
        if "error" in current:
            raise ApiError(
                status_code=500,
                method="OP",
                url=f"{self._ces_url}/v1beta/{op_name}",
                message=current["error"].get("message", str(current["error"])),
                body={"error": current["error"]},
            )
        return current.get("response", {})

    def export_ces_app(self,
                       app_name: str,
                       export_format: str = "JSON") -> dict[str, Any]:
        """Exports a CES app via ``apps:exportApp``."""
        op = self.request(
            "POST",
            f"/v1beta/{app_name}:exportApp",
            body={"exportFormat": export_format},
            base_url=self._ces_url,
        )
        return self._poll_ces_operation(op)

    def import_ces_app(
        self,
        app_content_b64: str,
        display_name: Optional[str] = None,
        app_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Imports a CES app via ``apps:importApp``."""
        body: dict[str, Any] = {"appContent": app_content_b64}
        if display_name and not app_id:
            body["displayName"] = display_name
        if app_id:
            body["appId"] = app_id
        op = self.request(
            "POST",
            f"/v1beta/{self.parent}/apps:importApp",
            body=body,
            base_url=self._ces_url,
        )
        return self._poll_ces_operation(op)

    def create_ces_app(
        self,
        payload: dict[str, Any],
        app_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Creates a CES app via ``apps.create``."""
        params = {"appId": app_id} if app_id else None
        op = self.request(
            "POST",
            f"/v1beta/{self.parent}/apps",
            query_params=params,
            body=payload,
            base_url=self._ces_url,
        )
        return self._poll_ces_operation(op)

    def delete_ces_app(self, app_name: str) -> dict[str, Any]:
        """Deletes a CES app via ``apps.delete``."""
        op = self.request(
            "DELETE",
            f"/v1beta/{app_name}",
            base_url=self._ces_url,
        )
        return self._poll_ces_operation(op)

    def list_ces_tools(self, app_name: str) -> list[dict[str, Any]]:
        """Lists Tools inside a CES v1beta app."""
        return self._list_paginated(
            f"/v1beta/{app_name}/tools",
            ("tools",),
            base_url=self._ces_url,
        )

    def create_ces_tool(
        self,
        app_name: str,
        payload: dict[str, Any],
        tool_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Creates a Tool inside a CES v1beta app."""
        params = {"toolId": tool_id} if tool_id else None
        return self.request(
            "POST",
            f"/v1beta/{app_name}/tools",
            query_params=params,
            body=payload,
            base_url=self._ces_url,
        )

    def patch_ces_tool(
        self,
        tool_name: str,
        payload: dict[str, Any],
        update_mask: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Updates an existing Tool inside a CES v1beta app."""
        params = ({
            "updateMask": ",".join(update_mask)
        } if update_mask else None)
        return self.request(
            "PATCH",
            f"/v1beta/{tool_name}",
            query_params=params,
            body=payload,
            base_url=self._ces_url,
        )

    def delete_ces_tool(self, tool_name: str) -> dict[str, Any]:
        """Deletes a Tool inside a CES v1beta app."""
        return self.request(
            "DELETE",
            f"/v1beta/{tool_name}",
            base_url=self._ces_url,
        )

    def list_ces_toolsets(self, app_name: str) -> list[dict[str, Any]]:
        """Lists Toolsets inside a CES v1beta app."""
        return self._list_paginated(
            f"/v1beta/{app_name}/toolsets",
            ("toolsets",),
            base_url=self._ces_url,
        )

    def create_ces_toolset(
        self,
        app_name: str,
        payload: dict[str, Any],
        toolset_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Creates a Toolset inside a CES v1beta app."""
        params = {"toolsetId": toolset_id} if toolset_id else None
        return self.request(
            "POST",
            f"/v1beta/{app_name}/toolsets",
            query_params=params,
            body=payload,
            base_url=self._ces_url,
        )

    def patch_ces_toolset(
        self,
        toolset_name: str,
        payload: dict[str, Any],
        update_mask: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Updates an existing Toolset inside a CES v1beta app."""
        params = ({
            "updateMask": ",".join(update_mask)
        } if update_mask else None)
        return self.request(
            "PATCH",
            f"/v1beta/{toolset_name}",
            query_params=params,
            body=payload,
            base_url=self._ces_url,
        )

    def delete_ces_toolset(self, toolset_name: str) -> dict[str, Any]:
        """Deletes a Toolset inside a CES v1beta app."""
        return self.request(
            "DELETE",
            f"/v1beta/{toolset_name}",
            base_url=self._ces_url,
        )

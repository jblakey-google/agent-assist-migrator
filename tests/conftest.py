"""Shared fake Dialogflow/CES REST server for offline unit & integration tests."""

from __future__ import annotations

import copy
import io
import json
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

import pytest


class _FakeHttpResponse:
    """Minimal context-manager HTTP response compatible with urllib."""

    def __init__(self, data: dict[str, Any], status: int = 200) -> None:
        self._raw = json.dumps(data).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None


class FakeCloudStore:
    """In-memory multi-project Dialogflow v2beta1 + CES mock backend."""

    def __init__(self) -> None:
        self.resources: dict[str, dict[str, Any]] = {}
        self.workflows_allowlisted_projects: set[str] = set()
        self.ces_exports: dict[str, str] = {}
        self.published_workflows: list[str] = []
        self._seq = 0

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def add(self, item: dict[str, Any]) -> dict[str, Any]:
        stored = copy.deepcopy(item)
        self.resources[stored["name"]] = stored
        return stored

    def opener(self, req: urllib.request.Request, timeout: float = 60.0) -> Any:
        del timeout
        method = req.get_method()
        parsed = urllib.parse.urlparse(req.full_url)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        body = json.loads(req.data.decode("utf-8")) if req.data else {}

        # Handle CES v1beta endpoints
        if path.startswith("/v1beta/"):
            return self._handle_ces(method, path, body, req.full_url)

        if not path.startswith("/v2beta1/"):
            raise self._http_error(404, req.full_url, "Unknown path")

        rel = path[len("/v2beta1/"):]

        # :publish action on companionAgentWorkflows
        if method == "POST" and rel.endswith(":publish"):
            wf_name = rel[:-len(":publish")]
            if wf_name not in self.resources:
                raise self._http_error(404, req.full_url, "Workflow not found")
            self.published_workflows.append(wf_name)
            return _FakeHttpResponse(self.resources[wf_name])

        parts = rel.split("/")
        # projects/{p}/locations/{l}/companionAgentWorkflows/{wf}/versions
        if (len(parts) == 7 and parts[4] == "companionAgentWorkflows" and
                parts[6] == "versions" and method == "GET"):
            wf_name = "/".join(parts[:6])
            versions = [{
                "name": f"{wf_name}/versions/1",
                "live": True,
            }] if wf_name in self.published_workflows else []
            return _FakeHttpResponse(
                {"companionAgentWorkflowVersions": versions})
        # projects/{p}/locations/{l}/{collection}
        if len(parts
              ) == 5 and parts[0] == "projects" and parts[2] == "locations":
            project, _, collection = parts[1], parts[3], parts[4]
            if (collection == "companionAgentWorkflows" and
                    project not in self.workflows_allowlisted_projects):
                raise self._http_error(
                    404,
                    req.full_url,
                    "Method not found.",
                    status_str="UNIMPLEMENTED",
                )
            if method == "GET":
                prefix = f"{rel}/"
                matched = [
                    copy.deepcopy(v)
                    for k, v in sorted(self.resources.items())
                    if k.startswith(prefix) and "/" not in k[len(prefix):]
                ]
                return _FakeHttpResponse({collection: matched})

            if method == "POST":
                return self._create(collection, rel, query, body, req.full_url)

        # projects/{p}/locations/{l}/knowledgeBases/{kb}/documents
        if (len(parts) == 7 and parts[4] == "knowledgeBases" and
                parts[6] == "documents"):
            if method == "GET":
                prefix = f"{rel}/"
                matched = [
                    copy.deepcopy(v)
                    for k, v in sorted(self.resources.items())
                    if k.startswith(prefix)
                ]
                return _FakeHttpResponse({"documents": matched})
            if method == "POST":
                doc_id = self._next_id("doc")
                doc = copy.deepcopy(body)
                doc["name"] = f"{rel}/{doc_id}"
                self.resources[doc["name"]] = doc
                return _FakeHttpResponse(doc)

        # Single resource GET / PATCH
        if method == "GET" and rel in self.resources:
            if ("/companionAgentWorkflows/" in rel and
                    parts[1] not in self.workflows_allowlisted_projects):
                raise self._http_error(
                    404,
                    req.full_url,
                    "Method not found.",
                    status_str="UNIMPLEMENTED",
                )
            return _FakeHttpResponse(copy.deepcopy(self.resources[rel]))

        if method == "PATCH" and rel in self.resources:
            return self._apply_patch(rel, query, body)

        if method == "DELETE" and rel in self.resources:
            self.resources.pop(rel, None)
            prefix = f"{rel}/"
            for child in [k for k in self.resources if k.startswith(prefix)]:
                self.resources.pop(child, None)
            return _FakeHttpResponse({})

        raise self._http_error(404, req.full_url, f"Not found: {rel}")

    def _apply_patch(
        self,
        rel: str,
        query: dict[str, list[str]],
        body: dict[str, Any],
    ) -> _FakeHttpResponse:
        """Applies a FieldMask-aware PATCH to a stored resource."""
        existing = copy.deepcopy(self.resources[rel])
        update_mask = query.get("updateMask", [""])[0]
        if update_mask:
            for field_name in update_mask.split(","):
                if field_name in body:
                    existing[field_name] = copy.deepcopy(body[field_name])
                else:
                    existing.pop(field_name, None)
        else:
            existing.update(copy.deepcopy(body))
        self.resources[rel] = existing
        return _FakeHttpResponse(copy.deepcopy(existing))

    def _create(
        self,
        collection: str,
        parent_collection: str,
        query: dict[str, list[str]],
        body: dict[str, Any],
        url: str,
    ) -> _FakeHttpResponse:
        if collection == "companionAgentWorkflows":
            payload = copy.deepcopy(
                body.get("companion_agent_workflow") or
                body.get("companionAgentWorkflow") or body)
            res_id = query.get("companionAgentWorkflowId",
                               [self._next_id("wf")])[0]
        elif collection == "companionAgents":
            payload = copy.deepcopy(body)
            res_id = query.get("companionAgentId", [self._next_id("ca")])[0]
        elif collection == "generators":
            payload = copy.deepcopy(body)
            res_id = query.get("generatorId", [self._next_id("gen")])[0]
        elif collection == "tools":
            payload = copy.deepcopy(body)
            res_id = query.get("toolId", [self._next_id("tool")])[0]
        elif collection == "knowledgeBases":
            payload = copy.deepcopy(body)
            res_id = self._next_id("kb")
        elif collection == "conversationProfiles":
            payload = copy.deepcopy(body)
            res_id = self._next_id("prof")
        else:
            raise self._http_error(404, url, f"Unknown collection {collection}")

        name = f"{parent_collection}/{res_id}"
        if name in self.resources:
            raise self._http_error(409, url, f"Already exists: {name}")
        payload["name"] = name
        self.resources[name] = payload
        return _FakeHttpResponse(copy.deepcopy(payload))

    def _handle_ces(self, method: str, path: str, body: dict[str, Any],
                    url: str) -> _FakeHttpResponse:
        rel = path[len("/v1beta/"):]
        parsed_query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        if method == "GET" and rel.endswith("/apps"):
            prefix = f"{rel}/"
            matched = [
                copy.deepcopy(v)
                for k, v in sorted(self.resources.items())
                if k.startswith(prefix) and "/" not in k[len(prefix):]
            ]
            return _FakeHttpResponse({"apps": matched})
        if method == "GET" and (rel.endswith("/tools") or
                                rel.endswith("/toolsets")):
            col = "tools" if rel.endswith("/tools") else "toolsets"
            prefix = f"{rel}/"
            matched = [
                copy.deepcopy(v)
                for k, v in sorted(self.resources.items())
                if k.startswith(prefix) and "/" not in k[len(prefix):]
            ]
            return _FakeHttpResponse({col: matched})
        if method == "POST" and (rel.endswith("/tools") or
                                 rel.endswith("/toolsets")):
            is_tool = rel.endswith("/tools")
            qkey = "toolId" if is_tool else "toolsetId"
            item_id = parsed_query.get(
                qkey,
                [self._next_id("cestool" if is_tool else "cestoolset")])[0]
            name = f"{rel}/{item_id}"
            if name in self.resources:
                raise self._http_error(409,
                                       url,
                                       f"Already exists: {name}",
                                       status_str="ALREADY_EXISTS")
            obj = copy.deepcopy(body)
            obj["name"] = name
            self.resources[name] = obj
            return _FakeHttpResponse(copy.deepcopy(obj))
        if method == "POST" and rel.endswith(":exportApp"):
            app_name = rel[:-len(":exportApp")]
            content = self.ces_exports.get(app_name, "e30=")
            return _FakeHttpResponse({
                "name": "projects/x/locations/us/operations/op-exp",
                "done": True,
                "response": {
                    "appContent": content
                },
            })
        if method == "POST" and rel.endswith("/apps:importApp"):
            parent_apps = rel[:-len(":importApp")]
            app_id = body.get("appId") or self._next_id("app")
            name = f"{parent_apps}/{app_id}"
            app_obj = {
                "name": name,
                "displayName": body.get("displayName", app_id),
            }
            if body.get("appContent"):
                app_obj["appContent"] = body["appContent"]
            self.resources[name] = app_obj
            return _FakeHttpResponse({
                "name": "projects/x/locations/us/operations/op-imp",
                "done": True,
                "response": app_obj,
            })
        if method == "GET" and rel in self.resources:
            return _FakeHttpResponse(copy.deepcopy(self.resources[rel]))
        if method == "PATCH" and rel in self.resources:
            return self._apply_patch(rel, parsed_query, body)
        if method == "DELETE" and rel in self.resources:
            self.resources.pop(rel, None)
            prefix = f"{rel}/"
            for child in [k for k in self.resources if k.startswith(prefix)]:
                self.resources.pop(child, None)
            return _FakeHttpResponse({
                "name": "projects/x/locations/us/operations/op-del",
                "done": True,
                "response": {},
            })
        raise self._http_error(404, url, f"CES not found: {rel}")

    @staticmethod
    def _http_error(code: int,
                    url: str,
                    message: str,
                    status_str: str = "NOT_FOUND") -> urllib.error.HTTPError:
        payload = json.dumps({
            "error": {
                "code": code,
                "message": message,
                "status": status_str
            }
        }).encode("utf-8")
        return urllib.error.HTTPError(
            url=url,
            code=code,
            msg=message,
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(payload),
        )


@pytest.fixture
def fake_store() -> FakeCloudStore:
    """Provides a seeded multi-project FakeCloudStore."""
    store = FakeCloudStore()
    store.workflows_allowlisted_projects.add("dev-proj")
    store.workflows_allowlisted_projects.add("prod-proj")

    # Seed dev-proj in us
    store.add({
        "name": "projects/dev-proj/locations/us/knowledgeBases/kb-src-1",
        "displayName": "Sample KB",
        "createTime": "2026-11-01T00:00:00Z",
    })
    store.add({
        "name":
            "projects/dev-proj/locations/us/knowledgeBases/kb-src-1/documents/doc-1",
        "displayName":
            "Sample FAQ",
        "mimeType":
            "text/plain",
        "knowledgeTypes": ["EXTRACTIVE_QA"],
        "contentUri":
            "gs://dev-proj-kb/faq.txt",
        "state":
            "STATE_ACTIVE",
    })
    store.add({
        "name": "projects/dev-proj/locations/us/tools/tool-billing",
        "displayName": "Billing Lookup",
        "toolKey": "billing_lookup",
        "openApiSpec": {
            "textSchema": "openapi: 3.0.0",
            "serviceDirectoryConfig": {
                "service":
                    "projects/dev-proj/locations/us/namespaces/ns/services/billing"
            },
            "authentication": {
                "apiKeyConfig": {
                    "keyName": "x-api-key",
                    "apiKey": "",
                }
            },
        },
        "createTime": "2026-11-01T00:00:00Z",
    })
    store.add({
        "name": "projects/dev-proj/locations/us/generators/gen-coach-1",
        "description": "Coaching Generator",
        "triggerEvent": "END_OF_UTTERANCE",
        "tools": ["projects/dev-proj/locations/us/tools/tool-billing"],
        "cesToolSpecs": [{
            "cesTool":
                "projects/dev-proj/locations/us/apps/ces-dev/tools/lookup_account"
        }],
        "agentCoachingContext": {
            "overarchingGuidance": "Assist the agent concisely."
        },
    })
    store.add({
        "name":
            "projects/dev-proj/locations/us/companionAgents/ca-sample-en",
        "displayName":
            "Sample Companion EN",
        "description":
            "Pilot companion",
        "cesToolSpecs": [{
            "cesTool":
                "projects/dev-proj/locations/us/apps/ces-dev/tools/lookup_account"
        }],
        "companionAgentWorkflowSpecs": [{
            "workflow":
                "projects/dev-proj/locations/us/companionAgentWorkflows/wf-1",
            "proactiveEnabled":
                True,
            "reactiveEnabled":
                True,
        }],
        "skillConfigs": [{
            "skillTriggeringEvent": "CUSTOMER_MESSAGE",
            "guidanceSkillConfig": {
                "overarchingGuidance":
                    "Verify caller identity first and run "
                    "projects/dev-proj/locations/us/companionAgentWorkflows/wf-1."
            },
        }],
    })
    store.add({
        "name":
            "projects/dev-proj/locations/us/companionAgentWorkflows/wf-1",
        "display_name":
            "Account Triage",
        "root_step_id":
            "step_1",
        "steps": [{
            "id":
                "step_1",
            "title":
                "Verify Identity",
            "actions": [{
                "system_action": {
                    "tool":
                        "projects/dev-proj/locations/us/apps/ces-dev/tools/lookup_account"
                }
            }],
        }],
    })
    store.add({
        "name": "projects/dev-proj/locations/us/conversationProfiles/prof-en-1",
        "displayName": "voice-companion-en",
        "languageCode": "en-US",
        "useBidiStreaming": True,
        "notificationConfig": {
            "topic": "projects/dev-proj/topics/aa-suggestions",
            "messageFormat": "JSON",
        },
        "humanAgentAssistantConfig": {
            "humanAgentSuggestionConfig": {
                "companionAgent":
                    "projects/dev-proj/locations/us/companionAgents/ca-sample-en",
                "generators": [
                    "projects/dev-proj/locations/us/generators/gen-coach-1"
                ],
                "featureConfigs": [{
                    "suggestionFeature": {
                        "type": "KNOWLEDGE_ASSIST"
                    },
                    "queryConfig": {
                        "knowledgeBaseQuerySource": {
                            "knowledgeBases": [
                                "projects/dev-proj/locations/us/knowledgeBases/kb-src-1"
                            ]
                        }
                    },
                }],
            }
        },
        "createTime": "2026-11-01T00:00:00Z",
        "updateTime": "2026-11-02T00:00:00Z",
    })
    store.add({
        "name": "projects/dev-proj/locations/us/apps/ces-dev",
        "displayName": "Sample CES Tools",
    })
    store.ces_exports[
        "projects/dev-proj/locations/us/apps/ces-dev"] = "UEsDBAoAAAA="
    return store

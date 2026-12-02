"""Deterministic BPMN 2.0 XML to CompanionAgentWorkflow JSON converter."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from typing import Any, Optional
import urllib.parse
import xml.etree.ElementTree as ET

from agent_assist_migrator.workflow_validator import (
    validate_workflow,
    validate_workflow_batch,
)

_PASSTHROUGH_TAGS = frozenset({
    "exclusiveGateway",
    "inclusiveGateway",
    "parallelGateway",
    "eventBasedGateway",
})

_BOILERPLATE_TASK_NAMES = frozenset({"initialize bo variables"})

_TW_EQ_RE = re.compile(r'tw\.local\.([A-Za-z0-9_.]+)\s*(==|!=)\s*"([^"]*)"')
_JS_MATCH_RE = re.compile(r"match\(/([^/]+)/[a-z]*\)", re.IGNORECASE)
_LEAD_NUM_RE = re.compile(r"^\d+[\s._-]*")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NL_FORBIDDEN_WORD_RE = re.compile(
    r"\b(?:contains|startswith|endswith|in|like|matches|is)\b",
    re.IGNORECASE,
)


class _HtmlTextExtractor(HTMLParser):
    """Minimal stdlib HTML-to-text converter preserving list structure."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str,
                        attrs: list[tuple[str, Optional[str]]]) -> None:
        del attrs
        low = tag.lower()
        if low in ("br", "p", "div"):
            self._chunks.append("\n")
        elif low == "li":
            self._chunks.append("\n- ")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("p", "div", "ul", "ol"):
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        self._chunks.append(data)

    def text(self) -> str:
        raw = "".join(self._chunks).replace("\xa0", " ")
        lines = [
            re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()
        ]
        cleaned = "\n".join(line for line in lines if line)
        return cleaned.strip()


def clean_html_text(raw: Optional[str]) -> str:
    """Strips HTML tags/entities into clean readable text."""
    if not raw:
        return ""
    parser = _HtmlTextExtractor()
    parser.feed(raw)
    parser.close()
    return parser.text()


def sanitize_id(value: str, fallback: str = "step") -> str:
    """Sanitizes step/variable/workflow IDs, removing disallowed '/' chars."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", value.replace("/",
                                                            "_")).strip("_")
    return cleaned or fallback


def _local_tag(elem: ET.Element) -> str:
    return elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag


def _decode_b64_text(raw: str) -> str:
    if not raw:
        return ""
    try:
        decoded = base64.b64decode(raw, validate=True).decode("utf-8", "ignore")
        return decoded.strip().strip('"').strip()
    except (ValueError, UnicodeDecodeError):
        return ""


def _parse_choice_options(
    elem: ET.Element,
    lang: str,
    b64_signalvalues: str,
) -> list[tuple[str, str]]:
    """Extracts ``(option_id, label)`` choices from stepSignals or base64."""
    primary = "stepSignalsFr" if lang == "fr" else "stepSignalsEn"
    fallback = "stepSignalsEn" if lang == "fr" else "stepSignalsFr"
    signals_html = ""
    for child in elem:
        ctag = _local_tag(child)
        if ctag == primary and child.text and child.text.strip():
            signals_html = child.text
            break
    if not signals_html:
        for child in elem:
            ctag = _local_tag(child)
            if ctag == fallback and child.text and child.text.strip():
                signals_html = child.text
                break

    options: list[tuple[str, str]] = []
    if signals_html:
        for pid, inner in re.findall(
                r"<p\b[^>]*\bid=['\"]([^'\"]+)['\"][^>]*>(.*?)</p>",
                signals_html,
                flags=re.IGNORECASE | re.DOTALL,
        ):
            opt_id = sanitize_id(pid, fallback="opt")
            label = clean_html_text(inner) or pid
            options.append((opt_id, label))

    if not options and b64_signalvalues:
        decoded = _decode_b64_text(b64_signalvalues)
        if decoded:
            for part in decoded.split("^"):
                part = part.strip()
                if part:
                    options.append((sanitize_id(part, fallback="opt"), part))
    return options


def _pick_child_text(elem: ET.Element, tags: tuple[str, ...]) -> str:
    for wanted in tags:
        for child in elem:
            if _local_tag(child) == wanted and child.text:
                cleaned = clean_html_text(child.text)
                if cleaned:
                    return cleaned
    return ""


def _clean_nl_label(raw: str) -> str:
    """Converts a BPMN sequenceFlow name into a clean natural-language label."""
    text = _LEAD_NUM_RE.sub("", raw.strip())
    text = _CAMEL_SPLIT_RE.sub(" ", text)
    text = text.replace("_", " ").replace("-", " ")
    text = re.sub(r"[=<>]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    # Avoid reserved word operators rejected inside standalone checks.
    words = [w for w in text.split() if not _NL_FORBIDDEN_WORD_RE.fullmatch(w)]
    return " ".join(words).strip()


def _parse_condition(
    raw_cond: str,
    edge_name: str,
    decision_var: Optional[str],
) -> tuple[bool, Optional[dict[str, Any]]]:
    """Converts BPMN condition/edge name into ``(is_default, CA cond)``."""
    stripped = raw_cond.strip()
    if stripped.upper() == "DEFAULT" or edge_name.lower().endswith("default"):
        return True, None

    decoded = urllib.parse.unquote(stripped).replace("\r",
                                                     " ").replace("\n", " ")
    if not decoded:
        nl = _clean_nl_label(edge_name)
        if nl and nl.lower() not in ("end", "continue", "done"):
            return False, {"naturalLanguageCondition": nl}
        return False, None

    # Attempt structured tw.local equality clause translation (up to 3 OR/AND).
    if "match(" not in decoded and "&&" not in decoded:
        parts = [
            p.strip() for p in re.split(r"\s*\|\|\s*", decoded) if p.strip()
        ]
        clauses: list[str] = []
        valid_eq = bool(parts) and len(parts) <= 3
        for part in parts:
            m = _TW_EQ_RE.fullmatch(part)
            if not m:
                valid_eq = False
                break
            var_raw, op, val = m.groups()
            target_var = (decision_var if decision_var and var_raw == "answer"
                          else sanitize_id(var_raw, "answer"))
            ca_op = "!=" if op == "!=" else "="
            safe_val = val.replace("'", "\\'")
            clauses.append(f"{target_var} {ca_op} '{safe_val}'")
        if valid_eq and clauses:
            return False, {"variableCondition": " OR ".join(clauses)}

    # Complex JS condition (e.g. regex match) -> human-readable NL condition.
    matches = _JS_MATCH_RE.findall(decoded)
    nl_from_edge = _clean_nl_label(edge_name)
    if nl_from_edge:
        return False, {"naturalLanguageCondition": nl_from_edge}
    if matches:
        tokens = " / ".join(matches)
        return False, {"naturalLanguageCondition": f"Matches {tokens}"}
    return False, {"naturalLanguageCondition": "Condition applies"}


@dataclass
class BpmnProcessMeta:
    """Lightweight metadata discovered when indexing BPMN XML files."""

    path: Path
    process_id: str
    workflow_id: str
    display_name: str
    has_links: bool = False


def index_bpmn_directory(xml_paths: list[Path]) -> dict[str, BpmnProcessMeta]:
    """Indexes BPMN files by ``processid`` attribute for subflow resolution."""
    index: dict[str, BpmnProcessMeta] = {}
    used_wf_ids: set[str] = set()
    for path in sorted(xml_paths):
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            continue
        process = None
        for elem in root.iter():
            if _local_tag(elem) == "process":
                process = elem
                break
        if process is None:
            continue
        pid = process.attrib.get("processid", "").strip()
        raw_name = (process.attrib.get("name") or path.stem).strip()
        base_id = sanitize_id(raw_name.lower(), fallback="workflow")[:56]
        wf_id = base_id
        suffix = 1
        while wf_id in used_wf_ids:
            suffix += 1
            wf_id = f"{base_id[:50]}_{suffix}"
        used_wf_ids.add(wf_id)

        has_links = any(
            _local_tag(e) == "task" and e.attrib.get("type") == "link"
            for e in root.iter())
        if pid:
            index[pid] = BpmnProcessMeta(
                path=path,
                process_id=pid,
                workflow_id=wf_id,
                display_name=raw_name[:63],
                has_links=has_links,
            )
    return index


def convert_bpmn_file(
    xml_path: Path,
    *,
    project_id: str = "PROJECT_ID",
    location: str = "global",
    lang: str = "en",
    tool_map: Optional[dict[str, Any]] = None,
    process_index: Optional[dict[str, BpmnProcessMeta]] = None,
    workflow_id: Optional[str] = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Converts one BPMN 2.0 XML file into a ``CompanionAgentWorkflow`` dict.

    Args:
        xml_path: Path to source BPMN ``.xml`` file.
        project_id: Target GCP project ID for generated ``name`` / child URIs.
        location: Target GCP location (default ``'global'``).
        lang: Preferred text language (``'en'`` or ``'fr'``).
        tool_map: Optional dictionary mapping task name/taskid/processid to
            CES tool/toolset or manual/drop overrides.
        process_index: Optional index of sibling BPMN processes for resolving
            ``type="link"`` or subprocess ``type="function"`` nodes.
        workflow_id: Optional explicit workflow ID override.

    Returns:
        Tuple ``(workflow_json, stats_dict)``.
    """
    tree = ET.parse(xml_path)
    root = tree.getroot()
    process = None
    for elem in root.iter():
        if _local_tag(elem) == "process":
            process = elem
            break
    if process is None:
        raise ValueError(f"No <bpmn:process> element found in {xml_path}")

    raw_name = (process.attrib.get("name") or xml_path.stem).strip()
    display_name = raw_name[:63]
    proc_id = process.attrib.get("processid", "").strip()
    meta_entry = (process_index or {}).get(proc_id)
    chosen_wf_id = sanitize_id(
        workflow_id or
        (meta_entry.workflow_id if meta_entry else raw_name.lower()),
        fallback="workflow",
    )[:63]

    desc_tags = (("serachDescriptionFr",
                  "serachDescriptionEn") if lang == "fr" else
                 ("serachDescriptionEn", "serachDescriptionFr"))
    description = _pick_child_text(root, desc_tags) or raw_name

    nodes: dict[str, ET.Element] = {}
    node_tags: dict[str, str] = {}
    out_flows: dict[str, list[dict[str, str]]] = {}
    start_ids: list[str] = []
    end_ids: set[str] = set()
    gateways_count = 0

    for elem in process:
        ltag = _local_tag(elem)
        nid = elem.attrib.get("id", "")
        if ltag == "sequenceFlow":
            src = elem.attrib.get("sourceRef", "")
            tgt = elem.attrib.get("targetRef", "")
            if src and tgt:
                out_flows.setdefault(src, []).append({
                    "target": tgt,
                    "name": elem.attrib.get("name", ""),
                    "condition": elem.attrib.get("condition", ""),
                })
        elif nid:
            nodes[nid] = elem
            node_tags[nid] = ltag
            if ltag == "startEvent":
                start_ids.append(nid)
            elif ltag == "endEvent":
                end_ids.add(nid)
            elif ltag in _PASSTHROUGH_TAGS:
                gateways_count += 1

    tool_map = tool_map or {}
    dropped_ids: set[str] = set()
    for nid, elem in nodes.items():
        if node_tags[nid] not in ("task", "userTask", "serviceTask"):
            continue
        t_type = (elem.attrib.get("type") or "").strip().lower()
        t_name = (elem.attrib.get("name") or "").strip()
        override = (tool_map.get(t_name) or
                    tool_map.get(elem.attrib.get("taskid", "")) or
                    tool_map.get(elem.attrib.get("processid", "")))
        if isinstance(override, dict) and override.get("action") == "drop":
            dropped_ids.add(nid)
        elif t_type == "endlogger":
            dropped_ids.add(nid)
        elif (t_name.lower() in _BOILERPLATE_TASK_NAMES and
              len(out_flows.get(nid, [])) <= 1):
            dropped_ids.add(nid)

    def _resolve_edges(
        node_id: str,
        seen: Optional[set[str]] = None,
    ) -> list[dict[str, str]]:
        visited = set(seen or ())
        if node_id in visited:
            return []
        visited.add(node_id)
        resolved: list[dict[str, str]] = []
        for edge in out_flows.get(node_id, []):
            tgt = edge["target"]
            ttag = node_tags.get(tgt, "")
            if ttag in _PASSTHROUGH_TAGS or tgt in dropped_ids:
                sub_edges = _resolve_edges(tgt, visited)
                for se in sub_edges:
                    merged_cond = se["condition"] or edge["condition"]
                    merged_name = se["name"] or edge["name"]
                    resolved.append({
                        "target": se["target"],
                        "name": merged_name,
                        "condition": merged_cond,
                    })
            else:
                resolved.append(edge)
        return resolved

    # Collect raw step edges and synthesize start router if startEvent branches.
    raw_targets_by_step: dict[str, list[dict[str, str]]] = {}
    root_step_id = ""
    synthesized_start = False

    if start_ids:
        start_resolved = _resolve_edges(start_ids[0])
        if len(start_resolved) == 1:
            first_target = start_resolved[0]["target"]
            root_step_id = ("end" if first_target in end_ids else sanitize_id(
                first_target, "step"))
        elif len(start_resolved) > 1:
            synthesized_start = True
            root_step_id = "start_router"
            raw_targets_by_step["start_router"] = start_resolved

    # Build normalized steps map
    steps_map: dict[str, dict[str, Any]] = {}
    stats = {
        "source_file": str(xml_path),
        "workflow_id": chosen_wf_id,
        "display_name": display_name,
        "gateways_collapsed": gateways_count,
        "orphans_pruned": 0,
        "cycles_broken": 0,
        "nested_links": 0,
        "system_actions": 0,
        "manual_actions": 0,
    }

    if synthesized_start:
        steps_map["start_router"] = {
            "id":
                "start_router",
            "type":
                "INFORMATIONAL_MESSAGE",
            "title":
                "Determine Scenario Path",
            "actions": [{
                "humanAgentAction": {
                    "informationalMessageAction": {
                        "messageSuggestionConfig": {
                            "content":
                                (f"Assess customer context for {display_name} "
                                 "and follow the applicable branch."),
                        }
                    }
                }
            }],
        }

    id_renames: dict[str, str] = {}
    for eid in end_ids:
        id_renames[eid] = "end"

    for nid, elem in nodes.items():
        if node_tags[nid] not in ("task", "userTask", "serviceTask"):
            continue
        if nid in dropped_ids:
            continue
        sid = sanitize_id(nid, "step")
        if sid == "end":
            sid = "step_end"
        id_renames[nid] = sid

        t_type = (elem.attrib.get("type") or "").strip().lower()
        t_name = (elem.attrib.get("name") or sid).strip()
        task_uuid = elem.attrib.get("taskid", "").strip()
        sub_proc_uuid = elem.attrib.get("processid", "").strip()
        b64_sig = elem.attrib.get("signalvalues", "").strip()
        toolkit = elem.attrib.get("toolkit", "").strip()

        q_tags = (("stepQuestionFr", "stepQuestionEn") if lang == "fr" else
                  ("stepQuestionEn", "stepQuestionFr"))
        b_tags = (("stepBodyFr", "stepBodyEn") if lang == "fr" else
                  ("stepBodyEn", "stepBodyFr"))
        question_txt = _pick_child_text(elem, q_tags)
        body_txt = _pick_child_text(elem, b_tags)
        combined_text = "\n".join(
            part for part in (question_txt, body_txt) if part).strip()

        override = (tool_map.get(t_name) or tool_map.get(task_uuid) or
                    tool_map.get(sub_proc_uuid))
        if not isinstance(override, dict):
            override = {}

        step_edges = _resolve_edges(nid)
        raw_targets_by_step[sid] = step_edges

        # 1. Explicit tool_map override -> SYSTEM_ACTION / NESTED_WORKFLOW
        if override.get("ces_tool") or override.get("ces_toolset"):
            stats["system_actions"] += 1
            spec: dict[str, Any] = {
                "confirmationRequirement": "NOT_REQUIRED",
                "proactiveEnabled": True,
                "reactiveEnabled": False,
            }
            if override.get("ces_tool"):
                spec["cesTool"] = override["ces_tool"]
                sa_spec_key = "cesToolSpec"
            else:
                spec["toolset"] = override["ces_toolset"]
                if override.get("tool_id"):
                    spec["toolId"] = override["tool_id"]
                sa_spec_key = "cesToolsetSpec"
            sa_obj: dict[str, Any] = {
                sa_spec_key: spec,
                "displayDetails": {
                    "content": (override.get("display_details") or
                                combined_text or t_name),
                },
            }
            out_vars = override.get("output_variables") or []
            if out_vars:
                sa_obj["outputVariableMappings"] = [{
                    "variable": {
                        "name": sanitize_id(v["name"], "result"),
                        "description": v.get("description", v["name"]),
                        v.get("type", "stringType"): {},
                    },
                    "fieldPaths": [{
                        "path": v.get("field_path", v["name"])
                    }],
                } for v in out_vars if isinstance(v, dict) and v.get("name")]
            steps_map[sid] = {
                "id": sid,
                "type": "SYSTEM_ACTION",
                "title": t_name[:80],
                "actions": [{
                    "systemAction": sa_obj
                }],
            }
            continue

        # 2. Blueprint Link -> NESTED_WORKFLOW (single-level only) or handoff
        if t_type == "link":
            linked_proc = _decode_b64_text(b64_sig)
            linked_meta = (process_index or {}).get(linked_proc)
            if (linked_meta and linked_meta.process_id != proc_id and
                    not linked_meta.has_links):
                stats["nested_links"] += 1
                steps_map[sid] = {
                    "id": sid,
                    "type": "NESTED_WORKFLOW",
                    "title": t_name[:80],
                    "nestedWorkflow": {
                        "companionAgentWorkflow": (
                            f"projects/{project_id}/locations/{location}/"
                            f"companionAgentWorkflows/{linked_meta.workflow_id}"
                        ),
                    },
                }
            else:
                steps_map[sid] = {
                    "id":
                        sid,
                    "type":
                        "INFORMATIONAL_MESSAGE",
                    "title":
                        t_name[:80],
                    "actions": [{
                        "humanAgentAction": {
                            "informationalMessageAction": {
                                "messageSuggestionConfig": {
                                    "content":
                                        (combined_text or
                                         f"Transition customer to: {t_name}"),
                                }
                            }
                        }
                    }],
                }
            continue

        # 3. Question / Multi-choice / Yes-No -> INFORMATION_COLLECTION
        if t_type in ("multi", "yesno"):
            options = _parse_choice_options(elem, lang, b64_sig)
            var_name = sanitize_id(
                f"{sid}_answer" if len(options) != 2 else f"{sid}_choice",
                "answer")
            if len(options) > 1 or len(step_edges) > 1:
                enum_vals = [opt_id for opt_id, _ in options] or ["yes", "no"]
                opt_desc = "; ".join(
                    f"{oid}: {lbl}"
                    for oid, lbl in options) or "Selected branch option."
                var_def: dict[str, Any] = {
                    "name": var_name,
                    "description": f"{t_name}. Options: {opt_desc}",
                    "enumType": {
                        "enumValues": enum_vals
                    },
                }
            else:
                vkey = "booleanType" if t_type == "yesno" else "stringType"
                var_def = {
                    "name": var_name,
                    "description": t_name,
                    vkey: {},
                }

            steps_map[sid] = {
                "id":
                    sid,
                "type":
                    "INFORMATION_COLLECTION",
                "title":
                    t_name[:80],
                "_decision_var":
                    var_name,
                "actions": [{
                    "humanAgentAction": {
                        "informationCollectionAction": {
                            "variables": [var_def],
                            "messageSuggestionConfig": {
                                "content": combined_text or t_name,
                            },
                        }
                    }
                }],
            }
            continue

        # 4. Info step -> INFORMATIONAL_MESSAGE
        if t_type == "info":
            steps_map[sid] = {
                "id":
                    sid,
                "type":
                    "INFORMATIONAL_MESSAGE",
                "title":
                    t_name[:80],
                "actions": [{
                    "humanAgentAction": {
                        "informationalMessageAction": {
                            "messageSuggestionConfig": {
                                "content": combined_text or t_name,
                            }
                        }
                    }
                }],
            }
            continue

        # 5. Default function/setvar/external task -> MANUAL_ACTION
        stats["manual_actions"] += 1
        toolkit_note = f" [{toolkit}]" if toolkit else ""
        details = combined_text or f"Perform task{toolkit_note}: {t_name}"
        steps_map[sid] = {
            "id":
                sid,
            "type":
                "MANUAL_ACTION",
            "title":
                t_name[:80],
            "actions": [{
                "humanAgentAction": {
                    "manualExternalSystemAction": {
                        "displayDetails": {
                            "content": details
                        },
                    }
                }
            }],
        }

    # Always ensure an explicit END_WORKFLOW terminal step exists.
    steps_map["end"] = {
        "id": "end",
        "type": "END_WORKFLOW",
        "title": "Complete Workflow",
    }
    raw_targets_by_step["end"] = []

    if not root_step_id and steps_map:
        first_non_end = next((k for k in steps_map if k != "end"), "end")
        root_step_id = first_non_end

    # Translate edges with condition normalization & same-target deduplication.
    for sid, step in steps_map.items():
        if sid == "end":
            continue
        decision_var = step.pop("_decision_var", None)
        resolved_edges = raw_targets_by_step.get(sid, [])
        grouped: dict[str, list[tuple[bool, Optional[dict[str, Any]],
                                      str]]] = {}
        for edge in resolved_edges:
            raw_tgt = edge["target"]
            norm_tgt = id_renames.get(raw_tgt)
            if not norm_tgt or norm_tgt not in steps_map:
                norm_tgt = "end"
            if norm_tgt == sid:
                stats["cycles_broken"] += 1
                continue
            is_def, cond = _parse_condition(edge["condition"], edge["name"],
                                            decision_var)
            grouped.setdefault(norm_tgt, []).append(
                (is_def, cond, edge["name"]))

        transitions: list[dict[str, Any]] = []
        if len(grouped) == 1:
            only_tgt = next(iter(grouped))
            transitions.append({"targetStepId": only_tgt})
        elif len(grouped) > 1:
            default_seen = False
            for norm_tgt, edge_list in grouped.items():
                has_def = any(is_def for is_def, _, _ in edge_list)
                conds = [c for _, c, _ in edge_list if c is not None]
                if has_def and not conds:
                    if not default_seen:
                        default_seen = True
                        transitions.append({"targetStepId": norm_tgt})
                    else:
                        transitions.append({
                            "targetStepId": norm_tgt,
                            "condition": {
                                "naturalLanguageCondition":
                                    f"Route to {norm_tgt}"
                            },
                        })
                elif len(conds) == 1:
                    transitions.append({
                        "targetStepId": norm_tgt,
                        "condition": conds[0],
                    })
                elif conds:
                    vc_list = [
                        c["variableCondition"]
                        for c in conds
                        if "variableCondition" in c
                    ]
                    if len(vc_list) == len(conds) and len(vc_list) <= 3:
                        merged = {"variableCondition": " OR ".join(vc_list)}
                    else:
                        nl_parts = [
                            c.get("naturalLanguageCondition") or
                            _clean_nl_label(en)
                            for c, (_, _, en) in zip(conds, edge_list)
                        ]
                        joined = " or ".join(p for p in nl_parts if p)
                        merged = {
                            "naturalLanguageCondition": (joined or
                                                         f"Route to {norm_tgt}")
                        }
                    transitions.append({
                        "targetStepId": norm_tgt,
                        "condition": merged,
                    })
                else:
                    if not default_seen:
                        default_seen = True
                        transitions.append({"targetStepId": norm_tgt})
                    else:
                        transitions.append({
                            "targetStepId": norm_tgt,
                            "condition": {
                                "naturalLanguageCondition":
                                    f"Route to {norm_tgt}"
                            },
                        })
            # Guarantee non-default transitions precede any fallback default.
            transitions.sort(key=lambda t: 1 if "condition" not in t else 0)
        else:
            transitions.append({"targetStepId": "end"})

        step["transitions"] = transitions

    # Enforce strict DAG & reachability from root_step_id.
    reachable_order: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs_dag(curr: str) -> None:
        visiting.add(curr)
        reachable_order.append(curr)
        if curr != "end":
            kept_transitions: list[dict[str, Any]] = []
            for tr in steps_map[curr].get("transitions", []):
                tgt = tr["targetStepId"]
                if tgt in visiting:
                    stats["cycles_broken"] += 1
                    continue
                kept_transitions.append(tr)
                if tgt not in visited:
                    _dfs_dag(tgt)
            if not kept_transitions:
                kept_transitions.append({"targetStepId": "end"})
                if "end" not in visited and "end" not in visiting:
                    _dfs_dag("end")
            steps_map[curr]["transitions"] = kept_transitions
        visiting.remove(curr)
        visited.add(curr)

    if root_step_id in steps_map:
        _dfs_dag(root_step_id)

    all_non_end = {k for k in steps_map if k != "end"}
    pruned = all_non_end - visited
    stats["orphans_pruned"] = len(pruned)

    final_steps = [steps_map[sid] for sid in reachable_order if sid in visited]
    stats["step_count"] = len(final_steps)

    workflow_json: dict[str, Any] = {
        "name": (f"projects/{project_id}/locations/{location}/"
                 f"companionAgentWorkflows/{chosen_wf_id}"),
        "displayName": display_name,
        "description": description,
        "rootStepId": root_step_id,
        "steps": final_steps,
    }
    val = validate_workflow(workflow_json, workflow_label=chosen_wf_id)
    stats["validation_errors"] = len(val.errors)
    stats["validation_warnings"] = len(val.warnings)
    return workflow_json, stats


def convert_bpmn_batch(
    input_paths: list[Path],
    output_dir: Path,
    *,
    project_id: str = "PROJECT_ID",
    location: str = "global",
    lang: str = "en",
    tool_map_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Converts BPMN XML file(s) or directories into validated JSON."""
    xml_files: list[Path] = []
    for p in input_paths:
        if not p.exists():
            raise FileNotFoundError(f"BPMN input path not found: {p}")
        if p.is_dir():
            xml_files.extend(sorted(p.glob("*.xml")))
        else:
            xml_files.append(p)

    if not xml_files:
        raise ValueError("No .xml files found in given BPMN input path(s).")

    tool_map: dict[str, Any] = {}
    if tool_map_path:
        tool_map = json.loads(tool_map_path.read_text(encoding="utf-8"))

    proc_index = index_bpmn_directory(xml_files)
    output_dir.mkdir(parents=True, exist_ok=True)

    workflows: list[dict[str, Any]] = []
    per_file_stats: list[dict[str, Any]] = []
    for xml_file in xml_files:
        wf_json, stats = convert_bpmn_file(
            xml_file,
            project_id=project_id,
            location=location,
            lang=lang,
            tool_map=tool_map,
            process_index=proc_index,
        )
        wf_id = stats["workflow_id"]
        out_file = output_dir / f"{wf_id}.json"
        out_file.write_text(json.dumps(wf_json, indent=2) + "\n",
                            encoding="utf-8")
        stats["output_file"] = str(out_file)
        workflows.append(wf_json)
        per_file_stats.append(stats)

    batch_report = validate_workflow_batch(workflows)
    summary = {
        "converted_count":
            len(workflows),
        "valid_count":
            sum(1 for s in per_file_stats if s["validation_errors"] == 0),
        "total_steps":
            sum(s["step_count"] for s in per_file_stats),
        "total_orphans_pruned":
            sum(s["orphans_pruned"] for s in per_file_stats),
        "total_cycles_broken":
            sum(s["cycles_broken"] for s in per_file_stats),
        "batch_errors": [i.__dict__ for i in batch_report.errors],
        "batch_warnings": [i.__dict__ for i in batch_report.warnings],
        "files":
            per_file_stats,
    }
    report_path = output_dir / "conversion_report.json"
    report_path.write_text(json.dumps(summary, indent=2) + "\n",
                           encoding="utf-8")
    return summary

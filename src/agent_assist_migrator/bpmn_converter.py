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

_TW_EQ_RE = re.compile(
    r'tw\.local\.([A-Za-z0-9_.]+)\s*(==|!=)\s*(?:"([^"]*)"|\'([^\']*)\')')
_TW_CMP_RE = re.compile(
    r"tw\.local\.([A-Za-z0-9_.]+)\s*(==|!=|>=|<=|>|<)\s*"
    r"(-?\d+(?:\.\d+)?|true|false)\b",
    re.IGNORECASE,
)
_TW_STR_METHOD_RE = re.compile(
    r"tw\.local\.([A-Za-z0-9_.]+)\.(includes|startsWith|endsWith)"
    r'\(\s*(?:"([^"]*)"|\'([^\']*)\')\s*\)')
_TW_INDEXOF_RE = re.compile(
    r'tw\.local\.([A-Za-z0-9_.]+)\.indexOf\(\s*(?:"([^"]*)"|\'([^\']*)\')\s*\)'
    r"\s*(?:!=\s*-1|>=\s*0|>\s*-1)")
_TW_BARE_BOOL_RE = re.compile(r"^(!?)\s*tw\.local\.([A-Za-z0-9_.]+)$")
_BARE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_NOT_IDENT_RE = re.compile(r"^not\s+([A-Za-z_][A-Za-z0-9_]*)$", re.IGNORECASE)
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


def _lang_tag_candidates(prefix: str, lang: str) -> tuple[str, ...]:
    """Builds ordered XML tag names for ``lang`` with En/Fr fallbacks."""
    short = (lang or "en").split("-")[0].strip().capitalize() or "En"
    candidates = [f"{prefix}{short}", prefix, f"{prefix}En", f"{prefix}Fr"]
    seen: list[str] = []
    for tag in candidates:
        if tag not in seen:
            seen.append(tag)
    return tuple(seen)


def _parse_choice_options(
    elem: ET.Element,
    lang: str,
    b64_signalvalues: str,
) -> list[tuple[str, str]]:
    """Extracts ``(option_id, label)`` choices from stepSignals or base64."""
    signals_html = ""
    for tag_name in _lang_tag_candidates("stepSignals", lang):
        for child in elem:
            if _local_tag(
                    child) == tag_name and child.text and child.text.strip():
                signals_html = child.text
                break
        if signals_html:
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


def _translate_tw_clause(
    part: str,
    decision_var: Optional[str],
) -> Optional[str]:
    """Translates one ``tw.local.*`` JS clause into a CA condition clause."""

    def _target(var_raw: str) -> str:
        return (decision_var if decision_var and var_raw == "answer" else
                sanitize_id(var_raw, "answer"))

    eq_m = _TW_EQ_RE.fullmatch(part)
    if eq_m:
        var_raw, op, dq_val, sq_val = eq_m.groups()
        val = dq_val if dq_val is not None else (sq_val or "")
        ca_op = "!=" if op == "!=" else "="
        safe_val = val.replace("'", "\\'")
        return f"{_target(var_raw)} {ca_op} '{safe_val}'"

    cmp_m = _TW_CMP_RE.fullmatch(part)
    if cmp_m:
        var_raw, op, scalar = cmp_m.groups()
        ca_op = "=" if op == "==" else op
        norm_scalar = (scalar.lower()
                       if scalar.lower() in ("true", "false") else scalar)
        return f"{_target(var_raw)} {ca_op} {norm_scalar}"

    str_m = _TW_STR_METHOD_RE.fullmatch(part)
    if str_m:
        var_raw, method, dq_val, sq_val = str_m.groups()
        val = dq_val if dq_val is not None else (sq_val or "")
        ca_method = "contains" if method == "includes" else method
        safe_val = val.replace("'", "\\'")
        return f"{_target(var_raw)}.{ca_method}('{safe_val}')"

    idx_m = _TW_INDEXOF_RE.fullmatch(part)
    if idx_m:
        var_raw, dq_val, sq_val = idx_m.groups()
        val = dq_val if dq_val is not None else (sq_val or "")
        safe_val = val.replace("'", "\\'")
        return f"{_target(var_raw)}.contains('{safe_val}')"

    bool_m = _TW_BARE_BOOL_RE.fullmatch(part)
    if bool_m:
        neg, var_raw = bool_m.groups()
        bool_val = "false" if neg else "true"
        return f"{_target(var_raw)} = {bool_val}"

    return None


def _normalize_nl_condition(nl: str) -> str:
    """Normalizes bare boolean labels into explicit ``var = true/false``."""
    stripped = nl.strip()
    not_m = _NOT_IDENT_RE.fullmatch(stripped)
    if not_m:
        ident = not_m.group(1)
        norm_ident = (ident.lower()
                      if ident.isupper() or ident[0].isupper() else ident)
        return f"{norm_ident} = false"
    if _BARE_IDENT_RE.fullmatch(stripped):
        return f"{stripped} = true"
    return stripped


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
            return False, {"variableCondition": _normalize_nl_condition(nl)}
        return False, None

    # Attempt structured tw.local clause translation (up to 3 OR/AND).
    has_or = "||" in decoded
    has_and = "&&" in decoded
    if "match(" not in decoded and not (has_or and has_and):
        joiner = " AND " if has_and else " OR "
        split_pat = r"\s*&&\s*" if has_and else r"\s*\|\|\s*"
        parts = [p.strip() for p in re.split(split_pat, decoded) if p.strip()]
        clauses: list[str] = []
        valid_eq = bool(parts) and len(parts) <= 3
        for part in parts:
            translated = _translate_tw_clause(part, decision_var)
            if not translated:
                valid_eq = False
                break
            clauses.append(translated)
        if valid_eq and clauses:
            return False, {"variableCondition": joiner.join(clauses)}

    # Complex JS condition (e.g. regex match) -> human-readable NL condition.
    matches = _JS_MATCH_RE.findall(decoded)
    nl_from_edge = _clean_nl_label(edge_name)
    if nl_from_edge:
        return False, {
            "variableCondition": _normalize_nl_condition(nl_from_edge)
        }
    if matches:
        tokens = " / ".join(matches)
        return False, {"variableCondition": f"Matches {tokens}"}
    return False, {"variableCondition": "Condition applies"}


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
    inline_subflows: bool = False,
    _visited_procs: Optional[set[str]] = None,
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

    desc_tags = _lang_tag_candidates("serachDescription", lang)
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
    subflow_targets: dict[str, BpmnProcessMeta] = {}
    stats = {
        "source_file": str(xml_path),
        "workflow_id": chosen_wf_id,
        "display_name": display_name,
        "gateways_collapsed": gateways_count,
        "orphans_pruned": 0,
        "cycles_broken": 0,
        "nested_links": 0,
        "subflows_inlined": 0,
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
                    "informationalResponseAction": {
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

        q_tags = _lang_tag_candidates("stepQuestion", lang)
        b_tags = _lang_tag_candidates("stepBody", lang)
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
                "confirmationRequirement":
                    override.get("confirmation_requirement", "NOT_REQUIRED"),
                "proactiveEnabled":
                    bool(override.get("proactive_enabled", False)),
                "reactiveEnabled":
                    bool(override.get("reactive_enabled", True)),
            }
            if override.get("ces_tool"):
                spec["cesTool"] = override["ces_tool"]
                sa_spec_key = "cesToolSpec"
            else:
                spec["toolset"] = override["ces_toolset"]
                if override.get("tool_id"):
                    spec["toolId"] = override["tool_id"]
                sa_spec_key = "toolsetTool"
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

        # 2. Blueprint Link -> inlined subflow, NESTED_WORKFLOW, or handoff
        if t_type == "link":
            linked_proc = _decode_b64_text(b64_sig)
            linked_meta = (process_index or {}).get(linked_proc)
            if (inline_subflows and linked_meta and
                    linked_meta.process_id != proc_id and
                    linked_meta.process_id not in (_visited_procs or set())):
                subflow_targets[sid] = linked_meta
                steps_map[sid] = {"id": sid, "type": "INFORMATIONAL_MESSAGE"}
                continue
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
                            "informationalResponseAction": {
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
        if t_type in ("multi", "multichoice", "yesno"):
            options = _parse_choice_options(elem, lang, b64_sig)
            var_name = sanitize_id(
                f"{sid}_answer" if len(options) != 2 else f"{sid}_choice",
                "answer")
            if len(options) > 1 or len(step_edges) > 1:
                enum_vals = [opt_id for opt_id, _ in options] or ["yes", "no"]
                allowed_str = ", ".join(enum_vals)
                if options:
                    opt_desc = "; ".join(
                        f"{oid}: {lbl}" for oid, lbl in options)
                    var_desc = (
                        f"{t_name}. Allowed values: {allowed_str} "
                        f"({opt_desc}).")
                else:
                    var_desc = f"{t_name}. Allowed values: {allowed_str}."
                var_def: dict[str, Any] = {
                    "name": var_name,
                    "description": var_desc,
                    "enumType": {
                        "values": enum_vals
                    },
                }
            else:
                vkey = "booleanType" if t_type == "yesno" else "stringType"
                var_desc = (
                    f"{t_name} (Allowed values: true, false)."
                    if vkey == "booleanType" else
                    f"{t_name} (e.g., customer-provided response).")
                var_def = {
                    "name": var_name,
                    "description": var_desc,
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
                        "informationalResponseAction": {
                            "messageSuggestionConfig": {
                                "content": combined_text or t_name,
                            }
                        }
                    }
                }],
            }
            continue

        # 5. Default function/setvar/external task -> inlined or MANUAL_ACTION
        sub_meta = (process_index or {}).get(sub_proc_uuid)
        if (inline_subflows and not override and sub_meta and
                sub_meta.process_id != proc_id and
                sub_meta.process_id not in (_visited_procs or set())):
            subflow_targets[sid] = sub_meta
            steps_map[sid] = {"id": sid, "type": "INFORMATIONAL_MESSAGE"}
            continue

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
                                "variableCondition": f"Route to {norm_tgt}"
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
                    total_clauses = sum(
                        len(re.split(r"\s+(?:AND|OR)\s+", v)) for v in vc_list)
                    if (len(vc_list) == len(conds) and total_clauses <= 3 and
                            all(
                                any(op in v
                                    for op in ("=", "<", ">"))
                                for v in vc_list)):
                        merged = {"variableCondition": " OR ".join(vc_list)}
                    else:
                        nl_parts: list[str] = []
                        for c, (_, _, en) in zip(conds, edge_list):
                            raw_vc = c.get("variableCondition", "")
                            if raw_vc and not any(
                                    op in raw_vc
                                    for op in ("=", "<", ">", "!")):
                                nl_parts.append(raw_vc)
                            else:
                                nl_parts.append(_clean_nl_label(en))
                        joined = " or ".join(p for p in nl_parts if p)
                        merged = {
                            "variableCondition": (joined or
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
                                "variableCondition": f"Route to {norm_tgt}"
                            },
                        })
            # Guarantee SYSTEM_ACTION branching steps always have an
            # unconditional fallback transition so tool failures cannot stall.
            if step.get("type") == "SYSTEM_ACTION" and not default_seen:
                default_seen = True
                transitions.append({"targetStepId": "end"})
            # Guarantee non-default transitions precede any fallback default.
            transitions.sort(key=lambda t: 1 if "condition" not in t else 0)
        else:
            transitions.append({"targetStepId": "end"})

        step["transitions"] = transitions

    # Optionally unfurl/inline single-level or multi-level subflows into DAG.
    if inline_subflows and subflow_targets:
        seen_procs = set(_visited_procs or set())
        if proc_id:
            seen_procs.add(proc_id)
        for sub_sid, sub_meta in list(subflow_targets.items()):
            parent_step = steps_map.get(sub_sid)
            if not parent_step:
                continue
            parent_next = parent_step.get("transitions") or [{
                "targetStepId": "end"
            }]
            fallback_next = parent_next[0].get("targetStepId", "end")
            child_wf, _ = convert_bpmn_file(
                sub_meta.path,
                project_id=project_id,
                location=location,
                lang=lang,
                tool_map=tool_map,
                process_index=process_index,
                inline_subflows=True,
                _visited_procs=seen_procs,
            )
            child_steps = [
                cs for cs in child_wf.get("steps", []) if cs.get("id") != "end"
            ]
            if not child_steps:
                # Rewire directly around empty subflow.
                replacement_target = fallback_next
            else:
                stats["subflows_inlined"] += 1
                prefix = f"{sub_sid}__"
                child_root = child_wf["rootStepId"]
                replacement_target = f"{prefix}{child_root}"
                for cs in child_steps:
                    cs_id = cs["id"]
                    new_id = f"{prefix}{cs_id}"
                    new_step = json.loads(json.dumps(cs))
                    new_step["id"] = new_id
                    new_trs: list[dict[str, Any]] = []
                    for tr in new_step.get("transitions", []):
                        tgt = tr.get("targetStepId", "end")
                        if tgt == "end":
                            # Splice child terminal edge cleanly back to parent
                            # continuation target (preserving parent edges).
                            if "condition" in tr:
                                new_trs.append({
                                    "targetStepId": fallback_next,
                                    "condition": tr["condition"],
                                })
                            else:
                                new_trs.extend(
                                    json.loads(json.dumps(parent_next)))
                        else:
                            new_tr = dict(tr)
                            new_tr["targetStepId"] = f"{prefix}{tgt}"
                            new_trs.append(new_tr)
                    # Deduplicate targetStepId edges created by splice.
                    dedup_trs: list[dict[str, Any]] = []
                    seen_tgt: set[str] = set()
                    for tr in new_trs:
                        tid = tr["targetStepId"]
                        if tid not in seen_tgt:
                            seen_tgt.add(tid)
                            dedup_trs.append(tr)
                    new_step["transitions"] = dedup_trs
                    steps_map[new_id] = new_step

            if root_step_id == sub_sid:
                root_step_id = replacement_target
            for other in steps_map.values():
                for tr in other.get("transitions", []):
                    if tr.get("targetStepId") == sub_sid:
                        tr["targetStepId"] = replacement_target
            steps_map.pop(sub_sid, None)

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
    stats["undeclared_transition_variables"] = sorted({
        i.message for i in val.warnings
        if i.code == "UNDECLARED_TRANSITION_VARIABLE"
    })
    return workflow_json, stats


def _collect_xml_files(input_paths: list[Path]) -> list[Path]:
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
    return xml_files


def generate_tool_map_template(
    input_paths: list[Path],
    output_path: Path,
) -> dict[str, Any]:
    """Scans BPMN XMLs and builds a frequency-ranked ``tool_map.json``."""
    xml_files = _collect_xml_files(input_paths)
    counts: dict[str, dict[str, Any]] = {}
    for xml_file in xml_files:
        try:
            root = ET.parse(xml_file).getroot()
        except ET.ParseError:
            continue
        wf_name = xml_file.stem
        for elem in root.iter():
            ltag = _local_tag(elem)
            if ltag == "process":
                wf_name = (elem.attrib.get("name") or wf_name).strip()
            elif ltag in ("task", "userTask", "serviceTask"):
                t_type = (elem.attrib.get("type") or "").strip().lower()
                if t_type not in ("function", "setvar", "link", ""):
                    continue
                t_name = (elem.attrib.get("name") or "").strip()
                if not t_name:
                    continue
                entry = counts.setdefault(
                    t_name, {
                        "count": 0,
                        "type": t_type or "function",
                        "toolkit": elem.attrib.get("toolkit", ""),
                        "processids": [],
                        "taskids": [],
                        "sample_workflows": [],
                    })
                entry["count"] += 1
                pid = elem.attrib.get("processid", "").strip()
                if pid and pid not in entry["processids"]:
                    entry["processids"].append(pid)
                tid = elem.attrib.get("taskid", "").strip()
                if tid and tid not in entry["taskids"]:
                    entry["taskids"].append(tid)
                if wf_name not in entry["sample_workflows"] and len(
                        entry["sample_workflows"]) < 5:
                    entry["sample_workflows"].append(wf_name)

    template: dict[str, Any] = {
        "_comment":
            ("Map recurring BPMN function/link tasks to CES tools "
             "(ces_tool / ces_toolset + output_variables) or action='drop'. "
             "Unmapped entries default to MANUAL_ACTION."),
    }
    for t_name, meta in sorted(counts.items(),
                               key=lambda kv: (-kv[1]["count"], kv[0])):
        if t_name.lower() in _BOILERPLATE_TASK_NAMES:
            template[t_name] = {"action": "drop", "_occurrences": meta["count"]}
        else:
            template[t_name] = {
                "_occurrences": meta["count"],
                "_type": meta["type"],
                "_toolkit": meta["toolkit"],
                "_sample_workflows": meta["sample_workflows"],
                "ces_tool": "",
                "output_variables": [],
            }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(template, indent=2) + "\n",
                           encoding="utf-8")
    return template


def convert_bpmn_batch(
    input_paths: list[Path],
    output_dir: Path,
    *,
    project_id: str = "PROJECT_ID",
    location: str = "global",
    lang: str = "en",
    tool_map_path: Optional[Path] = None,
    inline_subflows: bool = False,
) -> dict[str, Any]:
    """Converts BPMN XML file(s) or directories into validated JSON."""
    xml_files = _collect_xml_files(input_paths)
    tool_map: dict[str, Any] = {}
    if tool_map_path:
        tool_map = json.loads(tool_map_path.read_text(encoding="utf-8"))

    proc_index = index_bpmn_directory(xml_files)
    output_dir.mkdir(parents=True, exist_ok=True)

    langs = ["en", "fr"] if lang.lower() == "both" else [lang]
    workflows: list[dict[str, Any]] = []
    per_file_stats: list[dict[str, Any]] = []
    for xml_file in xml_files:
        for active_lang in langs:
            wf_override = None
            wf_json, stats = convert_bpmn_file(
                xml_file,
                project_id=project_id,
                location=location,
                lang=active_lang,
                tool_map=tool_map,
                process_index=proc_index,
                inline_subflows=inline_subflows,
                workflow_id=wf_override,
            )
            wf_id = stats["workflow_id"]
            if len(langs) > 1:
                wf_id = f"{wf_id}_{active_lang}"[:63]
                wf_json["name"] = (f"projects/{project_id}/locations/"
                                   f"{location}/companionAgentWorkflows/"
                                   f"{wf_id}")
                base_dn = wf_json["displayName"][:58]
                wf_json["displayName"] = f"{base_dn} ({active_lang})"
                stats["workflow_id"] = wf_id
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
        "total_subflows_inlined":
            sum(s["subflows_inlined"] for s in per_file_stats),
        "batch_errors": [i.__dict__ for i in batch_report.errors],
        "batch_warnings": [i.__dict__ for i in batch_report.warnings],
        "files":
            per_file_stats,
    }
    report_path = output_dir / "conversion_report.json"
    report_path.write_text(json.dumps(summary, indent=2) + "\n",
                           encoding="utf-8")
    return summary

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

_EXCLUSIVE_GATEWAY_TAGS = frozenset({"exclusiveGateway"})
_UNSUPPORTED_GATEWAY_TAGS = frozenset({
    "inclusiveGateway",
    "parallelGateway",
    "eventBasedGateway",
})
_PASSTHROUGH_TAGS = _EXCLUSIVE_GATEWAY_TAGS | _UNSUPPORTED_GATEWAY_TAGS

_BOILERPLATE_TASK_NAMES = frozenset({"initialize bo variables"})
_RESERVED_STEP_IDS = frozenset({"__END__"})
_INTRANET_URL_RE = re.compile(
    r"https?://[^\s)\"'>]*(?:\.int\.|\.icn\b|\.corp\.|\.internal\b)",
    re.IGNORECASE,
)
_HTTP_URL_RE = re.compile(r"https?://[^\s)\"'>]+", re.IGNORECASE)
_AGENT_CONTEXT_VAR_RE = re.compile(
    r"\b(?:[A-Za-z0-9_]*agent(?:Segment|Role|Team|Group|Skill|Profile|Type)"
    r"|userRole|skillGroup|queueName|departmentCode)\b",
    re.IGNORECASE,
)
_SETVAR_ASSIGN_RE = re.compile(
    r"(?:tw\.local\.)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*"
    r"(?:\"([^\"]*)\"|'([^']*)'|(true|false|-?\d+(?:\.\d+)?))\b",
    re.IGNORECASE,
)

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
    """Minimal stdlib HTML-to-text converter keeping links & lists."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._link_stack: list[tuple[str, list[str]]] = []

    def _emit(self, text: str) -> None:
        if self._link_stack:
            self._link_stack[-1][1].append(text)
        else:
            self._chunks.append(text)

    def handle_starttag(self, tag: str,
                        attrs: list[tuple[str, Optional[str]]]) -> None:
        low = tag.lower()
        if low == "a":
            href = ""
            for k, v in attrs:
                if k.lower() == "href" and v:
                    candidate = v.strip()
                    if candidate and not candidate.lower().startswith(
                            "javascript:"):
                        href = candidate
                    break
            self._link_stack.append((href, []))
            return
        if low in ("br", "p", "div"):
            self._emit("\n")
        elif low == "li":
            self._emit("\n- ")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "a" and self._link_stack:
            href, label_chunks = self._link_stack.pop()
            label = re.sub(r"[ \t]+", " ", "".join(label_chunks)).strip()
            if href and label and label != href:
                self._emit(f"[{label}]({href})")
            elif href:
                self._emit(href)
            elif label:
                self._emit(label)
            return
        if low in ("p", "div", "ul", "ol"):
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        self._emit(data)

    def text(self) -> str:
        # Flush any unclosed <a> tags safely.
        while self._link_stack:
            href, label_chunks = self._link_stack.pop()
            label = re.sub(r"[ \t]+", " ", "".join(label_chunks)).strip()
            if href and label and label != href:
                self._chunks.append(f"[{label}]({href})")
            elif href:
                self._chunks.append(href)
            elif label:
                self._chunks.append(label)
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
    if not cleaned or cleaned in _RESERVED_STEP_IDS:
        return fallback
    return cleaned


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


def _extract_setvar_assignments(elem: ET.Element) -> dict[str, str]:
    """Extracts constant ``var = literal`` assignments from a setvar task."""
    assignments: dict[str, str] = {}
    var_attr = (elem.attrib.get("variable") or "").strip()
    val_attr = (elem.attrib.get("value") or "").strip()
    if var_attr and val_attr:
        assignments[sanitize_id(var_attr, "var")] = val_attr

    texts: list[str] = []
    b64_sig = (elem.attrib.get("signalvalues") or "").strip()
    if b64_sig:
        decoded = _decode_b64_text(b64_sig)
        if decoded:
            texts.append(decoded)
    name_attr = (elem.attrib.get("name") or "").strip()
    if name_attr:
        texts.append(name_attr)
    for child in elem:
        if child.text and child.text.strip():
            texts.append(clean_html_text(child.text))

    for blob in texts:
        for var_raw, dq, sq, scalar in _SETVAR_ASSIGN_RE.findall(blob):
            val = dq if dq != "" else (sq if sq != "" else scalar)
            assignments[sanitize_id(var_raw, "var")] = val
    return assignments


def _eval_tw_clause_against_env(
    clause: str,
    env: dict[str, str],
) -> Optional[bool]:
    """Evaluates a simple ``tw.local.*`` equality clause against env."""
    if not env:
        return None
    eq_m = _TW_EQ_RE.fullmatch(clause.strip())
    if eq_m:
        var_raw, op, dq_val, sq_val = eq_m.groups()
        key = sanitize_id(var_raw, "var")
        if key not in env:
            return None
        val = dq_val if dq_val is not None else (sq_val or "")
        actual = env[key]
        return (actual == val) if op == "==" else (actual != val)
    cmp_m = _TW_CMP_RE.fullmatch(clause.strip())
    if cmp_m:
        var_raw, op, scalar = cmp_m.groups()
        key = sanitize_id(var_raw, "var")
        if key not in env or op not in ("==", "!="):
            return None
        actual = env[key].lower()
        target = scalar.lower()
        return (actual == target) if op == "==" else (actual != target)
    return None


def _fold_condition_with_setvars(
    raw_cond: str,
    env: dict[str, str],
) -> tuple[bool, str]:
    """Constant-folds ``setvar`` assignments into a raw BPMN condition.

    Returns ``(is_possible, folded_raw_cond)``. When ``is_possible`` is False,
    the branch is provably unreachable under ``env`` and should be pruned.
    """
    stripped = raw_cond.strip()
    if not stripped or not env or stripped.upper() == "DEFAULT":
        return True, stripped
    decoded = urllib.parse.unquote(stripped).replace("\r",
                                                     " ").replace("\n", " ")
    if "||" in decoded:
        # Don't partially fold OR expressions unless single-clause.
        return True, stripped
    parts = [p.strip() for p in re.split(r"\s*&&\s*", decoded) if p.strip()]
    kept: list[str] = []
    for part in parts:
        res = _eval_tw_clause_against_env(part, env)
        if res is False:
            return False, ""
        if res is True:
            continue
        kept.append(part)
    if not kept:
        return True, ""
    return True, " && ".join(kept)


def _combine_chained_conditions(upstream: str, downstream: str) -> str:
    """Combines upstream and downstream raw gateway conditions via ``&&``."""
    up = urllib.parse.unquote(upstream.strip()).replace("\r",
                                                        " ").replace("\n", " ")
    dn = urllib.parse.unquote(downstream.strip()).replace("\r", " ").replace(
        "\n", " ")
    up_is_def = up.upper() == "DEFAULT"
    dn_is_def = dn.upper() == "DEFAULT"
    if not up and not dn:
        return ""
    if up_is_def and dn_is_def:
        return "DEFAULT"
    if not up or up_is_def:
        return dn
    if not dn or dn_is_def:
        return up
    if up == dn:
        return up
    return f"{up} && {dn}"


def _parse_condition(
    raw_cond: str,
    edge_name: str,
    decision_var: Optional[str],
) -> tuple[bool, Optional[dict[str, Any]], Optional[tuple[str, str, str]]]:
    """Converts BPMN condition/edge name into ``(is_default, CA cond, gap)``."""
    stripped = raw_cond.strip()
    if stripped.upper() == "DEFAULT" or edge_name.lower().endswith("default"):
        return True, None, None

    decoded = urllib.parse.unquote(stripped).replace("\r",
                                                     " ").replace("\n", " ")
    if not decoded:
        nl = _clean_nl_label(edge_name)
        if nl and nl.lower() not in ("end", "continue", "done"):
            return (
                False,
                {
                    "variableCondition": _normalize_nl_condition(nl)
                },
                None,
            )
        return False, None, None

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
            return False, {"variableCondition": joiner.join(clauses)}, None

    # Complex JS condition (e.g. regex match) -> human-readable NL condition.
    matches = _JS_MATCH_RE.findall(decoded)
    nl_from_edge = _clean_nl_label(edge_name)
    if nl_from_edge:
        return (
            False,
            {
                "variableCondition": _normalize_nl_condition(nl_from_edge)
            },
            (
                "complex_condition",
                "warning",
                f"Simplified complex condition {decoded!r} using edge label "
                f"{nl_from_edge!r}.",
            ),
        )
    if matches:
        tokens = " / ".join(matches)
        return (
            False,
            {
                "variableCondition": f"Matches {tokens}"
            },
            (
                "complex_condition",
                "warning",
                f"Simplified regex condition {decoded!r} to "
                f"'Matches {tokens}'.",
            ),
        )
    return (
        False,
        {
            "naturalLanguageCondition": f"[UNRESOLVED] {decoded[:120]}"
        },
        (
            "complex_condition",
            "error",
            f"Could not deterministically translate condition: {decoded!r}.",
        ),
    )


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
    max_inline_steps: int = 20,
    max_workflow_steps: int = 80,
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
    gaps: list[dict[str, str]] = []
    recorded_gap_keys: set[tuple[str, str, str]] = set()

    def _record_gap(
        step_id: str,
        category: str,
        severity: str,
        detail: str,
    ) -> None:
        key = (step_id, category, detail)
        if key in recorded_gap_keys:
            return
        recorded_gap_keys.add(key)
        gaps.append({
            "step_id": step_id,
            "category": category,
            "severity": severity,
            "detail": detail,
        })

    dropped_ids: set[str] = set()
    setvar_nodes: dict[str, dict[str, str]] = {}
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
            _record_gap(
                sanitize_id(nid, "step"),
                "dropped_boilerplate",
                "info",
                f"Dropped task {t_name!r} via tool_map action='drop'.",
            )
        elif t_type == "endlogger":
            dropped_ids.add(nid)
            _record_gap(
                sanitize_id(nid, "step"),
                "dropped_boilerplate",
                "info",
                f"Dropped endLogger task {t_name!r}.",
            )
        elif (t_name.lower() in _BOILERPLATE_TASK_NAMES and
              len(out_flows.get(nid, [])) <= 1):
            dropped_ids.add(nid)
            _record_gap(
                sanitize_id(nid, "step"),
                "dropped_boilerplate",
                "info",
                f"Dropped boilerplate task {t_name!r}.",
            )
        elif t_type == "setvar" and not override:
            dropped_ids.add(nid)
            assignments = _extract_setvar_assignments(elem)
            setvar_nodes[nid] = assignments
            _record_gap(
                sanitize_id(nid, "step"),
                "setvar_propagated",
                "info" if assignments else "warning",
                (f"Collapsed setvar {t_name!r} with constant assignments "
                 f"{assignments!r} folded into downstream branches."
                 if assignments else
                 f"Collapsed setvar {t_name!r} without parseable constant "
                 "assignments; verify downstream conditions."),
            )

    def _resolve_edges(
        node_id: str,
        seen: Optional[set[str]] = None,
        setvar_env: Optional[dict[str, str]] = None,
    ) -> list[dict[str, str]]:
        visited = set(seen or ())
        if node_id in visited:
            _record_gap(
                sanitize_id(node_id, "step"),
                "cycle_edge_removed",
                "error",
                f"Broke gateway/passthrough cycle re-entering {node_id!r}.",
            )
            return []
        visited.add(node_id)
        curr_env = dict(setvar_env or {})
        if node_id in setvar_nodes:
            curr_env.update(setvar_nodes[node_id])
        resolved: list[dict[str, str]] = []
        for edge in out_flows.get(node_id, []):
            is_possible, folded_cond = _fold_condition_with_setvars(
                edge["condition"], curr_env)
            if not is_possible:
                continue
            tgt = edge["target"]
            ttag = node_tags.get(tgt, "")
            if ttag in _UNSUPPORTED_GATEWAY_TAGS:
                branch_targets = [e["target"] for e in out_flows.get(tgt, [])]
                _record_gap(
                    sanitize_id(tgt, "gateway"),
                    "unsupported_gateway",
                    "error",
                    f"Unsupported {ttag} {tgt!r} with targets "
                    f"{branch_targets!r}; model async callouts sequentially "
                    "as trigger + check-result steps.",
                )
            if ttag in _PASSTHROUGH_TAGS or tgt in dropped_ids:
                sub_edges = _resolve_edges(tgt, visited, curr_env)
                for se in sub_edges:
                    merged_cond = _combine_chained_conditions(
                        folded_cond, se["condition"])
                    merged_name = se["name"] or edge["name"]
                    resolved.append({
                        "target": se["target"],
                        "name": merged_name,
                        "condition": merged_cond,
                    })
            else:
                resolved.append({
                    "target": tgt,
                    "name": edge["name"],
                    "condition": folded_cond,
                })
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
                op_id = override.get("operation_id") or override.get("tool_id")
                if op_id:
                    spec["operationId"] = op_id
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
            # Single-signal "continue" multi steps stall calls if mapped to
            # INFORMATION_COLLECTION; route them to INFORMATIONAL_MESSAGE or
            # MANUAL_ACTION instead.
            if (t_type == "multi" and len(options) == 1 and
                    options[0][0].lower() == "continue" and
                    len(step_edges) <= 1):
                if _INTRANET_URL_RE.search(combined_text):
                    stats["manual_actions"] += 1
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
                                        "content": combined_text or t_name,
                                        "enableMarkdown": True,
                                    }
                                }
                            }
                        }],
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
                                        "content": combined_text or t_name,
                                    }
                                }
                            }
                        }],
                    }
                continue

            if _INTRANET_URL_RE.search(combined_text):
                _record_gap(
                    sid,
                    "intranet_url_in_customer_text",
                    "warning",
                    "Step contains internal/intranet URL(s); separate agent "
                    "links into MANUAL_ACTION displayDetails so they never "
                    "leak into customer message suggestions.",
                )

            var_name = sanitize_id(
                f"{sid}_answer" if len(options) != 2 else f"{sid}_choice",
                "answer")
            if len(options) > 1 or len(step_edges) > 1:
                enum_vals = [opt_id for opt_id, _ in options] or ["yes", "no"]
                allowed_str = ", ".join(enum_vals)
                if options:
                    opt_desc = "; ".join(
                        f"{oid}: {lbl}" for oid, lbl in options)
                    var_desc = (f"{t_name}. Allowed values: {allowed_str} "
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
                var_desc = (f"{t_name} (Allowed values: true, false)."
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
            if _INTRANET_URL_RE.search(combined_text):
                _record_gap(
                    sid,
                    "intranet_url_in_customer_text",
                    "warning",
                    "INFORMATIONAL_MESSAGE contains internal/intranet URL(s); "
                    "separate agent links into MANUAL_ACTION displayDetails.",
                )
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

        # 5. Default function/external task -> inlined or MANUAL_ACTION
        sub_meta = (process_index or {}).get(sub_proc_uuid)
        if (inline_subflows and not override and sub_meta and
                sub_meta.process_id != proc_id and
                sub_meta.process_id not in (_visited_procs or set())):
            subflow_targets[sid] = sub_meta
            steps_map[sid] = {"id": sid, "type": "INFORMATIONAL_MESSAGE"}
            continue

        stats["manual_actions"] += 1
        if t_type in ("function", "auto", ""):
            task_kind = t_type or "function"
            if len(step_edges) > 1:
                _record_gap(
                    sid,
                    "branching_unmapped_function",
                    "warning",
                    f"Unmapped {task_kind} task {t_name!r} has "
                    f"{len(step_edges)} outgoing edges; convert to "
                    "INFORMATION_COLLECTION or map to a SYSTEM_ACTION "
                    "(ManualAction.variables is ignored at runtime).",
                )
            else:
                _record_gap(
                    sid,
                    "unmapped_tool",
                    "info",
                    f"Unmapped {task_kind} task {t_name!r} "
                    "emitted as MANUAL_ACTION.",
                )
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
                            "content": details,
                            "enableMarkdown": True,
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
                edge_cond = edge["condition"] or edge["name"]
                _record_gap(
                    sid,
                    "cycle_edge_removed",
                    "error",
                    f"Removed self-loop edge {sid!r} -> {sid!r} "
                    f"(condition={edge_cond!r}).",
                )
                continue
            is_def, cond, cond_gap = _parse_condition(edge["condition"],
                                                      edge["name"],
                                                      decision_var)
            if cond_gap:
                _record_gap(sid, cond_gap[0], cond_gap[1], cond_gap[2])
            if isinstance(cond, dict):
                cond_expr = str(
                    cond.get("variableCondition") or
                    cond.get("naturalLanguageCondition") or "")
                agent_ctx_hits = sorted(
                    set(_AGENT_CONTEXT_VAR_RE.findall(cond_expr)))
                if agent_ctx_hits:
                    _record_gap(
                        sid,
                        "agent_context_condition",
                        "warning",
                        f"Condition {cond_expr!r} tests agent/session "
                        f"attribute(s) {agent_ctx_hits!r} rather than caller "
                        "input; inject via conversation context, split "
                        "workflows per team, or add an agent-selection step.",
                    )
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
                        _record_gap(
                            sid,
                            "ambiguous_chained_default",
                            "error",
                            f"Multiple DEFAULT edges on step {sid!r}; "
                            f"secondary default to {norm_tgt!r} needs an "
                            "explicit condition.",
                        )
                        transitions.append({
                            "targetStepId": norm_tgt,
                            "condition": {
                                "naturalLanguageCondition":
                                    f"[UNRESOLVED] Secondary default to "
                                    f"{norm_tgt}"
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
                        if joined:
                            merged = {"variableCondition": joined}
                        else:
                            _record_gap(
                                sid,
                                "complex_condition",
                                "error",
                                f"Merged multi-edge condition to {norm_tgt!r} "
                                "could not be simplified cleanly.",
                            )
                            merged = {
                                "naturalLanguageCondition":
                                    f"[UNRESOLVED] Multi-path to {norm_tgt}"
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
                        _record_gap(
                            sid,
                            "ambiguous_chained_default",
                            "error",
                            f"Multiple unlabelled edges on step {sid!r}; "
                            f"edge to {norm_tgt!r} needs an explicit "
                            "condition.",
                        )
                        transitions.append({
                            "targetStepId": norm_tgt,
                            "condition": {
                                "naturalLanguageCondition":
                                    f"[UNRESOLVED] Unlabelled branch to "
                                    f"{norm_tgt}"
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
        inlined_proc_ids: set[str] = set()
        for sub_sid, sub_meta in list(subflow_targets.items()):
            parent_step = steps_map.get(sub_sid)
            if not parent_step:
                continue
            parent_next = parent_step.get("transitions") or [{
                "targetStepId": "end"
            }]
            fallback_next = parent_next[0].get("targetStepId", "end")
            if sub_meta.process_id in inlined_proc_ids:
                _record_gap(
                    sub_sid,
                    "shared_subflow_not_duplicated",
                    "error" if len(parent_next) > 1 else "warning",
                    f"Shared sub-process {sub_meta.display_name!r} "
                    f"({sub_meta.process_id}) already inlined once in this "
                    "workflow; map it in tool_map.json or split into a "
                    "separate workflow.",
                )
                steps_map[sub_sid] = {
                    "id": sub_sid,
                    "type": "MANUAL_ACTION",
                    "title": sub_meta.display_name[:80],
                    "actions": [{
                        "humanAgentAction": {
                            "manualExternalSystemAction": {
                                "displayDetails": {
                                    "content": (f"Follow shared sub-process: "
                                                f"{sub_meta.display_name} "
                                                f"({sub_meta.process_id})."),
                                    "enableMarkdown": True,
                                }
                            }
                        }
                    }],
                    "transitions": parent_next,
                }
                continue

            child_wf, child_stats = convert_bpmn_file(
                sub_meta.path,
                project_id=project_id,
                location=location,
                lang=lang,
                tool_map=tool_map,
                process_index=process_index,
                inline_subflows=True,
                max_inline_steps=max_inline_steps,
                max_workflow_steps=max_workflow_steps,
                _visited_procs=seen_procs,
            )
            child_steps = [
                cs for cs in child_wf.get("steps", []) if cs.get("id") != "end"
            ]
            if (max_inline_steps > 0 and len(child_steps) > max_inline_steps):
                _record_gap(
                    sub_sid,
                    "subflow_over_budget",
                    "error" if len(parent_next) > 1 else "warning",
                    f"Sub-process {sub_meta.display_name!r} has "
                    f"{len(child_steps)} steps (exceeds max_inline_steps="
                    f"{max_inline_steps}); map in tool_map.json (CXAS "
                    "AgentTool) or use NESTED_WORKFLOW.",
                )
                steps_map[sub_sid] = {
                    "id": sub_sid,
                    "type": "MANUAL_ACTION",
                    "title": sub_meta.display_name[:80],
                    "actions": [{
                        "humanAgentAction": {
                            "manualExternalSystemAction": {
                                "displayDetails": {
                                    "content":
                                        (f"Execute sub-process: "
                                         f"{sub_meta.display_name} "
                                         f"({len(child_steps)} steps, over "
                                         "inline budget)."),
                                    "enableMarkdown": True,
                                }
                            }
                        }
                    }],
                    "transitions": parent_next,
                }
                continue

            if not child_steps:
                # Rewire directly around empty subflow.
                replacement_target = fallback_next
            else:
                inlined_proc_ids.add(sub_meta.process_id)
                stats["subflows_inlined"] += 1
                prefix = f"{sub_sid}__"
                for cg in child_stats.get("gaps", []):
                    cg_sid = cg["step_id"]
                    _record_gap(
                        f"{prefix}{cg_sid}",
                        cg["category"],
                        cg["severity"],
                        cg["detail"],
                    )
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
                    tr_cond = tr.get("condition")
                    _record_gap(
                        curr,
                        "cycle_edge_removed",
                        "error",
                        f"Removed DFS cycle back-edge {curr!r} -> {tgt!r} "
                        f"(condition={tr_cond!r}).",
                    )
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
    pruned = sorted(all_non_end - visited)
    stats["orphans_pruned"] = len(pruned)
    for orphan_sid in pruned:
        orphan_step = steps_map.get(orphan_sid, {})
        orphan_title = orphan_step.get("title", "")
        _record_gap(
            orphan_sid,
            "orphan_subgraph",
            "warning",
            f"Unreachable step {orphan_sid!r} "
            f"(title={orphan_title!r}) pruned from active DAG.",
        )

    final_steps = [steps_map[sid] for sid in reachable_order if sid in visited]
    stats["step_count"] = len(final_steps)
    if max_workflow_steps > 0 and len(final_steps) > max_workflow_steps:
        _record_gap(
            root_step_id or "workflow",
            "workflow_step_budget_exceeded",
            "error",
            f"Converted workflow has {len(final_steps)} steps, exceeding "
            f"max_workflow_steps={max_workflow_steps}. Map large sub-processes "
            "in tool_map.json or split into multiple workflows.",
        )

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
    stats["gaps"] = gaps
    stats["blocking_gaps"] = sum(1 for g in gaps if g["severity"] == "error")
    stats["undeclared_transition_variables"] = sorted({
        i.message
        for i in val.warnings
        if i.code == "UNDECLARED_TRANSITION_VARIABLE"
    })
    return workflow_json, stats


def _collect_xml_files(input_paths: list[Path]) -> list[Path]:
    raw_files: list[Path] = []
    for p in input_paths:
        if not p.exists():
            raise FileNotFoundError(f"BPMN input path not found: {p}")
        if p.is_dir():
            raw_files.extend(sorted(p.rglob("*.xml")))
        else:
            raw_files.append(p)
    if not raw_files:
        raise ValueError("No .xml files found in given BPMN input path(s).")

    # Deduplicate identical processid across nested folders deterministically.
    deduped: list[Path] = []
    seen_pids: set[str] = set()
    for xml_path in raw_files:
        pid = ""
        try:
            root = ET.parse(xml_path).getroot()
            for elem in root.iter():
                if _local_tag(elem) == "process":
                    pid = (elem.attrib.get("processid") or "").strip()
                    break
        except ET.ParseError:
            pass
        if pid:
            if pid in seen_pids:
                continue
            seen_pids.add(pid)
        deduped.append(xml_path)
    return deduped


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
    max_inline_steps: int = 20,
    max_workflow_steps: int = 80,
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
                max_inline_steps=max_inline_steps,
                max_workflow_steps=max_workflow_steps,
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
        "total_gaps":
            sum(len(s.get("gaps", [])) for s in per_file_stats),
        "blocking_gaps":
            sum(s.get("blocking_gaps", 0) for s in per_file_stats),
        "batch_errors": [i.__dict__ for i in batch_report.errors],
        "batch_warnings": [i.__dict__ for i in batch_report.warnings],
        "files":
            per_file_stats,
    }
    report_path = output_dir / "conversion_report.json"
    report_path.write_text(json.dumps(summary, indent=2) + "\n",
                           encoding="utf-8")
    return summary


def _extract_source_urls(xml_paths: list[Path]) -> set[str]:
    """Extracts all HTTP(S) ``<a href>`` URLs from source BPMN XML files."""
    urls: set[str] = set()
    for xml_path in xml_paths:
        try:
            root = ET.parse(xml_path).getroot()
        except ET.ParseError:
            continue
        for elem in root.iter():
            if elem.text and "http" in elem.text.lower():
                cleaned = clean_html_text(elem.text)
                for url in _HTTP_URL_RE.findall(cleaned):
                    urls.add(url.rstrip(".,;:"))
    return urls


def verify_bpmn_conversion(
    input_paths: list[Path],
    converted_dir: Path,
) -> dict[str, Any]:
    """Deterministically verifies edited workflow JSONs against source BPMNs.

    Checks:
      1. All converted workflow JSONs pass ``validate_workflow_batch`` with 0
         errors.
      2. Zero ``[UNRESOLVED]`` condition sentinels remain.
      3. Every HTTP(S) URL in source XMLs is retained in converted JSONs or
         accounted for in ``conversion_report.json`` gaps.
    """
    xml_files = _collect_xml_files(input_paths)
    source_urls = _extract_source_urls(xml_files)

    if not converted_dir.exists() or not converted_dir.is_dir():
        raise FileNotFoundError(
            f"Converted workflow directory not found: {converted_dir}")

    wf_files = sorted(p for p in converted_dir.glob("*.json")
                      if p.name != "conversion_report.json")
    workflows: list[dict[str, Any]] = []
    labels: list[str] = []
    unresolved_sentinels: list[dict[str, str]] = []
    converted_text_blobs: list[str] = []

    for wf_file in wf_files:
        raw_text = wf_file.read_text(encoding="utf-8")
        converted_text_blobs.append(raw_text)
        wf_obj = json.loads(raw_text)
        workflows.append(wf_obj)
        labels.append(wf_file.name)
        for step in wf_obj.get("steps") or []:
            if not isinstance(step, dict):
                continue
            sid = str(step.get("id") or "")
            for tr in step.get("transitions") or []:
                if not isinstance(tr, dict):
                    continue
                cond = tr.get("condition")
                if not isinstance(cond, dict):
                    continue
                for val in cond.values():
                    if isinstance(val, str) and "[UNRESOLVED]" in val:
                        unresolved_sentinels.append({
                            "file": wf_file.name,
                            "step_id": sid,
                            "condition": val,
                        })

    report_path = converted_dir / "conversion_report.json"
    report_text = (report_path.read_text(
        encoding="utf-8") if report_path.exists() else "")
    combined_corpus = "\n".join(converted_text_blobs) + "\n" + report_text
    missing_urls = sorted(
        url for url in source_urls if url not in combined_corpus)

    batch_report = validate_workflow_batch(workflows, labels=labels)
    passed = (bool(workflows) and not batch_report.errors and
              not unresolved_sentinels and not missing_urls)
    return {
        "passed": passed,
        "workflow_count": len(workflows),
        "validation_errors": [i.__dict__ for i in batch_report.errors],
        "validation_warnings": [i.__dict__ for i in batch_report.warnings],
        "unresolved_sentinels": unresolved_sentinels,
        "missing_urls": missing_urls,
    }

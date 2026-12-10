"""Validation rules for CompanionAgentWorkflow JSON definitions."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Optional

_MAX_DISPLAY_NAME_LEN = 63
_MAX_WORKFLOWS_PER_AGENT = 20
_MAX_CONDITION_CLAUSES = 3
_RESERVED_STEP_IDS = frozenset({"__END__"})
_NEGATION_CLAUSE_RE = re.compile(r"^\s*!\s*[A-Za-z_][A-Za-z0-9_.-]*\s*$")
_NULL_LITERAL_RE = re.compile(r"^(?:null|none|undefined)$", re.IGNORECASE)
_BOOL_LITERAL_RE = re.compile(r"^(?:true|false)$", re.IGNORECASE)

_WORKFLOW_RESOURCE_RE = re.compile(
    r"^projects/([^/]+)/locations/([^/]+)/companionAgentWorkflows/([^/]+)$")
_LOGICAL_SPLIT_RE = re.compile(r"\s+(?:AND|OR)\s+|\s*(?:&&|\|\|)\s*",
                               re.IGNORECASE)
_FORBIDDEN_WORD_OP_RE = re.compile(
    r"\b(?:contains|startswith|endswith|in|like|matches|is)\b",
    re.IGNORECASE,
)
_STRING_METHOD_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.-]*)\."
    r"(contains|startsWith|endsWith)\(\s*(.+?)\s*\)\s*$")
_COMPARE_CLAUSE_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*(==|!=|>=|<=|=|>|<)\s*(.+?)\s*$")
_BARE_BOOL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SUPPRESSION_HINT_RE = re.compile(
    r"\b(?:greeting|goodbye|closing|acknowledg|hold|"
    r"non-support|do not trigger)\b",
    re.IGNORECASE,
)
_BROAD_CONDITION_RE = re.compile(
    r"\b(?:after\s+(?:human\s+)?agent\s+has\s+spoken|every\s+turn|always)\b",
    re.IGNORECASE,
)

_VAR_TYPE_KEYS = (
    ("stringType", "string_type"),
    ("numberType", "number_type"),
    ("booleanType", "boolean_type"),
    ("enumType", "enum_type"),
)

_SUPPORTED_STEP_TYPES = frozenset({
    "INFORMATIONAL_MESSAGE",
    "INFORMATION_COLLECTION",
    "SYSTEM_ACTION",
    "MANUAL_ACTION",
    "NESTED_WORKFLOW",
    "END_WORKFLOW",
})


@dataclass
class ValidationIssue:
    """Single validation error or warning on a CompanionAgentWorkflow."""

    severity: str  # "error" | "warning"
    code: str
    message: str
    workflow_name: str = ""
    step_id: str = ""


@dataclass
class WorkflowValidationReport:
    """Aggregated validation results for one or more workflows."""

    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def errors(self) -> list[ValidationIssue]:
        """Returns issues with severity ``'error'``."""
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        """Returns issues with severity ``'warning'``."""
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def is_valid(self) -> bool:
        """Returns True when zero errors were reported."""
        return not self.errors


def _pick(obj: dict[str, Any], *keys: str) -> Any:
    """Returns the first present key value from ``obj``, or None."""
    for key in keys:
        if key in obj and obj[key] is not None:
            return obj[key]
    return None


def _add(
    issues: list[ValidationIssue],
    severity: str,
    code: str,
    message: str,
    wf_label: str,
    step_id: str = "",
) -> None:
    issues.append(
        ValidationIssue(
            severity=severity,
            code=code,
            message=message,
            workflow_name=wf_label,
            step_id=step_id,
        ))


def _validate_variable(
    var_obj: Any,
    wf_label: str,
    step_id: str,
    var_types: dict[str, str],
    issues: list[ValidationIssue],
) -> None:
    """Validates variable ID rules and typed ``variableType`` oneof."""
    if not isinstance(var_obj, dict):
        _add(issues, "error", "INVALID_VARIABLE",
             "Variable must be a JSON object.", wf_label, step_id)
        return

    name = str(_pick(var_obj, "name") or "").strip()
    if not name:
        _add(issues, "error", "MISSING_VARIABLE_NAME",
             "Variable is missing required 'name'.", wf_label, step_id)
    elif "/" in name:
        _add(issues, "error", "SLASH_IN_VARIABLE_NAME",
             f"Variable name {name!r} must not contain '/'.", wf_label, step_id)

    matched_types: list[str] = []
    for camel, snake in _VAR_TYPE_KEYS:
        if camel in var_obj and var_obj[camel] is not None:
            matched_types.append(camel)
        elif snake in var_obj and var_obj[snake] is not None:
            matched_types.append(camel)

    vlabel = name or "<unnamed>"
    if len(matched_types) != 1:
        _add(
            issues,
            "error",
            "INVALID_VARIABLE_TYPE",
            f"Variable {vlabel!r} must define exactly one of "
            "stringType, numberType, booleanType, or enumType.",
            wf_label,
            step_id,
        )
        return

    vtype = matched_types[0]
    if name:
        var_types[name] = vtype
    if vtype == "enumType":
        enum_cfg = _pick(var_obj, "enumType", "enum_type")
        values = (_pick(enum_cfg, "values", "enumValues", "enum_values")
                  if isinstance(enum_cfg, dict) else None)
        if not isinstance(values, list) or not values:
            _add(
                issues,
                "warning",
                "EMPTY_ENUM_VALUES",
                f"Enum variable {vlabel!r} has no enum values.",
                wf_label,
                step_id,
            )
        else:
            desc = str(_pick(var_obj, "description") or "")
            missing_vals = [
                str(v) for v in values if str(v) and str(v) not in desc
            ]
            if missing_vals:
                _add(
                    issues,
                    "warning",
                    "ENUM_VALUES_NOT_IN_DESCRIPTION",
                    f"Enum variable {vlabel!r} is missing allowed value(s) "
                    f"{missing_vals!r} in its description; Companion Agent "
                    "only sends variable names and descriptions to the model.",
                    wf_label,
                    step_id,
                )


def _has_balanced_parens(expr: str) -> bool:
    """Checks parenthesis balance outside quoted string literals."""
    depth = 0
    quote: Optional[str] = None
    escaped = False
    for ch in expr:
        if escaped:
            escaped = False
            continue
        if quote:
            if ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and quote is None


def _strip_outer_grouping_parens(clause: str) -> tuple[str, bool]:
    """Strips balanced outer grouping parentheses while keeping method calls."""
    text = clause.strip()
    had_grouping = False
    while text.startswith("(") and text.endswith(")"):
        candidate = text[1:-1].strip()
        if not _has_balanced_parens(candidate):
            break
        had_grouping = True
        text = candidate
    return text, had_grouping


def _validate_condition(
    cond_obj: Any,
    wf_label: str,
    step_id: str,
    var_types: dict[str, str],
    issues: list[ValidationIssue],
) -> None:
    """Validates transition condition syntax and Console compatibility."""
    if isinstance(cond_obj, str):
        expr = cond_obj.strip()
        is_nl = False
    elif isinstance(cond_obj, dict):
        nl = _pick(cond_obj, "naturalLanguageCondition",
                   "natural_language_condition")
        vc = _pick(cond_obj, "variableCondition", "variable_condition",
                   "expression")
        if nl and not vc:
            expr = str(nl).strip()
            is_nl = True
        elif vc:
            expr = str(vc).strip()
            is_nl = False
        else:
            return
    else:
        return

    if not expr:
        return

    if is_nl:
        if any(ch in expr for ch in ("=", "<", ">")):
            _add(
                issues,
                "warning",
                "OPERATOR_IN_NL_CONDITION",
                f"Natural-language condition {expr!r} contains operator "
                "characters (=, <, >); use variableCondition instead.",
                wf_label,
                step_id,
            )
        return

    has_structured_token = (
        any(ch in expr for ch in ("=", "<", ">", "!")) or
        bool(_LOGICAL_SPLIT_RE.search(expr)) or
        any(m in expr for m in (".contains(", ".startsWith(", ".endsWith(")))
    # Plain natural-language condition without structured condition tokens.
    if not has_structured_token:
        if _FORBIDDEN_WORD_OP_RE.search(expr):
            _add(
                issues,
                "error",
                "FORBIDDEN_CONDITION_OPERATOR",
                f"Condition {expr!r} uses a word operator "
                "(contains/startswith/endswith/in/like/matches/is).",
                wf_label,
                step_id,
            )
        elif _BARE_BOOL_IDENT_RE.fullmatch(expr):
            expected_expr = f"{expr} = true"
            _add(
                issues,
                "warning",
                "BARE_BOOLEAN_CONDITION",
                f"Bare boolean condition {expr!r} should be written "
                f"explicitly as {expected_expr!r}.",
                wf_label,
                step_id,
            )
        return

    if not _has_balanced_parens(expr):
        _add(
            issues,
            "error",
            "UNBALANCED_CONDITION_PARENS",
            f"Condition {expr!r} has unbalanced parentheses or unclosed "
            "quotes.",
            wf_label,
            step_id,
        )
        return

    clauses = _LOGICAL_SPLIT_RE.split(expr)
    if len(clauses) > _MAX_CONDITION_CLAUSES:
        _add(
            issues,
            "warning",
            "TOO_MANY_CONDITION_CLAUSES",
            f"Condition has {len(clauses)} clauses; Console supports at most "
            f"{_MAX_CONDITION_CLAUSES}.",
            wf_label,
            step_id,
        )

    saw_grouping_parens = False
    for raw_clause in clauses:
        clause, had_grouping = _strip_outer_grouping_parens(raw_clause)
        if had_grouping:
            saw_grouping_parens = True
        while clause.startswith("(") and not _has_balanced_parens(clause):
            saw_grouping_parens = True
            clause = clause[1:].strip()
        while clause.endswith(")") and not _has_balanced_parens(clause):
            saw_grouping_parens = True
            clause = clause[:-1].strip()

        method_match = _STRING_METHOD_RE.match(clause)
        if method_match:
            var_name, method_name, arg = method_match.groups()
            if not arg or (arg[0] in ("'", '"') and
                           (len(arg) < 2 or arg[-1] != arg[0])):
                _add(
                    issues,
                    "error",
                    "INVALID_CONDITION_SYNTAX",
                    f"Malformed string method argument in {clause!r} "
                    f"(step {step_id!r}).",
                    wf_label,
                    step_id,
                )
                continue
            base_var = var_name.split(".")[0]
            vtype = var_types.get(base_var)
            if base_var not in var_types:
                _add(
                    issues,
                    "warning",
                    "UNDECLARED_TRANSITION_VARIABLE",
                    f"Transition condition references variable {base_var!r} "
                    "which is not declared in any workflow step variable or "
                    "outputVariableMappings.",
                    wf_label,
                    step_id,
                )
            elif vtype and vtype != "stringType":
                _add(
                    issues,
                    "warning",
                    "NON_STRING_METHOD_OPERATOR",
                    f"String method '.{method_name}()' on non-string variable "
                    f"{var_name!r} may not match runtime value.",
                    wf_label,
                    step_id,
                )
            continue

        if _FORBIDDEN_WORD_OP_RE.search(clause):
            _add(
                issues,
                "error",
                "FORBIDDEN_CONDITION_OPERATOR",
                f"Condition {expr!r} uses an unsupported word operator "
                "(use .contains()/startsWith()/endsWith() instead of infix "
                "word operators).",
                wf_label,
                step_id,
            )
            continue

        if _NEGATION_CLAUSE_RE.match(clause):
            _add(
                issues,
                "error",
                "UNSUPPORTED_NEGATION_SYNTAX",
                f"Negation syntax {clause!r} is not supported; use explicit "
                "'var = false' instead.",
                wf_label,
                step_id,
            )
            continue

        match = _COMPARE_CLAUSE_RE.match(clause)
        if not match:
            _add(
                issues,
                "error",
                "INVALID_CONDITION_SYNTAX",
                f"Malformed condition clause {clause!r} in step {step_id!r}.",
                wf_label,
                step_id,
            )
            continue
        var_name, op, rhs = match.groups()
        rhs_clean = rhs.strip()
        if _NULL_LITERAL_RE.fullmatch(rhs_clean):
            _add(
                issues,
                "error",
                "NULL_COMPARISON_NOT_SUPPORTED",
                f"Null comparison {clause!r} is not supported by the runtime "
                "condition parser.",
                wf_label,
                step_id,
            )
            continue
        base_var = var_name.split(".")[0]
        vtype = var_types.get(base_var)
        if base_var not in var_types:
            _add(
                issues,
                "warning",
                "UNDECLARED_TRANSITION_VARIABLE",
                f"Transition condition references variable {base_var!r} "
                "which is not declared in any workflow step variable or "
                "outputVariableMappings.",
                wf_label,
                step_id,
            )
        elif vtype == "booleanType" and not _BOOL_LITERAL_RE.fullmatch(
                rhs_clean):
            _add(
                issues,
                "error",
                "BOOLEAN_LITERAL_MISMATCH",
                f"Boolean variable {var_name!r} compared against non-boolean "
                f"literal {rhs_clean!r}; use true or false.",
                wf_label,
                step_id,
            )
        elif op in (">", ">=", "<", "<=") and vtype and vtype != "numberType":
            _add(
                issues,
                "warning",
                "NON_NUMERIC_RANGE_OPERATOR",
                f"Operator {op!r} on non-number variable {var_name!r} is "
                "not supported in Console forms.",
                wf_label,
                step_id,
            )

    if saw_grouping_parens:
        _add(
            issues,
            "warning",
            "PARENS_IN_CONDITION",
            f"Condition {expr!r} uses grouping parentheses which Console "
            "condition editor may not render cleanly.",
            wf_label,
            step_id,
        )


def _validate_step_action(
    step: dict[str, Any],
    step_type: str,
    step_id: str,
    wf_label: str,
    var_types: dict[str, str],
    issues: list[ValidationIssue],
) -> None:
    """Validates step-type action count, field placement, and variables."""
    actions = step.get("actions") or []
    if step_type in ("END_WORKFLOW", "NESTED_WORKFLOW"):
        if actions:
            _add(
                issues,
                "error",
                "DISALLOWED_ACTIONS",
                f"{step_type} step {step_id!r} must not contain actions.",
                wf_label,
                step_id,
            )
        return

    if not isinstance(actions, list) or not actions:
        _add(
            issues,
            "error",
            "MISSING_ACTION",
            f"{step_type} step {step_id!r} must define one action.",
            wf_label,
            step_id,
        )
        return

    if len(actions) > 1:
        _add(
            issues,
            "warning",
            "MULTIPLE_ACTIONS_IN_STEP",
            f"Step {step_id!r} has {len(actions)} actions; runtime/Console "
            "only track 1 action per step.",
            wf_label,
            step_id,
        )

    seen_titles: set[str] = set()
    for action in actions:
        if not isinstance(action, dict):
            continue
        title = str(action.get("title") or "").strip()
        if title:
            if title in seen_titles:
                _add(issues, "error", "DUPLICATE_ACTION_TITLE",
                     f"Duplicate action title {title!r} in step {step_id!r}.",
                     wf_label, step_id)
            seen_titles.add(title)

        ha = _pick(action, "humanAgentAction", "human_agent_action") or {}
        sa = _pick(action, "systemAction", "system_action")
        if step_type == "INFORMATIONAL_MESSAGE":
            ira = (_pick(ha, "informationalResponseAction",
                         "informational_response_action",
                         "informationalMessageAction",
                         "informational_message_action") if isinstance(
                             ha, dict) else None)
            if not isinstance(ira, dict):
                _add(
                    issues,
                    "error",
                    "ACTION_TYPE_MISMATCH",
                    "INFORMATIONAL_MESSAGE step requires "
                    "'humanAgentAction.informationalResponseAction'.",
                    wf_label,
                    step_id,
                )
                continue
            if isinstance(ha, dict) and ("informationalMessageAction" in ha or
                                         "informational_message_action" in ha):
                _add(
                    issues,
                    "warning",
                    "DEPRECATED_ACTION_KEY",
                    "Use 'informationalResponseAction' instead of "
                    "'informationalMessageAction' for v2beta1 parity.",
                    wf_label,
                    step_id,
                )
            msc = (_pick(ira, "messageSuggestionConfig",
                         "message_suggestion_config")
                   if isinstance(ira, dict) else None)
            content = (_pick(msc, "content") if isinstance(msc, dict) else None)
            if not content:
                _add(
                    issues,
                    "warning",
                    "MISSING_MESSAGE_CONTENT",
                    "INFORMATIONAL_MESSAGE should populate "
                    "informationalResponseAction.messageSuggestionConfig."
                    "content.",
                    wf_label,
                    step_id,
                )
        elif step_type == "INFORMATION_COLLECTION":
            ica = (_pick(ha, "informationCollectionAction",
                         "information_collection_action") if isinstance(
                             ha, dict) else None)
            if not isinstance(ica, dict):
                _add(
                    issues,
                    "error",
                    "ACTION_TYPE_MISMATCH",
                    "INFORMATION_COLLECTION step requires "
                    "'humanAgentAction.informationCollectionAction'.",
                    wf_label,
                    step_id,
                )
                continue
            variables = ica.get("variables")
            if not variables:
                _add(
                    issues,
                    "error",
                    "MISSING_VARIABLES",
                    "INFORMATION_COLLECTION step must declare at least one "
                    "variable.",
                    wf_label,
                    step_id,
                )
            else:
                for var in variables:
                    _validate_variable(var, wf_label, step_id, var_types,
                                       issues)
            msc = (_pick(ica, "messageSuggestionConfig",
                         "message_suggestion_config")
                   if isinstance(ica, dict) else None)
            if not (_pick(msc, "content") if isinstance(msc, dict) else None):
                _add(
                    issues,
                    "warning",
                    "MISSING_MESSAGE_CONTENT",
                    "INFORMATION_COLLECTION step should populate "
                    "messageSuggestionConfig.content.",
                    wf_label,
                    step_id,
                )
        elif step_type == "MANUAL_ACTION":
            mesa = (_pick(ha, "manualExternalSystemAction",
                          "manual_external_system_action") if isinstance(
                              ha, dict) else None)
            if not isinstance(mesa, dict):
                _add(
                    issues,
                    "error",
                    "ACTION_TYPE_MISMATCH",
                    "MANUAL_ACTION step requires "
                    "'humanAgentAction.manualExternalSystemAction'.",
                    wf_label,
                    step_id,
                )
                continue
            for var in mesa.get("variables") or []:
                _validate_variable(var, wf_label, step_id, var_types, issues)
            details = _pick(mesa, "displayDetails", "display_details")
            content = (_pick(details, "content")
                       if isinstance(details, dict) else None)
            if not content:
                _add(
                    issues,
                    "warning",
                    "MISSING_DISPLAY_DETAILS",
                    "MANUAL_ACTION step should populate "
                    "displayDetails.content.",
                    wf_label,
                    step_id,
                )
        elif step_type == "SYSTEM_ACTION":
            if not isinstance(sa, dict):
                _add(issues, "error", "MISSING_SYSTEM_ACTION",
                     "SYSTEM_ACTION step requires 'systemAction'.", wf_label,
                     step_id)
                continue
            ces_tool_spec = _pick(sa, "cesToolSpec", "ces_tool_spec")
            ces_toolset_spec = _pick(sa, "cesToolsetSpec", "ces_toolset_spec",
                                     "toolsetTool", "toolset_tool")
            legacy_tool = _pick(sa, "tool")
            has_tool = False
            if isinstance(ces_tool_spec, dict) and str(
                    _pick(ces_tool_spec, "cesTool", "ces_tool") or "").strip():
                has_tool = True
                if _pick(ces_tool_spec, "proactiveEnabled",
                         "proactive_enabled") is True:
                    _add(
                        issues,
                        "warning",
                        "PROACTIVE_WORKFLOW_TOOL",
                        "Workflow SYSTEM_ACTION cesToolSpec sets "
                        "proactiveEnabled=true; workflow-only tools should "
                        "use proactiveEnabled=false, reactiveEnabled=true to "
                        "avoid cross-branch triggering.",
                        wf_label,
                        step_id,
                    )
            elif isinstance(ces_toolset_spec, dict) and str(
                    _pick(ces_toolset_spec, "cesToolset", "ces_toolset",
                          "toolset", "operationId", "operation_id", "toolId",
                          "tool_id") or "").strip():
                has_tool = True
                if ("toolId" in ces_toolset_spec or
                        "tool_id" in ces_toolset_spec):
                    _add(
                        issues,
                        "error",
                        "INVALID_TOOLSET_FIELD",
                        "toolsetTool uses invalid field 'toolId'; use "
                        "'operationId' per v2beta1 proto.",
                        wf_label,
                        step_id,
                    )
                if _pick(ces_toolset_spec, "proactiveEnabled",
                         "proactive_enabled") is True:
                    _add(
                        issues,
                        "warning",
                        "PROACTIVE_WORKFLOW_TOOL",
                        "Workflow SYSTEM_ACTION toolsetTool sets "
                        "proactiveEnabled=true; workflow-only tools should "
                        "use proactiveEnabled=false, reactiveEnabled=true.",
                        wf_label,
                        step_id,
                    )
            elif isinstance(legacy_tool, str) and legacy_tool.strip():
                has_tool = True
            if not has_tool:
                _add(
                    issues,
                    "warning",
                    "MISSING_CES_TOOL_BINDING",
                    "SYSTEM_ACTION step has missing or unconfigured "
                    "cesToolSpec / toolsetTool.",
                    wf_label,
                    step_id,
                )
            details = _pick(sa, "displayDetails", "display_details")
            if not (_pick(details, "content")
                    if isinstance(details, dict) else None):
                _add(
                    issues,
                    "warning",
                    "MISSING_DISPLAY_DETAILS",
                    "SYSTEM_ACTION should populate displayDetails.content.",
                    wf_label,
                    step_id,
                )
            mappings = _pick(sa, "outputVariableMappings",
                             "output_variable_mappings") or []
            for m in mappings:
                if isinstance(m, dict) and "variable" in m:
                    _validate_variable(m["variable"], wf_label, step_id,
                                       var_types, issues)


def validate_workflow(
    workflow: dict[str, Any],
    workflow_label: str = "",
) -> WorkflowValidationReport:
    """Validates a single ``CompanionAgentWorkflow`` JSON dictionary."""
    issues: list[ValidationIssue] = []
    display_name = str(_pick(workflow, "displayName", "display_name") or
                       "").strip()
    wf_label = (workflow_label or display_name or workflow.get("name") or
                "<workflow>")

    if not display_name:
        _add(issues, "error", "MISSING_DISPLAY_NAME",
             "Workflow is missing required 'displayName'.", wf_label)
    elif len(display_name) > _MAX_DISPLAY_NAME_LEN:
        _add(
            issues,
            "error",
            "DISPLAY_NAME_TOO_LONG",
            f"displayName length {len(display_name)} exceeds limit of "
            f"{_MAX_DISPLAY_NAME_LEN} characters.",
            wf_label,
        )

    steps = workflow.get("steps") or []
    if not isinstance(steps, list) or not steps:
        _add(issues, "error", "EMPTY_STEPS", "Workflow must contain steps.",
             wf_label)
        return WorkflowValidationReport(issues=issues)

    steps_by_id: dict[str, dict[str, Any]] = {}
    adjacency: dict[str, list[str]] = {}
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            _add(issues, "error", "INVALID_STEP",
                 f"Step at index {idx} must be an object.", wf_label)
            continue
        sid = str(step.get("id") or "").strip()
        if not sid:
            _add(issues, "error", "MISSING_STEP_ID",
                 f"Step at index {idx} is missing required 'id'.", wf_label)
            continue
        if "/" in sid:
            _add(issues, "error", "SLASH_IN_STEP_ID",
                 f"Step ID {sid!r} must not contain '/'.", wf_label, sid)
        if sid in _RESERVED_STEP_IDS:
            _add(issues, "error", "RESERVED_STEP_ID",
                 f"Step ID {sid!r} is reserved by the runtime.", wf_label, sid)
        if sid in steps_by_id:
            _add(issues, "error", "DUPLICATE_STEP_ID",
                 f"Duplicate step ID {sid!r}.", wf_label, sid)
        else:
            steps_by_id[sid] = step
            adjacency[sid] = []

    root_id = str(_pick(workflow, "rootStepId", "root_step_id") or "").strip()
    if root_id:
        if "/" in root_id:
            _add(issues, "error", "SLASH_IN_ROOT_STEP_ID",
                 f"rootStepId {root_id!r} must not contain '/'.", wf_label)
        if root_id not in steps_by_id:
            _add(issues, "error", "UNKNOWN_ROOT_STEP_ID",
                 f"rootStepId {root_id!r} does not match any step.", wf_label)
    elif steps_by_id:
        root_id = next(iter(steps_by_id))

    # First pass collects variables + step validation
    var_types: dict[str, str] = {}
    pending_conditions: list[tuple[str, Any]] = []

    wf_name = str(workflow.get("name") or "")
    wf_match = _WORKFLOW_RESOURCE_RE.match(wf_name)
    seen_nested_targets: set[str] = set()

    for sid, step in steps_by_id.items():
        stype = str(step.get("type") or "").strip()
        if not stype:
            _add(issues, "error", "MISSING_STEP_TYPE",
                 f"Step {sid!r} is missing required 'type'.", wf_label, sid)
        elif stype not in _SUPPORTED_STEP_TYPES:
            _add(issues, "warning", "UNKNOWN_STEP_TYPE",
                 f"Unrecognized step type {stype!r}.", wf_label, sid)

        nested = _pick(step, "nestedWorkflow", "nested_workflow")
        if stype != "NESTED_WORKFLOW" and nested is not None:
            _add(
                issues,
                "error",
                "DISALLOWED_NESTED_WORKFLOW",
                "nestedWorkflow can only be set when step type is "
                "NESTED_WORKFLOW.",
                wf_label,
                sid,
            )

        if stype == "NESTED_WORKFLOW":
            canonical_wf = (_pick(nested, "companionAgentWorkflow",
                                  "companion_agent_workflow") if isinstance(
                                      nested, dict) else None)
            alt_wf = (_pick(nested, "workflow")
                      if isinstance(nested, dict) else None)
            if alt_wf and not canonical_wf:
                _add(
                    issues,
                    "error",
                    "INVALID_NESTED_WORKFLOW_FIELD",
                    "Use 'nestedWorkflow.companionAgentWorkflow' instead of "
                    "'workflow' per live v2beta1 proto.",
                    wf_label,
                    sid,
                )
            target_wf = canonical_wf or alt_wf
            target_match = (_WORKFLOW_RESOURCE_RE.match(str(target_wf))
                            if target_wf else None)
            if not target_wf or not target_match:
                _add(
                    issues,
                    "error",
                    "INVALID_NESTED_WORKFLOW",
                    "NESTED_WORKFLOW requires full resource path "
                    "'projects/{p}/locations/{l}/"
                    "companionAgentWorkflows/{id}'.",
                    wf_label,
                    sid,
                )
            else:
                if wf_name and target_wf == wf_name:
                    _add(issues, "error", "SELF_NESTED_WORKFLOW",
                         "Workflow cannot nest itself.", wf_label, sid)
                if wf_match and (target_match.group(1) != wf_match.group(1) or
                                 target_match.group(2) != wf_match.group(2)):
                    _add(
                        issues,
                        "error",
                        "CROSS_LOCATION_NESTED_WORKFLOW",
                        f"Nested workflow {target_wf!r} must be in the same "
                        f"project and location as parent {wf_name!r}.",
                        wf_label,
                        sid,
                    )
                if str(target_wf) in seen_nested_targets:
                    _add(
                        issues,
                        "warning",
                        "DUPLICATE_NESTED_WORKFLOW",
                        f"Nested workflow {target_wf!r} is referenced more "
                        "than once in the same parent workflow.",
                        wf_label,
                        sid,
                    )
                seen_nested_targets.add(str(target_wf))

        _validate_step_action(step, stype, sid, wf_label, var_types, issues)

        transitions = step.get("transitions") or []
        if stype == "END_WORKFLOW" and transitions:
            _add(issues, "error", "TRANSITIONS_ON_END_STEP",
                 "END_WORKFLOW step must not define transitions.", wf_label,
                 sid)

        default_count = 0
        for tr in transitions:
            if not isinstance(tr, dict):
                continue
            target_sid = str(_pick(tr, "targetStepId", "target_step_id") or
                             "").strip()
            if not target_sid:
                _add(issues, "error", "MISSING_TARGET_STEP_ID",
                     "Transition is missing targetStepId.", wf_label, sid)
            else:
                if "/" in target_sid:
                    _add(issues, "error", "SLASH_IN_TARGET_STEP_ID",
                         f"targetStepId {target_sid!r} must not contain '/'.",
                         wf_label, sid)
                if target_sid not in steps_by_id:
                    _add(
                        issues,
                        "error",
                        "UNKNOWN_TARGET_STEP_ID",
                        f"Transition references missing step {target_sid!r}.",
                        wf_label,
                        sid,
                    )
                else:
                    adjacency[sid].append(target_sid)

            cond = tr.get("condition")
            if not cond:
                default_count += 1
            else:
                pending_conditions.append((sid, cond))
        if default_count > 1:
            _add(
                issues,
                "error",
                "MULTIPLE_DEFAULT_TRANSITIONS",
                f"Step {sid!r} has {default_count} unconditional fallback "
                "transitions (at most 1 allowed).",
                wf_label,
                sid,
            )
        if (stype == "SYSTEM_ACTION" and transitions and default_count == 0):
            _add(
                issues,
                "warning",
                "MISSING_SYSTEM_ACTION_FALLBACK",
                f"SYSTEM_ACTION step {sid!r} has conditional transitions "
                "without an unconditional fallback transition; tool failures "
                "may stall the workflow.",
                wf_label,
                sid,
            )

    for sid, cond in pending_conditions:
        _validate_condition(cond, wf_label, sid, var_types, issues)

    # Iterative cycle + reachability check from root
    if root_id in steps_by_id:
        visited: set[str] = set()
        state: dict[str, int] = {}  # 1 = visiting, 2 = done
        stack: list[tuple[str, int]] = [(root_id, 0)]
        state[root_id] = 1
        visited.add(root_id)
        while stack:
            curr, idx = stack[-1]
            nbrs = adjacency.get(curr, [])
            if idx < len(nbrs):
                stack[-1] = (curr, idx + 1)
                nxt = nbrs[idx]
                if state.get(nxt) == 1:
                    _add(
                        issues,
                        "error",
                        "CYCLE_DETECTED",
                        f"Cycle detected reaching step {nxt!r} from {curr!r}.",
                        wf_label,
                        curr,
                    )
                elif nxt not in state:
                    state[nxt] = 1
                    visited.add(nxt)
                    stack.append((nxt, 0))
            else:
                state[curr] = 2
                stack.pop()

        for sid in steps_by_id:
            if sid not in visited:
                _add(
                    issues,
                    "error",
                    "ORPHAN_STEP",
                    f"Step {sid!r} is unreachable from root step {root_id!r}.",
                    wf_label,
                    sid,
                )

    return WorkflowValidationReport(issues=issues)


def validate_workflow_batch(
    workflows: list[dict[str, Any]],
    labels: Optional[list[str]] = None,
) -> WorkflowValidationReport:
    """Validates a batch of workflows including cross-workflow constraints."""
    combined = WorkflowValidationReport()
    nested_children: dict[str, set[str]] = {}
    by_name: dict[str, dict[str, Any]] = {}

    for idx, wf in enumerate(workflows):
        lbl = labels[idx] if labels and idx < len(labels) else ""
        report = validate_workflow(wf, workflow_label=lbl)
        combined.issues.extend(report.issues)
        wf_name = str(wf.get("name") or "")
        if wf_name:
            by_name[wf_name] = wf
        children: set[str] = set()
        for step in wf.get("steps") or []:
            if not isinstance(step, dict):
                continue
            nested = _pick(step, "nestedWorkflow", "nested_workflow")
            if isinstance(nested, dict):
                child = _pick(nested, "companionAgentWorkflow",
                              "companion_agent_workflow", "workflow")
                if isinstance(child, str) and child:
                    children.add(child)
        nested_children[wf_name or lbl] = children

    if len(workflows) > _MAX_WORKFLOWS_PER_AGENT:
        _add(
            combined.issues,
            "warning",
            "WORKFLOW_CAP_EXCEEDED",
            f"Batch contains {len(workflows)} workflows; runtime enforces a "
            f"cap of {_MAX_WORKFLOWS_PER_AGENT} live workflows per "
            "CompanionAgent.",
            "<batch>",
        )

    for parent_key, children in nested_children.items():
        for child_name in sorted(children):
            child_wf = by_name.get(child_name)
            if not child_wf:
                continue
            child_steps = child_wf.get("steps") or []
            child_root_id = str(
                _pick(child_wf, "rootStepId", "root_step_id") or "").strip()
            for step in child_steps:
                if not isinstance(step, dict):
                    continue
                if (child_root_id and step.get("id") == child_root_id and
                        step.get("type") == "END_WORKFLOW"):
                    _add(
                        combined.issues,
                        "error",
                        "NESTED_CHILD_ROOT_IS_END",
                        f"Child workflow {child_name!r} referenced by "
                        f"{parent_key!r} has an END_WORKFLOW rootStepId "
                        "(nested children must have a meaningful root step).",
                        parent_key,
                    )
                if step.get("type") == "NESTED_WORKFLOW":
                    _add(
                        combined.issues,
                        "error",
                        "MULTI_LEVEL_NESTING",
                        f"Child workflow {child_name!r} referenced by "
                        f"{parent_key!r} contains NESTED_WORKFLOW steps "
                        "(only single-level nesting is supported).",
                        parent_key,
                    )
                    break

    return combined


def _collect_workflow_bound_tools(workflows: list[dict[str, Any]]) -> set[str]:
    """Extracts CES tool resource paths bound inside workflow SYSTEM_ACTIONs."""
    bound: set[str] = set()
    for wf in workflows:
        for step in wf.get("steps") or []:
            if not isinstance(step, dict):
                continue
            for action in step.get("actions") or []:
                if not isinstance(action, dict):
                    continue
                sa = _pick(action, "systemAction", "system_action")
                if not isinstance(sa, dict):
                    continue
                cts = _pick(sa, "cesToolSpec", "ces_tool_spec")
                if isinstance(cts, dict):
                    tool_ref = str(_pick(cts, "cesTool", "ces_tool") or
                                   "").strip()
                    if tool_ref:
                        bound.add(tool_ref)
    return bound


def validate_companion_agent(
    companion_agent: dict[str, Any],
    workflows: Optional[list[dict[str, Any]]] = None,
) -> WorkflowValidationReport:
    """Validates CompanionAgent tool, workflow, and guidance hygiene."""
    issues: list[ValidationIssue] = []
    ca_label = str(
        _pick(companion_agent, "displayName", "display_name") or
        companion_agent.get("name") or "<companion_agent>")

    wf_bound_tools = _collect_workflow_bound_tools(workflows or [])

    for spec in (_pick(companion_agent, "cesToolSpecs", "ces_tool_specs") or
                 []):
        if not isinstance(spec, dict):
            continue
        tool_ref = str(_pick(spec, "cesTool", "ces_tool") or "").strip()
        if (tool_ref and tool_ref in wf_bound_tools and
                _pick(spec, "proactiveEnabled", "proactive_enabled") is True):
            _add(
                issues,
                "warning",
                "PROACTIVE_WORKFLOW_TOOL",
                f"Workflow-bound tool {tool_ref!r} has proactiveEnabled=true "
                "in cesToolSpecs; set proactiveEnabled=false, "
                "reactiveEnabled=true to prevent out-of-step triggering.",
                ca_label,
            )

    wf_specs = (_pick(companion_agent, "companionAgentWorkflowSpecs",
                      "companion_agent_workflow_specs") or [])
    if len(wf_specs) > _MAX_WORKFLOWS_PER_AGENT:
        _add(
            issues,
            "error",
            "WORKFLOW_CAP_EXCEEDED",
            f"CompanionAgent attaches {len(wf_specs)} workflows; server hard "
            f"cap is {_MAX_WORKFLOWS_PER_AGENT} (kMaxCompanionAgentWorkflows).",
            ca_label,
        )
    seen_wf_refs: set[str] = set()
    for wf_spec in wf_specs:
        if not isinstance(wf_spec, dict):
            continue
        wf_ref = str(wf_spec.get("workflow") or "").strip()
        if wf_ref:
            if wf_ref in seen_wf_refs:
                _add(
                    issues,
                    "error",
                    "DUPLICATE_WORKFLOW_SPEC",
                    f"Duplicate workflow attachment {wf_ref!r} in "
                    "companionAgentWorkflowSpecs.",
                    ca_label,
                )
            seen_wf_refs.add(wf_ref)
        if _pick(wf_spec, "proactiveEnabled", "proactive_enabled") is not True:
            _add(
                issues,
                "warning",
                "WORKFLOW_NOT_PROACTIVE",
                f"Workflow spec {wf_ref!r} does not set proactiveEnabled=true; "
                "attached workflows will not trigger proactively.",
                ca_label,
            )
        if _pick(wf_spec, "reactiveEnabled", "reactive_enabled") is True:
            _add(
                issues,
                "warning",
                "REACTIVE_WORKFLOW_SPEC",
                f"Workflow spec {wf_ref!r} sets reactiveEnabled=true; keep "
                "proactiveEnabled=true, reactiveEnabled=false to avoid "
                "accidental workflow re-triggering.",
                ca_label,
            )

    overarching = str(
        _pick(companion_agent, "overarchingGuidance", "overarching_guidance") or
        "").strip()
    if not overarching or not _SUPPRESSION_HINT_RE.search(overarching):
        _add(
            issues,
            "warning",
            "MISSING_NON_SUPPORT_SUPPRESSION",
            "overarchingGuidance does not include a non-support / "
            "greeting-goodbye suppression rule; guidance or tools may "
            "over-fire on low-signal turns.",
            ca_label,
        )

    instructions = (_pick(companion_agent, "guidanceInstructions",
                          "guidance_instructions") or [])
    for instr in instructions:
        if not isinstance(instr, dict):
            continue
        title = str(
            _pick(instr, "displayName", "display_name", "title") or
            "<guidance>")
        cond = str(instr.get("condition") or "").strip()
        if (cond and _BROAD_CONDITION_RE.search(cond) and
                not _SUPPRESSION_HINT_RE.search(cond)):
            _add(
                issues,
                "warning",
                "BROAD_GUIDANCE_CONDITION",
                f"Guidance {title!r} has a broad condition ({cond!r}) "
                "without greeting/goodbye/acknowledgment exclusions.",
                ca_label,
            )

    return WorkflowValidationReport(issues=issues)

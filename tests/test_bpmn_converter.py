"""Unit tests for deterministic BPMN 2.0 XML to CA Workflow conversion."""

from __future__ import annotations

import base64
import json
from pathlib import Path

from agent_assist_migrator.bpmn_converter import (
    clean_html_text,
    convert_bpmn_batch,
    convert_bpmn_file,
)
from agent_assist_migrator.cli import main
from agent_assist_migrator.workflow_validator import validate_workflow


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def test_clean_html_text_preserves_bullets_and_strips_tags() -> None:
    html = ('<p><img src="https://example.invalid/icon.png">&nbsp;'
            "<strong>Steps:</strong></p>"
            "<ul><li>Check status</li><li>Confirm address</li></ul>")
    cleaned = clean_html_text(html)
    assert "Steps:" in cleaned
    assert "- Check status" in cleaned
    assert "- Confirm address" in cleaned
    assert "<img" not in cleaned


def test_convert_bpmn_file_collapses_gateways_breaks_cycles_and_prunes_orphans(
    tmp_path: Path,) -> None:
    sub_uuid = "1.aaaa0000-1111-2222-3333-444455556666"
    sub_xml = tmp_path / f"{sub_uuid}.xml"
    sub_xml.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_Sub" name="Sub Verification" processid="{sub_uuid}">
    <bpmn:startEvent id="start_sub" />
    <bpmn:task id="task_sub_info" name="Verify Customer" type="info">
      <bpmn:stepBodyEn><![CDATA[<p>Verify customer ID.</p>]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:endEvent id="end_sub" />
    <bpmn:sequenceFlow id="f1" sourceRef="start_sub" targetRef="task_sub_info" />
    <bpmn:sequenceFlow id="f2" sourceRef="task_sub_info" targetRef="end_sub" />
  </bpmn:process>
</bpmn:definitions>
""",
        encoding="utf-8",
    )

    main_xml = tmp_path / "sample_flow.xml"
    long_title = "Synthetic BPMN Workflow With A Name Longer Than Sixty Three Characters Here"
    main_xml.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_Main" name="{long_title}" processid="1.main-uuid">
    <bpmn:serachDescriptionEn><![CDATA[Handle generic order lookup and escalation.]]></bpmn:serachDescriptionEn>
    <bpmn:startEvent id="StartEvent_1" />
    <bpmn:task id="task_init" name="Initialize BO variables" type="function" />
    <bpmn:task id="task_lookup" name="Order Lookup Service" taskid="t-lookup" type="function" toolkit="ORDERS" />
    <bpmn:task id="task_reason" name="Ask/Reason" type="multi">
      <bpmn:stepQuestionEn><![CDATA[<p>What is the customer requesting?</p>]]></bpmn:stepQuestionEn>
      <bpmn:stepSignalsEn><![CDATA[<p id='refund/req'>1. Refund</p><p id='status'>2. Status</p>]]></bpmn:stepSignalsEn>
    </bpmn:task>
    <bpmn:exclusiveGateway id="gw_reason" />
    <bpmn:task id="task_info" name="Explain Status" type="info">
      <bpmn:stepBodyEn><![CDATA[<ul><li>Share current tracking number.</li></ul>]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:task id="task_link" name="Run Verification" type="link" signalvalues="{_b64(sub_uuid)}" />
    <bpmn:task id="task_orphan" name="Disconnected Exception" type="function" />
    <bpmn:task id="task_logger" name="elEnd" type="endLogger" />
    <bpmn:endEvent id="EndEvent_1" />

    <bpmn:sequenceFlow id="sf1" sourceRef="StartEvent_1" targetRef="task_init" />
    <bpmn:sequenceFlow id="sf2" sourceRef="task_init" targetRef="task_lookup" />
    <bpmn:sequenceFlow id="sf3" sourceRef="task_lookup" targetRef="task_reason" />
    <bpmn:sequenceFlow id="sf4" sourceRef="task_reason" targetRef="gw_reason" />
    <bpmn:sequenceFlow id="sf5" sourceRef="gw_reason" targetRef="task_link" condition="tw.local.answer%3D%3D%22refund_req%22" />
    <bpmn:sequenceFlow id="sf6" sourceRef="gw_reason" targetRef="task_info" condition="DEFAULT" />
    <!-- Cycle back edge from task_info -> task_reason must be broken cleanly -->
    <bpmn:sequenceFlow id="sf_cycle" sourceRef="task_info" targetRef="task_reason" name="retry" />
    <bpmn:sequenceFlow id="sf7" sourceRef="task_info" targetRef="task_logger" />
    <bpmn:sequenceFlow id="sf8" sourceRef="task_link" targetRef="task_logger" />
    <bpmn:sequenceFlow id="sf9" sourceRef="task_logger" targetRef="EndEvent_1" />
    <bpmn:sequenceFlow id="sf_orph" sourceRef="task_orphan" targetRef="EndEvent_1" />
  </bpmn:process>
</bpmn:definitions>
""",
        encoding="utf-8",
    )

    tool_map = tmp_path / "tool_map.json"
    tool_map.write_text(
        json.dumps({
            "Order Lookup Service": {
                "ces_tool":
                    "projects/demo-proj/locations/us/apps/app1/tools/lookup_order",
                "output_variables": [{
                    "name": "order_state",
                    "type": "stringType"
                }],
            }
        }),
        encoding="utf-8",
    )

    out_dir = tmp_path / "converted"
    assert (main([
        "convert-bpmn",
        str(tmp_path),
        "--out",
        str(out_dir),
        "--project",
        "demo-proj",
        "--tool-map",
        str(tool_map),
    ]) == 0)

    # Validate output directory directly (should ignore conversion_report.json)
    assert main(["workflow", "validate", str(out_dir)]) == 0

    main_files = [
        p for p in out_dir.glob("*.json") if
        p.name != "conversion_report.json" and "sub_verification" not in p.name
    ]
    assert len(main_files) == 1
    wf = json.loads(main_files[0].read_text(encoding="utf-8"))
    assert len(wf["displayName"]) <= 63
    assert wf["rootStepId"] == "task_lookup"
    by_id = {s["id"]: s for s in wf["steps"]}
    assert "task_init" not in by_id
    assert "task_orphan" not in by_id
    assert "task_logger" not in by_id
    assert by_id["task_lookup"]["type"] == "SYSTEM_ACTION"
    assert by_id["task_link"]["type"] == "NESTED_WORKFLOW"
    assert validate_workflow(wf).is_valid


def test_convert_bpmn_gateway_directly_after_start(tmp_path: Path) -> None:
    xml_file = tmp_path / "gw_start.xml"
    xml_file.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_GW" name="Start Gateway Flow">
    <bpmn:startEvent id="StartEvent_1" />
    <bpmn:exclusiveGateway id="gw1" />
    <bpmn:task id="t_a" name="Option A" type="info">
      <bpmn:stepBodyEn><![CDATA[Follow path A.]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:task id="t_b" name="Option B" type="info">
      <bpmn:stepBodyEn><![CDATA[Follow path B.]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:endEvent id="EndEvent_1" />
    <bpmn:sequenceFlow id="s0" sourceRef="StartEvent_1" targetRef="gw1" />
    <bpmn:sequenceFlow id="s1" sourceRef="gw1" targetRef="t_a" name="Has Plan A" condition="tw.local.plan.match(/PlanA/ig)" />
    <bpmn:sequenceFlow id="s2" sourceRef="gw1" targetRef="t_b" condition="DEFAULT" />
    <bpmn:sequenceFlow id="s3" sourceRef="t_a" targetRef="EndEvent_1" />
    <bpmn:sequenceFlow id="s4" sourceRef="t_b" targetRef="EndEvent_1" />
  </bpmn:process>
</bpmn:definitions>
""",
        encoding="utf-8",
    )
    wf, stats = convert_bpmn_file(xml_file, project_id="demo-proj")
    assert wf["rootStepId"] == "start_router"
    assert stats["validation_errors"] == 0
    assert len(wf["steps"][0]["transitions"]) == 2

    batch_summary = convert_bpmn_batch([xml_file], tmp_path / "out")
    assert batch_summary["converted_count"] == 1
    assert batch_summary["valid_count"] == 1


def test_convert_bpmn_inline_subflows_lang_both_and_init_tool_map(
    tmp_path: Path,) -> None:
    sub_uuid = "1.sub-0001"
    sub_xml = tmp_path / f"{sub_uuid}.xml"
    sub_xml.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_Sub" name="Sub Checklist" processid="{sub_uuid}">
    <bpmn:startEvent id="s0" />
    <bpmn:task id="sub_step" name="Verify ID" type="info">
      <bpmn:stepBodyEn><![CDATA[Verify photo ID.]]></bpmn:stepBodyEn>
      <bpmn:stepBodyFr><![CDATA[Verifier piece d'identite.]]></bpmn:stepBodyFr>
    </bpmn:task>
    <bpmn:endEvent id="e0" />
    <bpmn:sequenceFlow id="sf1" sourceRef="s0" targetRef="sub_step" />
    <bpmn:sequenceFlow id="sf2" sourceRef="sub_step" targetRef="e0" />
  </bpmn:process>
</bpmn:definitions>
""",
        encoding="utf-8",
    )
    parent_xml = tmp_path / "parent.xml"
    parent_xml.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_P" name="Order Flow" processid="1.parent-0001">
    <bpmn:startEvent id="p_start" />
    <bpmn:task id="task_init" name="Initialize BO variables" type="function" />
    <bpmn:task id="task_link" name="Sub Verification" type="link" signalvalues="{_b64(sub_uuid)}" />
    <bpmn:endEvent id="p_end" />
    <bpmn:sequenceFlow id="pf1" sourceRef="p_start" targetRef="task_init" />
    <bpmn:sequenceFlow id="pf2" sourceRef="task_init" targetRef="task_link" />
    <bpmn:sequenceFlow id="pf3" sourceRef="task_link" targetRef="p_end" />
  </bpmn:process>
</bpmn:definitions>
""",
        encoding="utf-8",
    )

    tmap_out = tmp_path / "tool_map_init.json"
    assert main(
        ["convert-bpmn",
         str(tmp_path), "--init-tool-map",
         str(tmap_out)]) == 0
    tmap_data = json.loads(tmap_out.read_text(encoding="utf-8"))
    assert tmap_data["Initialize BO variables"]["action"] == "drop"
    assert tmap_data["Sub Verification"]["_occurrences"] == 1

    out_dir = tmp_path / "out_both"
    assert (main([
        "convert-bpmn",
        str(parent_xml),
        str(sub_xml),
        "--out",
        str(out_dir),
        "--project",
        "demo-proj",
        "--lang",
        "both",
        "--inline-subflows",
    ]) == 0)
    assert main(["workflow", "validate", str(out_dir)]) == 0

    en_wf = json.loads((out_dir / "order_flow_en.json").read_text("utf-8"))
    fr_wf = json.loads((out_dir / "order_flow_fr.json").read_text("utf-8"))
    assert all(s["type"] != "NESTED_WORKFLOW" for s in en_wf["steps"])
    assert any(s["id"] == "task_link__sub_step" for s in en_wf["steps"])
    fr_msg = fr_wf["steps"][0]["actions"][0]["humanAgentAction"][
        "informationalResponseAction"]["messageSuggestionConfig"]["content"]
    assert "Verifier" in fr_msg


def test_compound_and_mixed_conditions_validate_cleanly(tmp_path: Path) -> None:
    xml_path = tmp_path / "compound_conds.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_Cond" name="Compound Conditions Flow">
    <bpmn:startEvent id="start_1" />
    <bpmn:task id="task_ask" name="Visit Needed" type="yesno">
      <bpmn:stepQuestionEn><![CDATA[<p>Need visit?</p>]]></bpmn:stepQuestionEn>
      <bpmn:stepSignalsEn><![CDATA[<p id='y'>1. Yes</p><p id='n'>2. No</p>]]></bpmn:stepSignalsEn>
    </bpmn:task>
    <bpmn:exclusiveGateway id="gw_1" />
    <bpmn:task id="task_yes" name="Schedule Visit" type="info">
      <bpmn:stepBodyEn><![CDATA[<p>Book visit.</p>]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:task id="task_no" name="Close Case" type="info">
      <bpmn:stepBodyEn><![CDATA[<p>Close case.</p>]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:endEvent id="end_1" />
    <bpmn:sequenceFlow id="f1" sourceRef="start_1" targetRef="task_ask" />
    <bpmn:sequenceFlow id="f2" sourceRef="task_ask" targetRef="gw_1" />
    <bpmn:sequenceFlow id="f3" sourceRef="gw_1" targetRef="task_yes" name="1.yes" condition="tw.local.answer%3D%3D%22y%22" />
    <bpmn:sequenceFlow id="f4" sourceRef="gw_1" targetRef="task_no" name="1.no and transfer" condition="tw.local.answer%3D%3D%22n%22%26%26%20tw.local.route%3D%3D%22transfer%22" />
    <bpmn:sequenceFlow id="f5" sourceRef="gw_1" targetRef="task_no" name="2.no" condition="tw.local.answer%3D%3D%22n%22" />
    <bpmn:sequenceFlow id="f6" sourceRef="task_yes" targetRef="end_1" />
    <bpmn:sequenceFlow id="f7" sourceRef="task_no" targetRef="end_1" />
  </bpmn:process>
</bpmn:definitions>""",
        encoding="utf-8",
    )
    wf, stats = convert_bpmn_file(xml_path, project_id="demo-proj")
    report = validate_workflow(wf)
    assert not report.errors
    assert [w.code for w in report.warnings] == [
        "UNDECLARED_TRANSITION_VARIABLE"
    ]
    assert stats["undeclared_transition_variables"]
    ask_step = next(s for s in wf["steps"] if s["id"] == "task_ask")
    to_no = next(
        t for t in ask_step["transitions"] if t["targetStepId"] == "task_no")
    assert to_no["condition"]["variableCondition"] == (
        "task_ask_choice = 'n' AND route = 'transfer' OR "
        "task_ask_choice = 'n'")
    ask_var = ask_step["actions"][0]["humanAgentAction"][
        "informationCollectionAction"]["variables"][0]
    assert ask_var["enumType"]["values"] == ["y", "n"]


def test_repo_bpmn_examples_convert_and_validate_cleanly(
    tmp_path: Path,) -> None:
    examples_dir = Path(__file__).resolve().parent.parent / "examples" / (
        "bpmn-call-flows")
    out_dir = tmp_path / "examples_out"
    assert (main([
        "convert-bpmn",
        str(examples_dir),
        "--out",
        str(out_dir),
        "--project",
        "example-dev-project",
        "--lang",
        "both",
        "--tool-map",
        str(examples_dir / "tool_map.json"),
        "--inline-subflows",
    ]) == 0)
    assert main(["workflow", "validate", str(out_dir)]) == 0
    en_billing = json.loads(
        (out_dir / "billing_balance_inquiry_en.json").read_text("utf-8"))
    assert any(s["id"] == "task_pay_subflow__task_collections"
               for s in en_billing["steps"])
    assert any(s["type"] == "SYSTEM_ACTION" for s in en_billing["steps"])


def test_convert_bpmn_translates_js_string_and_numeric_conditions(
    tmp_path: Path,) -> None:
    xml_path = tmp_path / "str_conds.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_Str" name="String Cond Flow">
    <bpmn:startEvent id="start_1" />
    <bpmn:task id="task_ask" name="Collect Account" type="multi">
      <bpmn:stepQuestionEn><![CDATA[Ask account code and count.]]></bpmn:stepQuestionEn>
      <bpmn:stepSignalsEn><![CDATA[<p id='pro'>Pro</p><p id='std'>Standard</p>]]></bpmn:stepSignalsEn>
    </bpmn:task>
    <bpmn:exclusiveGateway id="gw_1" />
    <bpmn:task id="t_a" name="Path A" type="info">
      <bpmn:stepBodyEn><![CDATA[Handle path A.]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:task id="t_b" name="Path B" type="info">
      <bpmn:stepBodyEn><![CDATA[Handle path B.]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:task id="t_c" name="Path C" type="info">
      <bpmn:stepBodyEn><![CDATA[Handle path C.]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:endEvent id="end_1" />
    <bpmn:sequenceFlow id="f1" sourceRef="start_1" targetRef="task_ask" />
    <bpmn:sequenceFlow id="f2" sourceRef="task_ask" targetRef="gw_1" />
    <bpmn:sequenceFlow id="f3" sourceRef="gw_1" targetRef="t_a" condition="tw.local.plan.includes(%22Pro%22)%20%26%26%20tw.local.count%20%3E%3D%202" />
    <bpmn:sequenceFlow id="f4" sourceRef="gw_1" targetRef="t_b" condition="tw.local.code.startsWith(%22QC%22)%20%7C%7C%20tw.local.plan.indexOf(%22VIP%22)%20!%3D%20-1" />
    <bpmn:sequenceFlow id="f5" sourceRef="gw_1" targetRef="t_c" condition="tw.local.code.endsWith(%2201%22)" />
    <bpmn:sequenceFlow id="f6" sourceRef="gw_1" targetRef="end_1" condition="DEFAULT" />
    <bpmn:sequenceFlow id="f7" sourceRef="t_a" targetRef="end_1" />
    <bpmn:sequenceFlow id="f8" sourceRef="t_b" targetRef="end_1" />
    <bpmn:sequenceFlow id="f9" sourceRef="t_c" targetRef="end_1" />
  </bpmn:process>
</bpmn:definitions>""",
        encoding="utf-8",
    )
    wf, _ = convert_bpmn_file(xml_path, project_id="demo-proj")
    report = validate_workflow(wf)
    assert report.is_valid
    assert not report.errors
    ask_step = next(s for s in wf["steps"] if s["id"] == "task_ask")
    conds = {
        t["targetStepId"]: t.get("condition", {}).get("variableCondition")
        for t in ask_step["transitions"]
    }
    assert conds["t_a"] == "plan.contains('Pro') AND count >= 2"
    assert conds["t_b"] == "code.startsWith('QC') OR plan.contains('VIP')"
    assert conds["t_c"] == "code.endsWith('01')"


def test_convert_bpmn_best_practices_rules_1_to_5(tmp_path: Path) -> None:
    """Verifies tool modes, boolean normalization, enum descriptions,
    SYSTEM_ACTION fallback transitions, and undeclared variable tracking."""
    xml_path = tmp_path / "bp_flow.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL">
  <bpmn:process id="Process_BP" name="Best Practices Flow">
    <bpmn:startEvent id="start_1" />
    <bpmn:task id="task_open" name="Call Opening" type="function" />
    <bpmn:exclusiveGateway id="gw_open" />
    <bpmn:task id="task_api" name="Balance Lookup" type="function" />
    <bpmn:exclusiveGateway id="gw_api" />
    <bpmn:task id="task_reason" name="Ask Reason" type="multichoice">
      <bpmn:stepQuestionEn><![CDATA[<p>Why are you calling?</p>]]></bpmn:stepQuestionEn>
      <bpmn:stepSignalsEn><![CDATA[<p id='bill'>1. Billing</p><p id='tech'>2. Tech</p>]]></bpmn:stepSignalsEn>
    </bpmn:task>
    <bpmn:task id="task_xfer" name="Transfer Call" type="info">
      <bpmn:stepBodyEn><![CDATA[Transfer to specialist.]]></bpmn:stepBodyEn>
    </bpmn:task>
    <bpmn:endEvent id="end_1" />
    <bpmn:sequenceFlow id="f1" sourceRef="start_1" targetRef="task_open" />
    <bpmn:sequenceFlow id="f2" sourceRef="task_open" targetRef="gw_open" />
    <bpmn:sequenceFlow id="f3" sourceRef="gw_open" targetRef="task_api" name="validated" />
    <bpmn:sequenceFlow id="f4" sourceRef="gw_open" targetRef="task_xfer" name="not Validated" />
    <bpmn:sequenceFlow id="f5" sourceRef="task_api" targetRef="gw_api" />
    <bpmn:sequenceFlow id="f6" sourceRef="gw_api" targetRef="task_reason" condition="tw.local.seasonBegun" />
    <bpmn:sequenceFlow id="f7" sourceRef="gw_api" targetRef="task_xfer" condition="!tw.local.balanceOk" />
    <bpmn:sequenceFlow id="f8" sourceRef="task_reason" targetRef="end_1" />
    <bpmn:sequenceFlow id="f9" sourceRef="task_xfer" targetRef="end_1" />
  </bpmn:process>
</bpmn:definitions>""",
        encoding="utf-8",
    )
    tool_map = {
        "Balance Lookup": {
            "ces_tool": "projects/p/locations/us/apps/a/tools/get_balance",
            "output_variables": [{
                "name": "balanceOk",
                "type": "booleanType",
                "description": "Whether balance lookup succeeded.",
            }],
        }
    }
    wf, stats = convert_bpmn_file(xml_path, project_id="p", tool_map=tool_map)
    by_id = {s["id"]: s for s in wf["steps"]}

    # 1. Workflow-only SYSTEM_ACTION tool defaults to proactive=False, reactive=True
    tool_spec = by_id["task_api"]["actions"][0]["systemAction"]["cesToolSpec"]
    assert tool_spec["proactiveEnabled"] is False
    assert tool_spec["reactiveEnabled"] is True

    # 2. Bare boolean gateway labels and tw.local flags normalize to = true / = false
    open_conds = {
        t["targetStepId"]: t["condition"]["variableCondition"]
        for t in by_id["task_open"]["transitions"]
    }
    assert open_conds["task_api"] == "validated = true"
    assert open_conds["task_xfer"] == "validated = false"

    api_trs = by_id["task_api"]["transitions"]
    api_conds = {
        t["targetStepId"]: t.get("condition", {}).get("variableCondition")
        for t in api_trs
    }
    assert api_conds["task_reason"] == "seasonBegun = true"
    assert api_conds["task_xfer"] == "balanceOk = false"

    # 4. Branching SYSTEM_ACTION gets an unconditional fallback transition to end
    assert any("condition" not in t and t["targetStepId"] == "end"
               for t in api_trs)

    # 3. multichoice maps to INFORMATION_COLLECTION with Allowed values in description
    assert by_id["task_reason"]["type"] == "INFORMATION_COLLECTION"
    reason_var = by_id["task_reason"]["actions"][0]["humanAgentAction"][
        "informationCollectionAction"]["variables"][0]
    assert "Allowed values: bill, tech" in reason_var["description"]

    # 5. Undeclared transition variable (seasonBegun) is surfaced in stats & validator
    assert any("seasonBegun" in msg
               for msg in stats["undeclared_transition_variables"])
    assert not any("balanceOk" in msg
                   for msg in stats["undeclared_transition_variables"])

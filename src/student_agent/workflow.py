"""Multi-agent workflow: coordinator -> specialists -> policy -> verifier.

Chỉ dùng luật (không LLM). Mỗi specialist chỉ gọi tool thuộc miền của mình; kết luận
luôn dựa trên evidence, lời khách chỉ dùng để chọn hướng điều tra.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .fallback import insufficient_evidence_output
from .resilience import ResilientGateway
from .trace import TraceWriter

# Tool nào agent nào được gọi. Coordinator và verifier không gọi tool.
AGENT_TOOLS = {
    "order-agent": {"get_order", "get_order_items"},
    "payment-agent": {"get_payments"},
    "shipment-agent": {"get_shipment"},
    "refund-agent": {"get_refunds"},
    "policy-agent": {"get_policy"},
}

DELIVERY_CLAIM = re.compile(r"\b(late|arrived|promised date|never received|deliver)", re.I)


@dataclass
class Finding:
    """Kết luận nghiệp vụ, chưa đóng gói thành output."""

    issue: str
    status: str  # action_required | no_action | needs_investigation
    confidence: float
    cause: str
    policy_topic: str | None
    actions: list[str]
    parties: list[tuple[str, str | None]] = field(default_factory=list)
    # (reason_code, amount_brl, entity_id)
    refunds: list[tuple[str, float, str]] = field(default_factory=list)


class Investigation:
    """Trạng thái của một case: evidence đã nhận và trace giữa các agent."""

    def __init__(
        self, case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
    ) -> None:
        self.case_id = case["case_id"]
        # Cùng định dạng với timestamp trong evidence để so sánh chuỗi.
        self.received_at = case["received_at"].replace("T", " ").rstrip("Z")
        self.gateway = gateway
        self.trace = trace
        self.refs: list[str] = []
        self.conflicts: list[dict[str, Any]] = []
        self.entities: dict[str, list[str]] = {
            "order_ids": [], "item_ids": [], "seller_ids": [],
            "payment_references": [], "shipment_ids": [],
        }

    def assign(self, agent: str, task: str) -> None:
        self.trace.emit(case_id=self.case_id, event_type="task_assigned",
                        actor="coordinator", target=agent, decision_code=task)

    def handoff(self, agent: str, result: str) -> None:
        self.trace.emit(case_id=self.case_id, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=result)

    def add_entities(self, kind: str, values: list[str]) -> None:
        self.entities[kind] = list(dict.fromkeys(self.entities[kind] + values))[:20]

    async def fetch(self, agent: str, tool: str, **arguments: str) -> dict[str, Any]:
        """Gọi một tool, ghi nhận evidence_ref và trả về phần data."""
        if tool not in AGENT_TOOLS[agent]:
            raise ValueError(f"{agent} is not allowed to call {tool}")
        evidence = await self.gateway.call(tool, case_id=self.case_id, **arguments)
        ref = evidence["evidence_ref"]
        self.refs.append(ref)
        self.trace.emit(case_id=self.case_id, event_type="tool_result_consumed",
                        actor=agent, tool_name=tool, evidence_refs=[ref])
        return evidence["data"]


def money(value: float) -> float:
    return round(value + 0.0, 2)


def insufficient(cause: str) -> Finding:
    return Finding("insufficient_evidence", "needs_investigation", 0.4, cause, None,
                   ["ESCALATE_TO_MANUAL_REVIEW"], [("unknown", None)])


def unsupported(topic: str) -> Finding:
    return Finding("unsupported_claim", "no_action", 0.85, "CLAIM_CONTRADICTED_BY_EVIDENCE",
                   topic, ["EXPLAIN_FINDINGS_TO_CUSTOMER"])


# --- Specialist agents -------------------------------------------------------------------


async def get_items(inv: Investigation, order_id: str) -> list[dict[str, Any]]:
    inv.assign("order-agent", "LOOKUP_ITEMS")
    data = await inv.fetch("order-agent", "get_order_items", order_id=order_id)
    items = data.get("items", [])
    inv.add_entities("item_ids", [i["item_id"] for i in items])
    inv.add_entities("seller_ids", [i["seller_id"] for i in items])
    inv.handoff("order-agent", "ITEMS_LISTED" if items else "NO_ITEMS")
    return items


async def get_captures(inv: Investigation, order_id: str) -> list[dict[str, Any]]:
    inv.assign("payment-agent", "CHECK_PAYMENTS")
    data = await inv.fetch("payment-agent", "get_payments", order_id=order_id)
    captures = [p for p in data.get("payments", []) if p["status"] == "captured"]
    inv.add_entities("payment_references", [p["payment_reference"] for p in captures])
    inv.handoff("payment-agent", "CAPTURES_FOUND" if captures else "NO_CAPTURE")
    return captures


async def closed_order_agent(inv: Investigation, order: dict[str, Any]) -> Finding:
    """Đơn canceled / unavailable: xem refund trước, rồi tới tiền đã thu."""
    order_id = order["order_id"]
    unavailable = order["order_status"] == "unavailable"
    if unavailable:
        await get_items(inv, order_id)
    captures = await get_captures(inv, order_id)

    inv.assign("refund-agent", "CHECK_REFUNDS")
    refunds = (await inv.fetch("refund-agent", "get_refunds", order_id=order_id)).get("refunds", [])
    inv.handoff("refund-agent", "REFUND_FOUND" if refunds else "NO_REFUND")

    failed = [r for r in refunds if r["status"] == "failed"]
    if failed:
        return Finding(
            "refund_failed", "action_required", 0.95, "REFUND_FAILED_AT_PROVIDER", "refund_sla",
            ["REISSUE_REFUND"], [("payment_provider", None)],
            [("FAILED_REFUND_REISSUE", money(r["amount"]), r["refund_id"]) for r in failed],
        )
    pending = [r for r in refunds if r["status"] == "pending"]
    if pending:
        if all(inv.received_at <= r["expected_by"] for r in pending):
            return Finding("refund_pending", "no_action", 0.92, "REFUND_IN_PROCESS_WITHIN_SLA",
                           "refund_sla", ["INFORM_CUSTOMER_OF_REFUND_DATE"],
                           [("payment_provider", None)])
        return Finding("refund_pending", "needs_investigation", 0.6, "REFUND_PAST_SLA",
                       "refund_sla", ["ESCALATE_TO_MANUAL_REVIEW"], [("payment_provider", None)])

    paid = money(sum(p["payment_value"] for p in captures))
    if paid <= 0 or refunds:
        return insufficient("NO_OPEN_CHARGE_ON_CLOSED_ORDER")
    issue = "unavailable_order_paid" if unavailable else "canceled_order_paid"
    cause = f"{order['order_status'].upper()}_ORDER_NOT_REFUNDED"
    return Finding(issue, "action_required", 0.95, cause, "refund", ["ISSUE_FULL_REFUND"],
                   [("platform", None)], [("FULL_REFUND", paid, order_id)])


async def delivery_agent(inv: Investigation, order: dict[str, Any]) -> Finding:
    """Khiếu nại giao hàng: shipment là nguồn tin cậy cho ngày giao."""
    order_id = order["order_id"]
    inv.assign("shipment-agent", "CHECK_DELIVERY")
    shipment = await inv.fetch("shipment-agent", "get_shipment", order_id=order_id)
    if shipment.get("found") is False:
        inv.handoff("shipment-agent", "NO_SHIPMENT")
        return insufficient("SHIPMENT_NOT_FOUND")
    inv.add_entities("shipment_ids", [shipment["shipment_id"]])

    delivered = shipment.get("delivered_at")
    order_delivered = order.get("order_delivered_customer_date")
    if delivered and order_delivered and delivered != order_delivered:
        inv.assign("policy-agent", "RESOLVE_SOURCE_CONFLICT")
        await inv.fetch("policy-agent", "get_policy", topic="data_sources")
        inv.handoff("policy-agent", "SHIPMENT_AUTHORITATIVE")
        inv.conflicts.append({
            "field": "delivered_at",
            "sources": ["order", "shipment"],
            "selected_source": "shipment",
            "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE",
        })

    delivered = delivered or order_delivered
    if not delivered:
        inv.handoff("shipment-agent", "NOT_DELIVERED")
        return insufficient("DELIVERY_NOT_CONFIRMED")
    # Trễ hay không: so theo NGÀY (10 ký tự đầu của timestamp).
    if delivered[:10] <= order["order_estimated_delivery_date"][:10]:
        inv.handoff("shipment-agent", "DELIVERED_ON_TIME")
        return unsupported("late_delivery")
    inv.handoff("shipment-agent", "DELIVERED_LATE")

    items = await get_items(inv, order_id)
    handed = shipment.get("handed_to_carrier_at")
    if not items or not handed:
        return insufficient("HANDOVER_DATA_MISSING")
    freight = money(sum(i["freight_value"] for i in items))
    line = [("LATE_DELIVERY_FREIGHT_REFUND", freight, order_id)]
    confidence = 0.9 if inv.conflicts else 0.95
    # Lỗi của ai: so cả ngày VÀ giờ với shipping_limit_date muộn nhất.
    deadline = max(i["shipping_limit_date"] for i in items)
    if handed > deadline:
        sellers = list(dict.fromkeys(
            i["seller_id"] for i in items if handed > i["shipping_limit_date"]))
        return Finding("late_delivery_seller", "action_required", confidence,
                       "SELLER_LATE_HANDOVER", "late_delivery", ["REFUND_FREIGHT"],
                       [("seller", s) for s in sellers][:5], line)
    return Finding("late_delivery_logistics", "action_required", confidence,
                   "CARRIER_TRANSIT_DELAY", "late_delivery", ["REFUND_FREIGHT"],
                   [("logistics_provider", shipment.get("carrier_id"))], line)


async def payment_agent(inv: Investigation, order: dict[str, Any]) -> Finding:
    """Khiếu nại thanh toán: trùng capture, thu thừa, hay trả nhiều phần hợp lệ."""
    order_id = order["order_id"]
    captures = await get_captures(inv, order_id)
    if not captures:
        return insufficient("NO_CAPTURE_FOUND")

    seen: set[tuple[str, float]] = set()
    duplicates = []
    for p in captures:
        key = (p["authorization_id"], money(p["payment_value"]))
        if key in seen:
            duplicates.append(p)
        seen.add(key)

    items = await get_items(inv, order_id)
    expected = money(sum(i["price"] + i["freight_value"] for i in items))
    paid = money(sum(p["payment_value"] for p in captures))
    # Hai capture giống nhau chỉ là trùng khi tổng thu vượt giá trị đơn.
    if duplicates and (not items or paid > expected):
        return Finding(
            "duplicate_charge", "action_required", 0.95, "DUPLICATE_CAPTURE", "payments",
            ["REFUND_DUPLICATE_CAPTURE"], [("payment_provider", None)],
            [("DUPLICATE_CAPTURE_REFUND", money(p["payment_value"]), p["payment_reference"])
             for p in duplicates],
        )
    if not items:
        return insufficient("ORDER_TOTAL_UNKNOWN")
    if paid > expected:
        return Finding(
            "payment_mismatch", "action_required", 0.93, "CAPTURE_EXCEEDS_ORDER_TOTAL",
            "payments", ["REFUND_OVERCHARGE"], [("payment_provider", None)],
            [("OVERCHARGE_REFUND", money(paid - expected), captures[-1]["payment_reference"])],
        )
    if len(captures) > 1 and paid == expected:
        return Finding("valid_split_payment", "no_action", 0.93, "VALID_SPLIT_PAYMENT",
                       "payments", ["EXPLAIN_SPLIT_PAYMENT"])
    return unsupported("payments")


async def policy_agent(inv: Investigation, finding: Finding) -> None:
    if finding.policy_topic is None:
        return
    inv.assign("policy-agent", "LOOKUP_POLICY")
    await inv.fetch("policy-agent", "get_policy", topic=finding.policy_topic)
    inv.trace.emit(case_id=inv.case_id, event_type="policy_decided", actor="policy-agent",
                   decision_code=finding.cause, evidence_refs=[inv.refs[-1]])
    inv.handoff("policy-agent", "POLICY_APPLIED")


# --- Coordinator and verifier ------------------------------------------------------------


def build_output(inv: Investigation, finding: Finding) -> dict[str, Any]:
    lines = [{"reason_code": r, "amount_brl": a, "entity_id": e} for r, a, e in finding.refunds]
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": inv.case_id,
        "assessment": {
            "primary_issue": finding.issue,
            "case_status": finding.status,
            "confidence": finding.confidence,
        },
        "affected_entities": inv.entities,
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": finding.cause, "rank": 1}],
            "responsible_parties": [
                {"party_type": t, "party_id": i} for t, i in finding.parties
            ],
        },
        "evidence_refs": list(dict.fromkeys(inv.refs)),
        "data_conflicts": inv.conflicts,
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": money(sum(a for _, a, _ in finding.refunds)),
            "refund_lines": lines,
        },
        "resolution_actions": finding.actions,
    }


def verify(inv: Investigation, output: dict[str, Any]) -> str:
    """Kiểm chéo output, không gọi tool. Trả về "PASS" hoặc mã lỗi đầu tiên."""
    assessment = output["assessment"]
    resolution = output["financial_resolution"]
    refund = resolution["recommended_refund_brl"]
    if money(sum(x["amount_brl"] for x in resolution["refund_lines"])) != refund:
        return "REFUND_TOTAL_MISMATCH"
    if assessment["case_status"] != "action_required" and refund > 0:
        return "REFUND_WITHOUT_ACTION"
    if assessment["case_status"] == "action_required" and not output["resolution_actions"]:
        return "ACTION_MISSING"
    if not output["evidence_refs"] or set(output["evidence_refs"]) - set(inv.refs):
        return "EVIDENCE_NOT_FROM_THIS_CASE"
    sellers = set(output["affected_entities"]["seller_ids"])
    for party in output["root_cause_analysis"]["responsible_parties"]:
        if party["party_type"] == "seller" and party["party_id"] not in sellers:
            return "SELLER_NOT_IN_EVIDENCE"
    if assessment["primary_issue"] == "insufficient_evidence" and assessment["confidence"] > 0.5:
        return "OVERCONFIDENT"
    return "PASS"


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    inv = Investigation(case, gateway, trace)
    order_ids = case["referenced_order_ids"]
    claims_delivery = bool(DELIVERY_CLAIM.search(case["customer_message"]))

    if not order_ids:
        finding = insufficient("NO_ORDER_REFERENCE")
    else:
        inv.assign("order-agent", "LOOKUP_ORDER")
        order = await inv.fetch("order-agent", "get_order", order_id=order_ids[0])
        if order.get("found") is False:
            # found=false là bằng chứng của sự vắng mặt, vẫn được trích dẫn.
            inv.handoff("order-agent", "ORDER_NOT_FOUND")
            finding = insufficient("ORDER_NOT_FOUND")
        else:
            inv.add_entities("order_ids", [order["order_id"]])
            inv.handoff("order-agent", "ORDER_FOUND")
            # Coordinator chọn specialist: trạng thái đơn trước, lời khách sau.
            if order["order_status"] in ("canceled", "unavailable"):
                finding = await closed_order_agent(inv, order)
            elif claims_delivery:
                finding = await delivery_agent(inv, order)
            else:
                finding = await payment_agent(inv, order)

    await policy_agent(inv, finding)
    output = build_output(inv, finding)
    result = verify(inv, output) if inv.refs else "NO_EVIDENCE"
    if result != "PASS":
        # Không "sửa cho đẹp": hạ cấp kết luận, giữ evidence đã nhận.
        output = insufficient_evidence_output(inv.case_id, reason=result, evidence_refs=inv.refs)
    trace.emit(case_id=inv.case_id, event_type="verification_completed", actor="verifier",
               decision_code=result, evidence_refs=output["evidence_refs"][:20])
    return output

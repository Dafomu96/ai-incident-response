"""
graph/workflow.py — StateGraph con edges condicionales.
"""
from __future__ import annotations

import asyncio
import concurrent.futures

from langgraph.graph import StateGraph, END
from langgraph.types import Command, interrupt

from graph.action_ledger import get_ledger
from graph.checkpointer import get_checkpointer
from graph.state import IncidentState
from agents.monitor_triage import monitor_triage_node
from agents.data_collector import data_collector_node
from agents.diagnostic_reasoner import diagnostic_reasoner_node
from agents.remediation_planner import remediation_planner_node
from agents.postmortem_writer import postmortem_writer_node


# ── Edge condicionales ─────────────────────────────────────────────────────────

def route_after_triage(state: IncidentState) -> str:
    report = state.get("incident_report")
    if report is None:
        return "error"
    if report.escalate_to_full_graph:
        return "data_collector"
    return END


def route_after_diagnosis(state: IncidentState) -> str:
    diagnosis = state.get("diagnosis")
    attempts = state.get("diagnosis_attempts", 0)
    if diagnosis is None:
        return "error"
    if diagnosis.requires_more_data and attempts < 2:
        return "data_collector"
    return "remediation_planner"


def route_after_planning(state: IncidentState) -> str:
    plan = state.get("remediation_plan")
    if plan is None:
        return "error"
    if plan.requires_approval:
        return "hitl_node"
    return "execute_remediation"


# ── HITL: dos nodos para que el mensaje de Slack se envíe una sola vez ─────────
#
# LangGraph vuelve a ejecutar desde el principio el nodo que llamó a interrupt()
# cuando se reanuda. Por eso el envío a Slack (efecto secundario) va en un nodo
# y la pausa en otro: el checkpoint entre ambos garantiza que, al reanudar,
# solo se repite await_approval y el mensaje no se manda dos veces.

def hitl_node(state: IncidentState) -> dict:
    """Envía la petición de aprobación a Slack. No decide nada."""
    hitl_request = state.get("hitl_request")
    if not hitl_request:
        return {}

    async def _send():
        from tools.slack_hitl import send_hitl_request
        return await send_hitl_request(hitl_request)

    # Ejecutar envío a Slack de forma segura desde contexto sync o async
    try:
        try:
            asyncio.get_running_loop()
            running = True
        except RuntimeError:
            running = False
        if running:
            with concurrent.futures.ThreadPoolExecutor() as pool:
                pool.submit(asyncio.run, _send()).result()
        else:
            asyncio.run(_send())
    except Exception as e:
        print(f"[HITL] Error enviando a Slack: {e}")

    print(f"[HITL] Aprobación pedida en {hitl_request.slack_channel}: {hitl_request.action_ids}")
    return {}


def await_approval(state: IncidentState) -> dict:
    """
    Pausa el grafo hasta que llega una decisión humana.
    Se reanuda con: graph.invoke(Command(resume={"approved": bool, "approver": str}), config)
    Falla cerrado: sin decisión explícita no se aprueba nada.
    """
    hitl_request = state.get("hitl_request")
    if not hitl_request:
        return {"hitl_approved": False}

    decision = interrupt(
        {
            "type": "hitl_approval",
            "alert_id": hitl_request.alert_id,
            "action_ids": hitl_request.action_ids,
        }
    )
    if isinstance(decision, dict):
        approved = decision.get("approved") is True
        approver = decision.get("approver")
    else:
        approved = decision is True
        approver = None
    return {"hitl_approved": approved, "hitl_approver": approver}


def _execute_action(action) -> None:
    """
    Ejecución SIMULADA: solo registra el comando.
    Aquí iría la llamada real (kubernetes-client) cuando se conecte a un clúster.
    """
    print(f"[EXEC][SIMULATED] {action.command}")


def execute_remediation(state: IncidentState) -> dict:
    """
    Ejecuta el plan respetando política, aprobación e idempotencia:
    - BLOCKED: nunca se ejecuta.
    - LOW (según la política en código): se ejecuta sin aprobación.
    - HIGH: solo si hay aprobación explícita y la acción estaba en la petición aprobada.
    - Cada acción se reclama en el ledger antes de ejecutarse: un reintento o la
      reanudación desde un checkpoint no la repite.
    """
    plan = state.get("remediation_plan")
    if not plan:
        return {"resolved": True, "executed_actions": [], "skipped_actions": []}

    blocked = set(state.get("blocked_actions") or [])
    approved = state.get("hitl_approved") is True
    hitl_request = state.get("hitl_request")
    approved_ids = set(hitl_request.action_ids) if (approved and hitl_request) else set()
    actions = {a.action_id: a for a in plan.actions}
    ledger = get_ledger()

    executed: list[str] = []
    skipped: list[str] = []

    for action_id in plan.execution_order:
        action = actions.get(action_id)
        if action is None:
            continue
        if action_id in blocked:
            skipped.append(f"{action_id}: blocked by policy")
            continue
        if action_id in plan.auto_executable:
            pass
        elif action_id in plan.requires_approval and action_id in approved_ids:
            pass
        else:
            skipped.append(f"{action_id}: not approved")
            continue

        claimed, status = ledger.claim(plan.alert_id, action_id)
        if not claimed:
            reason = "already executed" if status == "done" else "interrupted earlier, needs manual check"
            skipped.append(f"{action_id}: {reason}")
            continue

        _execute_action(action)
        ledger.mark_done(plan.alert_id, action_id)
        executed.append(action_id)

    for item in skipped:
        print(f"[EXEC] SKIPPED {item}")

    return {"resolved": True, "executed_actions": executed, "skipped_actions": skipped}


def error_node(state: IncidentState) -> dict:
    return {"error": "Unrecoverable error in graph execution"}


# ── Build & compile ────────────────────────────────────────────────────────────

def build_graph() -> StateGraph:
    builder = StateGraph(IncidentState)

    builder.add_node("monitor_triage", monitor_triage_node)
    builder.add_node("data_collector", data_collector_node)
    builder.add_node("diagnostic_reasoner", diagnostic_reasoner_node)
    builder.add_node("remediation_planner", remediation_planner_node)
    builder.add_node("postmortem_writer", postmortem_writer_node)
    builder.add_node("hitl_node", hitl_node)
    builder.add_node("await_approval", await_approval)
    builder.add_node("execute_remediation", execute_remediation)
    builder.add_node("error", error_node)

    builder.set_entry_point("monitor_triage")

    builder.add_conditional_edges(
        "monitor_triage",
        route_after_triage,
        {"data_collector": "data_collector", END: END, "error": "error"},
    )
    builder.add_edge("data_collector", "diagnostic_reasoner")
    builder.add_conditional_edges(
        "diagnostic_reasoner",
        route_after_diagnosis,
        {
            "data_collector": "data_collector",
            "remediation_planner": "remediation_planner",
            "error": "error",
        },
    )
    builder.add_conditional_edges(
        "remediation_planner",
        route_after_planning,
        {
            "hitl_node": "hitl_node",
            "execute_remediation": "execute_remediation",
            "error": "error",
        },
    )
    builder.add_edge("hitl_node", "await_approval")
    builder.add_edge("await_approval", "execute_remediation")
    builder.add_edge("execute_remediation", "postmortem_writer")
    builder.add_edge("postmortem_writer", END)

    return builder


def compile_graph(checkpointer=None):
    builder = build_graph()
    cp = checkpointer or get_checkpointer()
    return builder.compile(checkpointer=cp)


# ── Helpers para pausar / reanudar ─────────────────────────────────────────────

def thread_config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


def is_waiting_for_approval(graph, thread_id: str) -> bool:
    """True si el grafo de ese incidente está pausado en await_approval."""
    snapshot = graph.get_state(thread_config(thread_id))
    return "await_approval" in (snapshot.next or ())


def resume_with_decision(graph, thread_id: str, approved: bool, approver: str | None = None) -> dict:
    """Reanuda un incidente pausado con la decisión humana y devuelve el estado final."""
    return graph.invoke(
        Command(resume={"approved": approved, "approver": approver}),
        thread_config(thread_id),
    )

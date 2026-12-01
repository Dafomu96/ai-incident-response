"""
api/main.py — FastAPI backend.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from typing import Any
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request
from fastapi.responses import JSONResponse

from schemas.incident import IncidentAlert
from graph.workflow import compile_graph, is_waiting_for_approval, resume_with_decision
from tools.slack_hitl import is_allowed_approver, update_hitl_message, verify_slack_signature

from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="AI Incident Response", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_incidents: dict[str, Any] = {}
_graph = compile_graph()
_executor = ThreadPoolExecutor(max_workers=4)


def _run_graph(alert: IncidentAlert) -> dict:
    """Ejecuta el grafo en un thread separado para no bloquear el event loop."""
    return _graph.invoke(
        {
            "alert": alert,
            "diagnosis_attempts": 0,
            "resolved": False,
            "messages": [],
        },
        config={"configurable": {"thread_id": alert.alert_id}},
    )


@app.post("/incident")
async def create_incident(alert: IncidentAlert):
    if alert.alert_id in _incidents:
        raise HTTPException(400, f"Incident {alert.alert_id} already exists")

    _incidents[alert.alert_id] = {
        "status": "running",
        "alert": alert,
        "started_at": datetime.utcnow(),
    }

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(_executor, _run_graph, alert)
        if is_waiting_for_approval(_graph, alert.alert_id):
            status = "pending_hitl"  # grafo pausado en await_approval
        elif result.get("resolved"):
            status = "resolved"
        else:
            status = "triaged"  # triage decidió no escalar
        _incidents[alert.alert_id].update({
            "status": status,
            "result": result,
            "finished_at": datetime.utcnow() if status != "pending_hitl" else None,
        })
        return {
            "alert_id": alert.alert_id,
            "status": _incidents[alert.alert_id]["status"],
            "severity": result["incident_report"].severity if result.get("incident_report") else None,
            "root_cause": result["diagnosis"].top_hypothesis.hypothesis if result.get("diagnosis") else None,
        }
    except Exception as e:
        _incidents[alert.alert_id]["status"] = "error"
        _incidents[alert.alert_id]["error"] = str(e)
        raise HTTPException(500, str(e))


@app.get("/incident/{alert_id}")
async def get_incident(alert_id: str):
    if alert_id not in _incidents:
        raise HTTPException(404, f"Incident {alert_id} not found")
    inc = _incidents[alert_id]
    result = inc.get("result", {})
    return {
        "alert_id": alert_id,
        "status": inc["status"],
        "severity": result["incident_report"].severity if result.get("incident_report") else None,
        "root_cause": result["diagnosis"].top_hypothesis.hypothesis if result.get("diagnosis") else None,
        "resolved": result.get("resolved", False),
    }


async def _resume_incident(alert_id: str, approved: bool, approver: str | None) -> None:
    """Reanuda el grafo pausado con la decisión humana, en un thread aparte."""
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            _executor, resume_with_decision, _graph, alert_id, approved, approver
        )
        _incidents[alert_id].update({
            "status": "resolved" if result.get("resolved") else "error",
            "result": result,
            "finished_at": datetime.utcnow(),
        })
    except Exception as e:
        _incidents[alert_id].update({"status": "error", "error": str(e)})


@app.post("/slack/actions")
async def slack_actions(request: Request):
    body = await request.body()

    # 1. La petición tiene que venir de Slack (firma HMAC con el signing secret).
    signing_secret = os.getenv("SLACK_SIGNING_SECRET", "")
    if signing_secret:
        if not verify_slack_signature(
            body,
            request.headers.get("X-Slack-Request-Timestamp"),
            request.headers.get("X-Slack-Signature"),
            signing_secret,
        ):
            raise HTTPException(401, "Invalid Slack signature")
    elif os.getenv("ENVIRONMENT", "development") == "production":
        raise HTTPException(503, "SLACK_SIGNING_SECRET is required in production")

    form = parse_qs(body.decode())
    payload = json.loads(form.get("payload", ["{}"])[0])

    actions = payload.get("actions", [])
    if not actions:
        return JSONResponse({"ok": True})

    action = actions[0]
    value = action.get("value", "")
    parts = value.split("|")
    if len(parts) != 2 or parts[0] not in ("approve", "reject"):
        return JSONResponse({"ok": True})

    decision, alert_id = parts
    approved = decision == "approve"

    # 2. Solo los aprobadores autorizados pueden decidir.
    user_id = payload.get("user", {}).get("id")
    if not is_allowed_approver(user_id):
        raise HTTPException(403, "User is not allowed to approve remediation actions")

    incident = _incidents.get(alert_id)
    if incident is None and is_waiting_for_approval(_graph, alert_id):
        # Reinicio de la API: el registro en memoria se perdió, pero el checkpoint
        # (SQLite en producción) sigue pausado esperando la decisión.
        incident = _incidents[alert_id] = {"status": "pending_hitl", "alert": None}
    if incident is None:
        return JSONResponse({"text": f"Unknown incident {alert_id}"})

    # 3. Una sola decisión por incidente: un doble clic no reanuda el grafo dos veces.
    if incident.get("hitl_decision") is not None:
        return JSONResponse({"text": f"Decision already recorded: {incident['hitl_decision']}"})

    incident["hitl_decision"] = decision
    incident["hitl_approved"] = approved
    incident["hitl_approver"] = user_id
    incident["status"] = "approved" if approved else "rejected"

    # 4. Si el grafo está pausado esperando, se reanuda con la decisión.
    if is_waiting_for_approval(_graph, alert_id):
        asyncio.create_task(_resume_incident(alert_id, approved, user_id))

    channel = payload.get("channel", {}).get("id", "")
    ts = payload.get("message", {}).get("ts", "")
    if channel and ts:
        asyncio.create_task(update_hitl_message(channel, ts, approved))

    action_text = "approved ✅" if approved else "rejected ❌"
    return JSONResponse({"text": f"Action {action_text}"})


@app.websocket("/ws/{incident_id}")
async def websocket_endpoint(websocket: WebSocket, incident_id: str):
    await websocket.accept()
    try:
        while True:
            if incident_id in _incidents:
                inc = _incidents[incident_id]
                await websocket.send_json({
                    "alert_id": incident_id,
                    "status": inc["status"],
                    "timestamp": datetime.utcnow().isoformat(),
                })
                if inc["status"] in ("resolved", "error", "rejected"):
                    break
            await asyncio.sleep(2)
    except WebSocketDisconnect:
        pass


@app.get("/health")
async def health():
    return {"status": "ok", "version": "0.1.0"}

"""Durable M7 LangGraph runs and the three milestone assistants."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
import uuid
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph

from assistant.data.database import Database, _now
from assistant.services.core import ConflictError, FileService, TaskService
from assistant.services.jobs import PersistentJobQueue, ProgressFeed
from assistant.services.knowledge import KnowledgeBase
from assistant.services.llm import FallbackExhausted, LLMGateway


_NAMESPACE = uuid.UUID("3fc1e7cb-15b1-4fcb-8c3d-c0baf0a944b3")
MAX_REVISIONS = 1
MAX_TRANSCRIPT = 200_000


class PermanentRunError(ValueError):
    pass


class RunCancelled(RuntimeError):
    pass


class RunState(TypedDict, total=False):
    run_id: str
    kind: str
    payload: dict[str, Any]
    result: dict[str, Any]
    critique: dict[str, Any]
    revision_count: int
    partial_errors: list[dict[str, str]]


class AgentRunService:
    def __init__(self, database: Database, queue: PersistentJobQueue, feed: ProgressFeed,
                 gateway: LLMGateway, tasks: TaskService, files: FileService,
                 knowledge: KnowledgeBase, workspaces: Mapping[str, str | Path]) -> None:
        self.database, self.queue, self.feed = database, queue, feed
        self.gateway, self.tasks, self.files, self.knowledge = gateway, tasks, files, knowledge
        self.workspaces = dict(workspaces)
        self.graphs = {kind: self._build_graph(kind) for kind in ("meeting", "presentation", "email")}

    def start(self, kind: str, payload: Mapping[str, Any], request_key: str, *, parent_run_id: str | None = None,
              dedupe_meeting: bool = True) -> dict[str, Any]:
        if kind not in self.graphs:
            raise PermanentRunError("run kind must be meeting, presentation, or email")
        if not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", request_key or ""):
            raise PermanentRunError("Idempotency-Key is required and must be 8 to 128 safe characters")
        clean = self._validate_input(kind, dict(payload))
        encoded = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        if kind == "meeting" and dedupe_meeting:
            transcript_hash = hashlib.sha256(_normalize_transcript(clean["transcript"]).encode()).hexdigest()
            with self.database.connect() as con:
                prior = con.execute("SELECT run_id FROM meeting_records WHERE transcript_hash=?", (transcript_hash,)).fetchone()
            if prior and prior["run_id"]:
                return self.get(prior["run_id"])
        run_id = str(uuid.uuid5(_NAMESPACE, f"run:{kind}:{request_key}"))
        job_id = str(uuid.uuid5(_NAMESPACE, f"job:{run_id}"))
        now = _now()
        with self.database.connect() as con:
            existing = con.execute("SELECT * FROM agent_runs WHERE id=?", (run_id,)).fetchone()
            if existing:
                if existing["input_hash"] != digest:
                    raise ConflictError("Idempotency-Key was already used for a different run input")
                return self._get(run_id, con=con)
            if parent_run_id and con.execute("SELECT 1 FROM agent_runs WHERE id=?", (parent_run_id,)).fetchone() is None:
                raise KeyError(parent_run_id)
            con.execute("INSERT INTO agent_runs(id,kind,request_key,input_hash,input_json,state_json,status,job_id,parent_run_id,created_at,updated_at) VALUES(?,?,?,?,?,'{}','queued',?,?,?,?)",
                        (run_id, kind, request_key, digest, encoded, job_id, parent_run_id, now, now))
            self._event_db(con, run_id, "run.queued", {"kind": kind})
        try:
            self.queue.enqueue("agent_run", {"run_id": run_id}, max_attempts=3, job_id=job_id)
        except Exception as exc:
            self._set_run(run_id, "failed", error=f"queue_error: {type(exc).__name__}", finished=True)
            raise
        self._publish(run_id, "run.queued", {"kind": kind})
        return self.get(run_id)

    def get(self, run_id: str) -> dict[str, Any]:
        run = self._get(run_id)
        if run["status"] == "retry_wait":
            try:
                job = self.queue.get(run["job_id"])
                if job["status"] == "dead":
                    self._set_run(run_id, "failed", error=job.get("error") or "retry_limit_exhausted", finished=True)
                    run = self._get(run_id)
            except KeyError:
                pass
        return run

    def list(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500 or offset < 0:
            raise ValueError("limit must be 1-500 and offset non-negative")
        with self.database.connect() as con:
            ids = con.execute("SELECT id FROM agent_runs ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
        return [self.get(row["id"]) for row in ids]

    def events(self, run_id: str, *, after: int = 0) -> list[dict[str, Any]]:
        self.get(run_id)
        with self.database.connect() as con:
            rows = con.execute("SELECT sequence,event_type,payload_json,created_at FROM agent_run_events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT 1000", (run_id, after)).fetchall()
        return [{"sequence": r["sequence"], "type": r["event_type"], "payload": json.loads(r["payload_json"]), "created_at": r["created_at"]} for r in rows]

    def resume(self, run_id: str, request_key: str) -> dict[str, Any]:
        run = self.get(run_id)
        if run["status"] not in {"retry_wait", "failed", "partial", "cancelled"}:
            raise ConflictError("only a failed, partial, cancelled, or retry-waiting run can resume")
        if run["status"] == "succeeded":
            raise ConflictError("a successful run cannot be resumed")
        if run["status"] == "cancelled":
            raise ConflictError("cancelled runs must be replayed to start again")
        try:
            old_job = self.queue.get(run["job_id"])
            if old_job["status"] in {"queued", "running"} and run["status"] != "partial":
                raise ConflictError("run already has a queued retry; wait for it to finish")
        except KeyError:
            pass
        if not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", request_key or ""):
            raise PermanentRunError("Idempotency-Key is required")
        job_id = str(uuid.uuid5(_NAMESPACE, f"resume:{run_id}:{request_key}"))
        with self.database.connect() as con:
            con.execute("UPDATE agent_runs SET status='queued',job_id=?,updated_at=?,finished_at=NULL WHERE id=?", (job_id, _now(), run_id))
            con.execute("UPDATE agent_run_steps SET status='failed',output_json=NULL WHERE run_id=? AND status='partial'", (run_id,))
            self._event_db(con, run_id, "run.resumed", {"job_id": job_id})
        self.queue.enqueue("agent_run", {"run_id": run_id}, max_attempts=3, job_id=job_id)
        self._publish(run_id, "run.resumed", {"job_id": job_id})
        return self.get(run_id)

    def cancel(self, run_id: str) -> dict[str, Any]:
        run = self.get(run_id)
        if run["status"] in {"succeeded", "partial", "failed", "cancelled"}:
            raise ConflictError("run is already finished")
        self.queue.cancel(run["job_id"])
        if run["status"] == "queued":
            self._set_run(run_id, "cancelled", finished=True)
        self._publish(run_id, "run.cancel_requested", {})
        return self.get(run_id)

    def replay(self, run_id: str, request_key: str, overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
        run = self.get(run_id)
        payload = dict(run["input"])
        if overrides:
            payload.update(overrides)
        replayed = self.start(run["kind"], payload, request_key, parent_run_id=run_id, dedupe_meeting=False)
        self._publish(replayed["id"], "run.replayed", {"parent_run_id": run_id})
        return self.get(replayed["id"])

    def branch(self, run_id: str, request_key: str, overrides: Mapping[str, Any]) -> dict[str, Any]:
        return self.replay(run_id, request_key, overrides)

    def compare(self, left_id: str, right_id: str) -> dict[str, Any]:
        left, right = self.get(left_id), self.get(right_id)
        if left["kind"] != right["kind"]:
            raise ValueError("runs must have the same kind to compare")
        return {"kind": left["kind"], "left": _comparison(left), "right": _comparison(right),
                "same_input": left["input_hash"] == right["input_hash"],
                "status_changed": left["status"] != right["status"]}

    def handle_job(self, job: dict[str, Any], report: Callable[[int, str | None], bool]) -> Mapping[str, Any]:
        run_id = job["payload"]["run_id"]
        run = self._get(run_id)
        self._set_run(run_id, "running", increment_attempt=True)
        self._publish(run_id, "run.started", {"attempt": job["attempts"]})
        try:
            state = asyncio.run(self.graphs[run["kind"]].ainvoke({"run_id": run_id, "kind": run["kind"],
                                                                   "payload": run["input"], "revision_count": 0,
                                                                   "partial_errors": []}))
            if not report(100, "Assistant run complete"):
                self._set_run(run_id, "cancelled", finished=True)
                self._publish(run_id, "run.cancelled", {})
                return {"cancelled": True}
            result = state["result"]
            status = "partial" if state.get("partial_errors") else "succeeded"
            self._set_run(run_id, status, state={"result": result, "partial_errors": state.get("partial_errors", [])}, result=result, finished=True)
            self._publish(run_id, f"run.{status}", {"result_keys": sorted(result), "partial_errors": state.get("partial_errors", [])})
            return {"run_id": run_id, "status": status}
        except RunCancelled:
            self._set_run(run_id, "cancelled", finished=True)
            self._publish(run_id, "run.cancelled", {})
            return {"run_id": run_id, "status": "cancelled"}
        except PermanentRunError as exc:
            self._set_run(run_id, "failed", error=f"permanent: {exc}", finished=True)
            self._publish(run_id, "run.failed", {"failure_class": "permanent", "message": str(exc)[:300]})
            return {"run_id": run_id, "status": "failed", "failure_class": "permanent"}
        except Exception as exc:
            final = job["attempts"] >= job["max_attempts"]
            self._set_run(run_id, "failed" if final else "retry_wait", error=f"temporary: {type(exc).__name__}: {str(exc)[:300]}", finished=final)
            self._publish(run_id, "run.failed" if final else "run.retrying", {"failure_class": "temporary", "attempt": job["attempts"], "message": str(exc)[:300]})
            raise

    def templates(self) -> list[dict[str, Any]]:
        with self.database.connect() as con:
            rows = con.execute("SELECT * FROM presentation_templates ORDER BY name").fetchall()
        return [{**dict(row), "style": json.loads(row["style_json"])} for row in rows]

    def save_template(self, template_id: str, name: str, style: Mapping[str, Any], parent_id: str | None = None,
                      version: int | None = None) -> dict[str, Any]:
        template_id = _slug(template_id, "template id")
        name = _plain(name, 100, "template name")
        clean = _style(dict(style))
        if len(json.dumps(clean)) > 8000:
            raise ValueError("template style is too large")
        if parent_id == template_id:
            raise ValueError("a presentation template cannot inherit from itself")
        with self.database.connect() as con:
            if parent_id and con.execute("SELECT 1 FROM presentation_templates WHERE id=?", (parent_id,)).fetchone() is None:
                raise KeyError(parent_id)
            if parent_id:
                cursor, seen = parent_id, {template_id}
                while cursor:
                    if cursor in seen:
                        raise ValueError("presentation template inheritance contains a cycle")
                    seen.add(cursor)
                    row = con.execute("SELECT parent_id FROM presentation_templates WHERE id=?", (cursor,)).fetchone()
                    cursor = row["parent_id"] if row else None
            existing = con.execute("SELECT version FROM presentation_templates WHERE id=?", (template_id,)).fetchone()
            if existing:
                if version is not None and int(existing["version"]) != version:
                    raise ConflictError("presentation template version changed")
                new_version = int(existing["version"]) + 1
                con.execute("UPDATE presentation_templates SET name=?,parent_id=?,style_json=?,version=?,updated_at=? WHERE id=?",
                            (name, parent_id, json.dumps(clean), new_version, _now(), template_id))
            else:
                if version not in (None, 0):
                    raise ConflictError("new presentation template starts at version 1")
                new_version = 1
                con.execute("INSERT INTO presentation_templates(id,name,parent_id,version,style_json,updated_at) VALUES(?,?,?,?,?,?)",
                            (template_id, name, parent_id, new_version, json.dumps(clean), _now()))
        return self.get_template(template_id)

    def get_template(self, template_id: str | None) -> dict[str, Any]:
        if not template_id:
            return {"id": "default", "name": "Default", "version": 1, "style": {}}
        with self.database.connect() as con:
            row = con.execute("SELECT * FROM presentation_templates WHERE id=?", (template_id,)).fetchone()
            if not row:
                raise KeyError(template_id)
            chain = [dict(row)]
            cursor = row["parent_id"]
            while cursor:
                parent = con.execute("SELECT * FROM presentation_templates WHERE id=?", (cursor,)).fetchone()
                if not parent or len(chain) >= 8:
                    raise ValueError("template chain is invalid or exceeds 8 levels")
                chain.append(dict(parent))
                cursor = parent["parent_id"]
        style: dict[str, Any] = {}
        for item in reversed(chain):
            style.update(json.loads(item["style_json"]))
        head = chain[0]
        return {"id": head["id"], "name": head["name"], "version": head["version"],
                "chain": [item["id"] for item in reversed(chain)], "style": style}

    def brand_rules(self) -> dict[str, Any]:
        with self.database.connect() as con:
            row = con.execute("SELECT rules_json,version,updated_at FROM presentation_brand_rules WHERE singleton_id=1").fetchone()
        return {"rules": json.loads(row["rules_json"]), "version": row["version"], "updated_at": row["updated_at"]}

    def set_brand_rules(self, rules: Mapping[str, Any], expected_version: int | None = None) -> dict[str, Any]:
        clean = _brand_rules(dict(rules))
        if len(json.dumps(clean)) > 8000:
            raise ValueError("brand rules are too large")
        with self.database.connect() as con:
            row = con.execute("SELECT version FROM presentation_brand_rules WHERE singleton_id=1").fetchone()
            if expected_version is not None and row["version"] != expected_version:
                raise ConflictError("brand rules version changed")
            con.execute("UPDATE presentation_brand_rules SET rules_json=?,version=version+1,updated_at=? WHERE singleton_id=1", (json.dumps(clean), _now()))
        return self.brand_rules()

    def commitments(self, meeting_id: str | None = None) -> list[dict[str, Any]]:
        with self.database.connect() as con:
            if meeting_id:
                rows = con.execute("SELECT * FROM meeting_commitments WHERE meeting_id=? ORDER BY created_at", (meeting_id,)).fetchall()
            else:
                rows = con.execute("SELECT * FROM meeting_commitments ORDER BY created_at DESC LIMIT 500").fetchall()
        return [dict(row) for row in rows]

    def meetings(self, limit: int = 100) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        with self.database.connect() as con:
            rows = con.execute("SELECT id,transcript_hash,run_id,title,summary,participants_json,topics_json,created_at FROM meeting_records ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(row), "participants": json.loads(row["participants_json"]), "topics": json.loads(row["topics_json"])} for row in rows]

    def close_commitment(self, commitment_id: str) -> dict[str, Any]:
        with self.database.connect() as con:
            row = con.execute("SELECT task_id,status FROM meeting_commitments WHERE id=?", (commitment_id,)).fetchone()
        if not row:
            raise KeyError(commitment_id)
        task = self.tasks.get(row["task_id"])
        if task["data"]["status"] != "done":
            self.tasks.update(task["id"], {"status": "done"}, expected_version=task["version"])
        with self.database.connect() as con:
            con.execute("UPDATE meeting_commitments SET status='completed' WHERE id=?", (commitment_id,))
            return dict(con.execute("SELECT * FROM meeting_commitments WHERE id=?", (commitment_id,)).fetchone())

    def email_drafts(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.database.connect() as con:
            rows = con.execute("SELECT id,run_id,recipient,subject,body,risk_notes_json,created_at FROM agent_email_drafts ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(row), "risk_notes": json.loads(row["risk_notes_json"]), "sent": False} for row in rows]

    # ---- LangGraph orchestration nodes ----

    def _build_graph(self, kind: str):
        graph = StateGraph(RunState)
        if kind == "meeting":
            graph.add_node("parallel_analysis", self._meeting_parallel)
            graph.add_node("critique", self._critique)
            graph.add_node("revise", self._revise)
            graph.add_node("persist", self._persist_meeting_node)
            graph.set_entry_point("parallel_analysis")
            graph.add_edge("parallel_analysis", "critique")
            graph.add_conditional_edges("critique", self._review_route, {"revise": "revise", "persist": "persist"})
            graph.add_edge("revise", "persist")
            graph.add_edge("persist", END)
        elif kind == "presentation":
            graph.add_node("parallel_outline", self._presentation_parallel)
            graph.add_node("critique", self._critique)
            graph.add_node("revise", self._revise)
            graph.add_node("render", self._render_presentation)
            graph.set_entry_point("parallel_outline")
            graph.add_edge("parallel_outline", "critique")
            graph.add_conditional_edges("critique", self._review_route, {"revise": "revise", "persist": "render"})
            graph.add_edge("revise", "render")
            graph.add_edge("render", END)
        else:
            graph.add_node("parallel_draft", self._email_parallel)
            graph.add_node("critique", self._critique)
            graph.add_node("revise", self._revise)
            graph.add_node("persist", self._persist_email)
            graph.set_entry_point("parallel_draft")
            graph.add_edge("parallel_draft", "critique")
            graph.add_conditional_edges("critique", self._review_route, {"revise": "revise", "persist": "persist"})
            graph.add_edge("revise", "persist")
            graph.add_edge("persist", END)
        return graph.compile()

    def _review_route(self, state: RunState) -> str:
        return "revise" if not state.get("critique", {}).get("approved", True) and state.get("revision_count", 0) < MAX_REVISIONS else "persist"

    async def _meeting_parallel(self, state: RunState) -> RunState:
        run_id, payload = state["run_id"], state["payload"]
        analysis_task = self._step(run_id, "meeting_analysis", payload,
            lambda: self._json_call("meeting", "Return JSON with summary, participants (name and statements), topics, and commitments (description, owner, due_at, statement, confidence). Preserve speaker attribution. Never invent dates or owners.", payload["transcript"]))
        trend_task = self._step(run_id, "meeting_trends", {"title": payload.get("title", ""), "transcript_hash": _transcript_hash(payload["transcript"])},
                                lambda: asyncio.to_thread(self._meeting_trends, payload["transcript"]))
        analysis, trends = await asyncio.gather(analysis_task, trend_task, return_exceptions=True)
        errors = list(state.get("partial_errors", []))
        if isinstance(analysis, BaseException):
            raise _classify(analysis)
        if isinstance(trends, BaseException):
            errors.append({"step": "meeting_trends", "failure_class": "optional", "message": str(trends)[:250]})
            trends = {"related_meetings": [], "recurring_topics": []}
            self._step_failure(run_id, "meeting_trends", trends, trends)
        checked = _validate_meeting(analysis)
        return {**state, "result": {"analysis": checked, "trends": trends}, "partial_errors": errors}

    async def _presentation_parallel(self, state: RunState) -> RunState:
        payload, run_id = state["payload"], state["run_id"]
        outline_task = self._step(run_id, "presentation_outline", payload,
            lambda: self._json_call("presentation", "Return JSON: {title,slides:[{title,bullets:[...],notes,chart:{labels:[...],values:[...] } or null}]}. Create 3-8 useful slides with factual content grounded in the supplied source. Do not invent numeric data; use chart null when no numeric data is supplied.",
                                  f"Topic: {payload['topic']}\nSource material:\n{payload.get('content','')[:30000]}"))
        research_task = self._step(run_id, "presentation_research", {"topic": payload["topic"]},
                                   lambda: asyncio.to_thread(self.knowledge.search, payload["topic"], limit=4))
        outline, research = await asyncio.gather(outline_task, research_task, return_exceptions=True)
        errors = list(state.get("partial_errors", []))
        if isinstance(outline, BaseException):
            raise _classify(outline)
        if isinstance(research, BaseException):
            errors.append({"step": "presentation_research", "failure_class": "optional", "message": str(research)[:250]})
            research = []
        clean_outline = _validate_slides(outline)
        if research:
            research_bullets = [f"{item['title']} — {item['content'][:450]}" for item in research[:6]]
            clean_outline["slides"].append({"title": "Relevant local material", "bullets": research_bullets,
                "notes": "Retrieved excerpts from the local knowledge base; verify before presenting.", "chart": None})
        result = {"outline": clean_outline, "research": research}
        return {**state, "result": result, "partial_errors": errors}

    async def _email_parallel(self, state: RunState) -> RunState:
        payload, run_id = state["payload"], state["run_id"]
        house_style = self.brand_rules()["rules"].get("email_style", "")
        draft_task = self._step(run_id, "email_draft", payload,
            lambda: self._json_call("email", "Return JSON with subject and body for a reply draft. Do not send it. Do not invent facts or commitments. " +
                ("Follow this user-configured house style: " + house_style if house_style else "Use a clear, natural style."),
                f"Recipient: {payload.get('recipient','')}\nPurpose: {payload['purpose']}\nMessage/context supplied by user:\n{payload['message']}"))
        risk_task = self._step(run_id, "email_risk_scan", {"message": payload["message"]},
                               lambda: asyncio.to_thread(_email_risk_notes, payload["message"]))
        draft, risk = await asyncio.gather(draft_task, risk_task, return_exceptions=True)
        errors = list(state.get("partial_errors", []))
        if isinstance(draft, BaseException):
            raise _classify(draft)
        if isinstance(risk, BaseException):
            errors.append({"step": "email_risk_scan", "failure_class": "optional", "message": str(risk)[:250]})
            risk = []
        draft = _validate_email(draft)
        return {**state, "result": {"draft": draft, "risk_notes": risk, "sent": False}, "partial_errors": errors}

    async def _critique(self, state: RunState) -> RunState:
        existing = await self._load_step(state["run_id"], "self_critique")
        if existing is not None:
            critique = existing
        else:
            try:
                critique = await self._step(state["run_id"], "self_critique", state["result"],
                    lambda: self._json_call(state["kind"], "Return JSON {approved:boolean,critique:string}. Check fidelity to supplied evidence, omissions, consistency, and whether output is safe to show. Ask for revision only for a concrete material defect.", json.dumps(state["result"], ensure_ascii=False)))
                if not isinstance(critique, dict) or not isinstance(critique.get("approved"), bool):
                    raise PermanentRunError("self-critique response must contain approved:boolean")
            except Exception as exc:
                critique = {"approved": True, "critique": "Review unavailable; output kept without revision."}
                errors = list(state.get("partial_errors", [])) + [{"step": "self_critique", "failure_class": "optional", "message": str(exc)[:250]}]
                self._step_failure(state["run_id"], "self_critique", {}, critique)
                return {**state, "critique": critique, "partial_errors": errors}
        return {**state, "critique": critique}

    async def _revise(self, state: RunState) -> RunState:
        if state.get("revision_count", 0) >= MAX_REVISIONS:
            return state
        revised = await self._step(state["run_id"], "revision_1", {"result": state["result"], "critique": state["critique"]},
            lambda: self._json_call(state["kind"], "Revise the JSON output once using the critique and the original source evidence. Return only the revised JSON object.",
                json.dumps({"source": state["payload"], "output": state["result"], "critique": state["critique"]}, ensure_ascii=False)))
        if state["kind"] == "meeting":
            revised = {"analysis": _validate_meeting(revised), "trends": state["result"].get("trends", {})}
        elif state["kind"] == "presentation":
            revised = {"outline": _validate_slides(revised), "research": state["result"].get("research", [])}
        else:
            revised = {"draft": _validate_email(revised), "risk_notes": state["result"].get("risk_notes", []), "sent": False}
        return {**state, "result": revised, "revision_count": 1}

    async def _persist_meeting_node(self, state: RunState) -> RunState:
        result = await self._step(state["run_id"], "persist_meeting", state["result"],
                                  lambda: asyncio.to_thread(self._persist_meeting, state["run_id"], state["payload"], state["result"]["analysis"]))
        return {**state, "result": {**state["result"], "meeting": result}}

    async def _render_presentation(self, state: RunState) -> RunState:
        result = await self._step(state["run_id"], "render_presentation", state["result"],
                                  lambda: asyncio.to_thread(self._render_deck, state["run_id"], state["payload"], state["result"]))
        return {**state, "result": {**state["result"], "artifact": result}}

    async def _persist_email(self, state: RunState) -> RunState:
        result = await self._step(state["run_id"], "persist_email_draft", state["result"],
                                  lambda: asyncio.to_thread(self._persist_draft, state["run_id"], state["payload"], state["result"]))
        return {**state, "result": {**state["result"], "draft_record": result, "sent": False}}

    async def _json_call(self, assistant: str, instruction: str, source: str) -> dict[str, Any]:
        request_id = str(uuid.uuid5(_NAMESPACE, hashlib.sha256((assistant + instruction + source).encode()).hexdigest()))
        response = await self.gateway.complete([{"role": "system", "content": instruction}, {"role": "user", "content": source}],
                                               assistant=f"m7_{assistant}", request_id=request_id)
        text = response["text"].strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PermanentRunError("assistant returned invalid JSON") from exc
        if not isinstance(value, dict):
            raise PermanentRunError("assistant output must be a JSON object")
        return value

    async def _step(self, run_id: str, name: str, input_data: Mapping[str, Any], operation: Callable[[], Any]) -> Any:
        with self.database.connect() as con:
            row = con.execute("SELECT job_id FROM agent_runs WHERE id=?", (run_id,)).fetchone()
        if row is not None and self.queue.is_cancelled(row["job_id"]):
            raise RunCancelled("run cancellation was requested")
        cached = await self._load_step(run_id, name)
        if cached is not None:
            return cached
        self._step_start(run_id, name, input_data)
        try:
            output = operation()
            if hasattr(output, "__await__"):
                output = await output
            encoded = json.dumps(output, ensure_ascii=False, default=str)
            if len(encoded) > 2_000_000:
                raise PermanentRunError(f"step {name} output exceeds storage limit")
            self._step_finish(run_id, name, output, "succeeded")
            return output
        except Exception as exc:
            self._step_failure(run_id, name, {"input": input_data}, None, error=str(exc), error_class="permanent" if isinstance(exc, PermanentRunError) else "temporary")
            raise

    async def _load_step(self, run_id: str, name: str) -> Any | None:
        with self.database.connect() as con:
            row = con.execute("SELECT status,output_json FROM agent_run_steps WHERE run_id=? AND name=?", (run_id, name)).fetchone()
        return json.loads(row["output_json"]) if row and row["status"] in {"succeeded", "partial"} and row["output_json"] else None

    def _step_start(self, run_id: str, name: str, input_data: Mapping[str, Any]) -> None:
        now = _now()
        with self.database.connect() as con:
            con.execute("INSERT INTO agent_run_steps(id,run_id,name,status,attempts,input_json,started_at) VALUES(?,?,?,'running',1,?,?) ON CONFLICT(run_id,name) DO UPDATE SET status='running',attempts=agent_run_steps.attempts+1,input_json=excluded.input_json,error_class=NULL,error=NULL,started_at=excluded.started_at,finished_at=NULL",
                        (str(uuid.uuid5(_NAMESPACE, f"{run_id}:{name}")), run_id, name, json.dumps(dict(input_data), ensure_ascii=False, default=str)[:2_000_000], now))
        self._publish(run_id, "run.step.started", {"step": name})

    def _step_finish(self, run_id: str, name: str, output: Any, status: str) -> None:
        now = _now()
        with self.database.connect() as con:
            con.execute("UPDATE agent_run_steps SET status=?,output_json=?,error=NULL,error_class=NULL,finished_at=? WHERE run_id=? AND name=?",
                        (status, json.dumps(output, ensure_ascii=False, default=str), now, run_id, name))
        self._publish(run_id, "run.step.completed", {"step": name, "status": status})

    def _step_failure(self, run_id: str, name: str, input_data: Mapping[str, Any], output: Any,
                      *, error: str = "optional step failed", error_class: str = "optional") -> None:
        now = _now()
        status = "failed" if error_class == "permanent" else "partial"
        with self.database.connect() as con:
            con.execute("INSERT INTO agent_run_steps(id,run_id,name,status,attempts,input_json,output_json,error_class,error,started_at,finished_at) VALUES(?,?,?,?,1,?,?,?,?,?,?) ON CONFLICT(run_id,name) DO UPDATE SET status=excluded.status,input_json=excluded.input_json,output_json=excluded.output_json,error_class=excluded.error_class,error=excluded.error,finished_at=excluded.finished_at",
                        (str(uuid.uuid5(_NAMESPACE, f"{run_id}:{name}")), run_id, name, status, json.dumps(dict(input_data), default=str)[:2_000_000], json.dumps(output, ensure_ascii=False, default=str) if output is not None else None, error_class, error[:1000], now, now))
        self._publish(run_id, "run.step.partial" if status == "partial" else "run.step.failed", {"step": name, "failure_class": error_class})

    def _meeting_trends(self, transcript: str) -> dict[str, Any]:
        current_topics = set(_tokens(transcript))
        with self.database.connect() as con:
            rows = con.execute("SELECT id,title,topics_json,participants_json FROM meeting_records ORDER BY created_at DESC LIMIT 50").fetchall()
        scores = []
        topic_counts: Counter[str] = Counter()
        for row in rows:
            topics = json.loads(row["topics_json"])
            overlap = [topic for topic in topics if set(_tokens(topic)) & current_topics]
            for topic in topics:
                topic_counts[topic] += 1
            if overlap:
                scores.append({"meeting_id": row["id"], "title": row["title"], "shared_topics": overlap})
        with self.database.connect() as con:
            owner_rows = con.execute("SELECT owner,count(*) AS commitments,sum(CASE WHEN status='open' THEN 1 ELSE 0 END) AS open FROM meeting_commitments GROUP BY owner ORDER BY commitments DESC,owner LIMIT 10").fetchall()
            commitment_counts = con.execute("SELECT status,count(*) AS total FROM meeting_commitments GROUP BY status").fetchall()
        return {"related_meetings": scores[:10], "recurring_topics": [topic for topic, count in topic_counts.most_common(10) if count >= 2],
                "owner_activity": [dict(row) for row in owner_rows],
                "commitment_status_counts": {row["status"]: row["total"] for row in commitment_counts}}

    def _persist_meeting(self, run_id: str, payload: Mapping[str, Any], analysis: Mapping[str, Any]) -> dict[str, Any]:
        normalized = _normalize_transcript(payload["transcript"])
        digest = hashlib.sha256(normalized.encode()).hexdigest()
        meeting_id = str(uuid.uuid5(_NAMESPACE, f"meeting:{digest}"))
        with self.database.connect() as con:
            existed = con.execute("SELECT 1 FROM meeting_records WHERE transcript_hash=?", (digest,)).fetchone() is not None
            con.execute("INSERT OR IGNORE INTO meeting_records(id,transcript_hash,run_id,title,transcript,summary,participants_json,topics_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (meeting_id, digest, run_id, payload.get("title") or "Meeting", payload["transcript"], analysis["summary"],
                         json.dumps(analysis["participants"], ensure_ascii=False), json.dumps(analysis["topics"], ensure_ascii=False), _now()))
        commitments = []
        for commitment in analysis["commitments"]:
            stable_text = " ".join((commitment["owner"] + " " + commitment["description"]).casefold().split())
            commitment_id = str(uuid.uuid5(_NAMESPACE, f"commitment:{digest}:{stable_text}"))
            task_id = str(uuid.uuid5(_NAMESPACE, f"meeting-task:{digest}:{stable_text}"))
            try:
                task = self.tasks.create({"title": commitment["description"][:240],
                                          "description": f"Meeting: {payload.get('title') or 'Meeting'}\nOwner: {commitment['owner']}\nStatement: {commitment['statement']}",
                                          "status": "open", "due_at": commitment.get("due_at"), "tags": ["meeting-commitment"]}, record_id=task_id)
            except ConflictError:
                task = self.tasks.get(task_id)
            with self.database.connect() as con:
                con.execute("INSERT OR IGNORE INTO meeting_commitments(id,meeting_id,task_id,owner,description,due_at,source_statement,confidence,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (commitment_id, meeting_id, task_id, commitment["owner"], commitment["description"], commitment.get("due_at"),
                             commitment["statement"], commitment["confidence"], "completed" if task["data"]["status"] == "done" else "open", _now()))
                commitment_status = con.execute("SELECT status FROM meeting_commitments WHERE id=?", (commitment_id,)).fetchone()["status"]
            commitments.append({"id": commitment_id, "task_id": task_id, "owner": commitment["owner"], "description": commitment["description"], "due_at": commitment.get("due_at"), "status": commitment_status})
        return {"id": meeting_id, "transcript_hash": digest, "commitments": commitments,
                "created_tasks": len(commitments), "deduplicated": existed}

    def _render_deck(self, run_id: str, payload: Mapping[str, Any], result: Mapping[str, Any]) -> dict[str, Any]:
        template = self.get_template(payload.get("template_id"))
        brand = self.brand_rules()["rules"]
        style = {**template["style"], **{key: value for key, value in brand.items() if key in {"background", "foreground", "accent", "font_family", "logo_text"}}}
        slides = result["outline"]["slides"]
        document = _presentation_html(result["outline"]["title"], slides, style, template["name"])
        workspace = payload["workspace"]
        relative = f"assistant-artifacts/presentation-{run_id}.html"
        try:
            existing = self.files.read(workspace, relative)
            if existing["content"] == document:
                saved = {"path": relative, "size": existing["size"]}
            else:
                saved = self.files.write(workspace, relative, document, if_match=existing["etag"])
        except FileNotFoundError:
            saved = self.files.write(workspace, relative, document, if_match="*")
        return {"workspace": workspace, "path": saved["path"], "bytes": saved["size"], "self_contained": True,
                "template_chain": template.get("chain", [template["id"]])}

    def _persist_draft(self, run_id: str, payload: Mapping[str, Any], result: Mapping[str, Any]) -> dict[str, Any]:
        draft = result["draft"]
        with self.database.connect() as con:
            con.execute("INSERT OR IGNORE INTO agent_email_drafts(id,run_id,recipient,subject,body,risk_notes_json,created_at) VALUES(?,?,?,?,?,?,?)",
                        (str(uuid.uuid5(_NAMESPACE, f"email:{run_id}")), run_id, payload.get("recipient", ""), draft["subject"], draft["body"],
                         json.dumps(result.get("risk_notes", []), ensure_ascii=False), _now()))
        return {"id": str(uuid.uuid5(_NAMESPACE, f"email:{run_id}")), "subject": draft["subject"], "sent": False}

    def _get(self, run_id: str, con=None) -> dict[str, Any]:
        if con is None:
            with self.database.connect() as db:
                return self._get(run_id, db)
        row = con.execute("SELECT * FROM agent_runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise KeyError(run_id)
        steps = con.execute("SELECT id,name,status,attempts,output_json,error_class,error,started_at,finished_at FROM agent_run_steps WHERE run_id=? ORDER BY started_at,name", (run_id,)).fetchall()
        result = dict(row)
        result["input"] = json.loads(result.pop("input_json"))
        result["state"] = json.loads(result.pop("state_json") or "{}")
        raw = result.pop("result_json")
        result["result"] = json.loads(raw) if raw else None
        result["steps"] = [{**dict(step), "output": json.loads(step["output_json"]) if step["output_json"] else None} for step in steps]
        return result

    def _set_run(self, run_id: str, status: str, *, state: Mapping[str, Any] | None = None,
                 result: Mapping[str, Any] | None = None, error: str | None = None,
                 increment_attempt: bool = False, finished: bool = False) -> None:
        with self.database.connect() as con:
            con.execute("UPDATE agent_runs SET status=?,state_json=coalesce(?,state_json),result_json=coalesce(?,result_json),attempts=attempts+?,updated_at=?,finished_at=? WHERE id=?",
                        (status, json.dumps(dict(state), ensure_ascii=False, default=str) if state is not None else None,
                         json.dumps(dict(result), ensure_ascii=False, default=str) if result is not None else None,
                         int(increment_attempt), _now(), _now() if finished else None, run_id))
            if error:
                self._event_db(con, run_id, "run.error", {"message": error[:1000]})

    def _event_db(self, con, run_id: str, event_type: str, payload: Mapping[str, Any]) -> None:
        con.execute("INSERT INTO agent_run_events(run_id,event_type,payload_json,created_at) VALUES(?,?,?,?)",
                    (run_id, event_type, json.dumps(dict(payload), ensure_ascii=False, default=str), _now()))

    def _publish(self, run_id: str, event_type: str, payload: Mapping[str, Any]) -> None:
        with self.database.connect() as con:
            self._event_db(con, run_id, event_type, payload)
        self.feed.publish({"type": event_type, "run_id": run_id, **dict(payload)})

    @staticmethod
    def _validate_input(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        if kind == "meeting":
            transcript = _plain(payload.get("transcript"), MAX_TRANSCRIPT, "transcript")
            return {"transcript": transcript, "title": _plain(payload.get("title", "Meeting"), 240, "title")}
        if kind == "presentation":
            topic = _plain(payload.get("topic"), 1000, "topic")
            workspace = _slug(payload.get("workspace"), "workspace")
            content = payload.get("content", "")
            if not isinstance(content, str) or len(content) > 80_000:
                raise PermanentRunError("presentation content must be text of at most 80000 characters")
            template_id = payload.get("template_id")
            if template_id is not None:
                template_id = _slug(template_id, "template id")
            return {"topic": topic, "workspace": workspace, "content": content, "template_id": template_id}
        recipient = _plain(payload.get("recipient", ""), 320, "recipient", empty=True)
        purpose = _plain(payload.get("purpose"), 1000, "purpose")
        message = _plain(payload.get("message"), 80_000, "message")
        return {"recipient": recipient, "purpose": purpose, "message": message}


def _classify(exc: BaseException) -> Exception:
    if isinstance(exc, PermanentRunError):
        return exc
    if isinstance(exc, FallbackExhausted):
        classes = {item.get("failure_class") for item in exc.attempts}
        if classes and classes <= {"invalid_response", "credentials"}:
            return PermanentRunError(f"provider failed permanently ({','.join(sorted(classes))})")
    return exc if isinstance(exc, Exception) else RuntimeError(str(exc))


def _validate_meeting(value: Mapping[str, Any]) -> dict[str, Any]:
    summary = _plain(value.get("summary"), 8000, "summary")
    participants = value.get("participants", [])
    topics = value.get("topics", [])
    commitments = value.get("commitments", [])
    if not isinstance(participants, list) or not isinstance(topics, list) or not isinstance(commitments, list):
        raise PermanentRunError("meeting output requires participants, topics, and commitments lists")
    people = []
    for item in participants[:100]:
        if isinstance(item, str):
            people.append({"name": _plain(item, 120, "participant"), "statements": []})
        elif isinstance(item, dict):
            statements = item.get("statements", [])
            if not isinstance(statements, list): statements = []
            people.append({"name": _plain(item.get("name"), 120, "participant"), "statements": [_plain(s, 1000, "statement") for s in statements[:20]]})
    clean_commitments = []
    for item in commitments[:200]:
        if not isinstance(item, dict): continue
        clean_commitments.append({"description": _plain(item.get("description"), 500, "commitment"),
                                  "owner": _plain(item.get("owner", ""), 120, "owner", empty=True),
                                  "due_at": _optional_date(item.get("due_at")),
                                  "statement": _plain(item.get("statement", ""), 1000, "statement", empty=True),
                                  "confidence": _confidence(item.get("confidence", 0.7))})
    return {"summary": summary, "participants": people,
            "topics": [_plain(item, 120, "topic") for item in topics[:50] if isinstance(item, str)],
            "commitments": clean_commitments}


def _validate_slides(value: Mapping[str, Any]) -> dict[str, Any]:
    title = _plain(value.get("title"), 240, "presentation title")
    slides = value.get("slides")
    if not isinstance(slides, list) or not 1 <= len(slides) <= 20:
        raise PermanentRunError("presentation must contain 1 to 20 slides")
    clean = []
    for slide in slides:
        if not isinstance(slide, dict): raise PermanentRunError("each slide must be an object")
        bullets = slide.get("bullets", [])
        if not isinstance(bullets, list): raise PermanentRunError("slide bullets must be a list")
        chart = slide.get("chart")
        if chart is not None:
            if not isinstance(chart, dict) or not isinstance(chart.get("labels"), list) or not isinstance(chart.get("values"), list) or len(chart["labels"]) != len(chart["values"]) or len(chart["labels"]) > 20 or any(not isinstance(number, (int,float)) for number in chart["values"]):
                raise PermanentRunError("slide chart needs matching labels and numeric values")
            chart = {"labels": [_plain(label, 80, "chart label") for label in chart["labels"]], "values": [float(number) for number in chart["values"]]}
        clean.append({"title": _plain(slide.get("title"), 240, "slide title"),
                      "bullets": [_plain(item, 1000, "bullet") for item in bullets[:20]],
                      "notes": _plain(slide.get("notes", ""), 2000, "speaker notes", empty=True), "chart": chart})
    return {"title": title, "slides": clean}


def _validate_email(value: Mapping[str, Any]) -> dict[str, str]:
    return {"subject": _plain(value.get("subject"), 300, "email subject"),
            "body": _plain(value.get("body"), 20_000, "email body")}


def _presentation_html(title: str, slides: list[dict[str, Any]], style: Mapping[str, Any], template_name: str) -> str:
    background = _color(style.get("background", "#101827"))
    foreground = _color(style.get("foreground", "#f8fafc"))
    accent = _color(style.get("accent", "#4fd1c5"))
    font = _plain(style.get("font_family", "Arial, sans-serif"), 100, "font family")
    logo = html.escape(_plain(style.get("logo_text", ""), 100, "logo text", empty=True))
    pages = []
    for index, slide in enumerate(slides, 1):
        bullets = "".join(f"<li>{html.escape(item)}</li>" for item in slide["bullets"])
        visual = _chart_svg(slide["chart"], accent) if slide.get("chart") else _illustration_svg(index, accent)
        pages.append(f'<section class="slide"><div class="count">{index:02d} / {len(slides):02d}</div><h2>{html.escape(slide["title"])}</h2><ul>{bullets}</ul>{visual}<details><summary>Speaker notes</summary><p>{html.escape(slide["notes"])}</p></details></section>')
    return "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; img-src data:\"><title>" + html.escape(title) + "</title><style>" + \
        f"*{{box-sizing:border-box}}body{{margin:0;background:{background};color:{foreground};font-family:{font}}}header,section{{max-width:1100px;margin:24px auto;padding:48px;border:1px solid #ffffff22;border-radius:24px;background:linear-gradient(145deg,{background},#1d2b42)}}h1{{font-size:clamp(2rem,6vw,5rem);margin:0}}h2{{font-size:clamp(1.8rem,4vw,3.4rem)}}li{{font-size:1.25rem;margin:.8rem 0;line-height:1.45}}.count,summary{{color:{accent}}}svg{{display:block;max-width:100%;height:auto;margin:24px auto}}details{{margin-top:24px}}@media print{{body{{background:white;color:#111}}section,header{{break-after:page;box-shadow:none}}}}</style></head><body><header><p>{logo}</p><p>{html.escape(template_name)}</p><h1>{html.escape(title)}</h1><p>Created as one self-contained HTML presentation.</p></header>" + "".join(pages) + "</body></html>"


def _chart_svg(chart: Mapping[str, Any], accent: str) -> str:
    values = chart["values"]
    maximum = max([abs(item) for item in values] or [1]) or 1
    bars = []
    width = 720 / max(1, len(values))
    for index, (label, value) in enumerate(zip(chart["labels"], values)):
        height = max(2, 260 * abs(value) / maximum)
        x = 30 + index * width
        bars.append(f'<rect x="{x:.2f}" y="{300-height:.2f}" width="{max(2,width-12):.2f}" height="{height:.2f}" rx="6" fill="{accent}"/><text x="{x+width/2:.2f}" y="330" text-anchor="middle">{html.escape(label)}</text><text x="{x+width/2:.2f}" y="{290-height:.2f}" text-anchor="middle">{value:g}</text>')
    return '<svg role="img" aria-label="Chart" viewBox="0 0 780 360" xmlns="http://www.w3.org/2000/svg"><line x1="20" y1="300" x2="760" y2="300" stroke="currentColor"/>' + "".join(bars) + "</svg>"


def _illustration_svg(number: int, accent: str) -> str:
    return f'<svg role="img" aria-label="Generated abstract slide illustration" viewBox="0 0 800 240" xmlns="http://www.w3.org/2000/svg"><defs><linearGradient id="g{number}"><stop stop-color="{accent}"/><stop offset="1" stop-color="#6875f5"/></linearGradient></defs><rect x="80" y="35" width="640" height="170" rx="80" fill="url(#g{number})" opacity=".18"/><path d="M100 165 Q260 20 400 145 T700 70" fill="none" stroke="url(#g{number})" stroke-width="12"/><circle cx="220" cy="100" r="24" fill="{accent}"/><circle cx="590" cy="125" r="36" fill="#6875f5" opacity=".8"/></svg>'


def _email_risk_notes(text: str) -> list[str]:
    checks = ((r"\b(password|passcode|one.time code|otp)\b", "Message appears to contain an authentication secret."),
              (r"\b(account number|routing number|social security|passport number)\b", "Message may contain sensitive personal or financial information."),
              (r"\bwire transfer|payment details|bank account\b", "Review financial details before using this draft."))
    return [note for pattern, note in checks if re.search(pattern, text, re.IGNORECASE)]


def _comparison(run: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": run["id"], "status": run["status"], "created_at": run["created_at"],
            "steps": [{"name": step["name"], "status": step["status"], "attempts": step["attempts"]} for step in run["steps"]],
            "result": run["result"]}


def _normalize_transcript(value: str) -> str:
    return " ".join(value.casefold().split())


def _transcript_hash(value: str) -> str:
    return hashlib.sha256(_normalize_transcript(value).encode()).hexdigest()


def _tokens(value: str) -> list[str]:
    return [part.casefold() for part in re.findall(r"[\w]+", value) if len(part) > 2]


def _plain(value: Any, maximum: int, label: str, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip()) or any(ord(c) == 0 for c in value):
        raise PermanentRunError(f"{label} must be text of at most {maximum} characters")
    return value.strip()


def _slug(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise PermanentRunError(f"{label} may contain letters, numbers, underscore, and hyphen")
    return value


def _style(value: dict[str, Any]) -> dict[str, Any]:
    allowed = {"background", "foreground", "accent", "font_family", "logo_text"}
    if set(value) - allowed:
        raise ValueError("style accepts only background, foreground, accent, font_family, and logo_text")
    clean = dict(value)
    for color in ("background", "foreground", "accent"):
        if color in clean:
            clean[color] = _color(clean[color])
    if "font_family" in clean:
        clean["font_family"] = _plain(clean["font_family"], 100, "font family")
        if not re.fullmatch(r"[A-Za-z0-9 ,_-]{1,100}", clean["font_family"]):
            raise ValueError("font_family may contain letters, numbers, spaces, commas, underscores, and hyphens")
    if "logo_text" in clean:
        clean["logo_text"] = _plain(clean["logo_text"], 100, "logo text", empty=True)
    return clean


def _brand_rules(value: dict[str, Any]) -> dict[str, Any]:
    allowed = {"background", "foreground", "accent", "font_family", "logo_text", "email_style"}
    if set(value) - allowed:
        raise ValueError("brand rules contain unsupported keys")
    clean = _style({key: item for key, item in value.items() if key != "email_style"})
    if "email_style" in value:
        clean["email_style"] = _plain(value["email_style"], 2000, "email style")
    return clean


def _color(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        raise ValueError("colors must be six-digit hex values such as #123456")
    return value


def _optional_date(value: Any) -> str | None:
    if value is None or value == "": return None
    if not isinstance(value, str): raise PermanentRunError("commitment due_at must be ISO-8601 text or null")
    from datetime import datetime
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PermanentRunError("commitment due_at must be ISO-8601") from exc
    if parsed.tzinfo is None:
        raise PermanentRunError("commitment due_at must include a timezone")
    return parsed.isoformat()


def _confidence(value: Any) -> float:
    try: result = float(value)
    except (TypeError, ValueError) as exc: raise PermanentRunError("confidence must be a number from 0 to 1") from exc
    if not 0 <= result <= 1: raise PermanentRunError("confidence must be a number from 0 to 1")
    return result

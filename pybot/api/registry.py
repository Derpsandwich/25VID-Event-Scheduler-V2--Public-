"""In-memory registries backing the API state stores.

Experiments, deployed agents and batch jobs are kept thread-safe and
deterministic so the asynchronous endpoints can be demonstrated end-to-end
without external infrastructure.  All records carry timestamps so status
progress can be derived from real elapsed time.
"""

from __future__ import annotations

import time
import uuid
from threading import Lock
from typing import Any


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class ExperimentRegistry:
    """Tracks Copilot Studio Labs experiment lifecycle."""

    PHASES = ("planning", "data-preparation", "training", "evaluation", "reporting")

    def __init__(self) -> None:
        self._lock = Lock()
        self._experiments: dict[str, dict[str, Any]] = {}
        self._pending_time_s = 300.0

    def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        exp_id = _new_id("exp")
        created = time.time()
        record: dict[str, Any] = {
            "experimentId": exp_id,
            "status": "initiated",
            "createdAt": created,
            "estimatedDurationHours": max(1.0, float(payload.get("duration", 1) or 1)),
            "progress": 0,
            "currentPhase": self.PHASES[0],
            "resourceAllocation": {
                "compute": "GPU: 1x A100" if payload.get("safetyLevel") != "standard" else "CPU: 8 cores",
                "memory": "32 GB",
                "storage": "256 GB NVMe",
            },
            "metrics": {"accuracy": 0.0, "responseTimeMs": 0, "resourceUsage": 5, "cost": 0},
            "alerts": ["Experiment registered; resource pool reserved."],
        }
        with self._lock:
            self._experiments[exp_id] = record
        return self._describe(record)

    def _describe(self, record: dict[str, Any]) -> dict[str, Any]:
        return {
            "experimentId": record["experimentId"],
            "status": record["status"],
            "estimatedCompletion": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(record["createdAt"] + record["estimatedDurationHours"] * 3600)
            ),
            "resourceAllocation": dict(record["resourceAllocation"]),
        }

    def status(self, experiment_id: str) -> dict[str, Any] | None:
        with self._lock:
            record = self._experiments.get(experiment_id)
            if record is None:
                return None
            elapsed = (time.time() - record["createdAt"]) / (record["estimatedDurationHours"] * 3600.0)
            progress = min(100.0, max(0.0, round(elapsed * 100.0, 1)))
            phase_index = min(len(self.PHASES) - 1, int(progress / 25.0))
            if progress >= 100.0:
                status = "completed"
            else:
                status = "running" if record["status"] in {"running", "initiated"} else record["status"]
            metrics = dict(record["metrics"])
            metrics["accuracy"] = round(min(98.0, progress * 0.9), 2)
            metrics["responseTimeMs"] = int(80 + progress * 3)
            metrics["resourceUsage"] = int(10 + progress * 0.8)
            metrics["cost"] = int(progress * 1.4)
            return {
                "experimentId": experiment_id,
                "progress": progress,
                "currentPhase": self.PHASES[phase_index],
                "metrics": metrics,
                "alerts": list(record["alerts"]),
            }

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for r in self._experiments.values() if r["status"] in {"running", "initiated"})


class AgentRegistry:
    """Tracks deployed custom agents and their behavior profiles."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._agents: dict[str, dict[str, Any]] = {}

    def deploy(self, payload: dict[str, Any], endpoint: str, signature: str) -> dict[str, Any]:
        agent_id = _new_id("agt")
        record: dict[str, Any] = {
            "agentId": agent_id,
            "deployedAt": _now(),
            "config": payload,
            "behaviorUpdates": 0,
            "trainingDataPoints": 0,
        }
        with self._lock:
            self._agents[agent_id] = record
        return {
            "agentId": agent_id,
            "deploymentStatus": "active",
            "endpoint": f"{endpoint}/api/agents/{agent_id}",
            "webhookSignature": signature,
            "healthCheck": f"{endpoint}/api/agents/{agent_id}/health",
        }

    def update_behavior(self, agent_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            record = self._agents.get(agent_id)
            if record is None:
                return None
            learning_rate = float(payload.get("learningRate", 0.1))
            adaptation = payload.get("adaptationSpeed", "medium")
            speed_factor = {"slow": 0.25, "medium": 0.5, "fast": 0.75, "immediate": 1.0}.get(adaptation, 0.5)
            stimulus_count = max(1, len(payload.get("stimulusResponse", [])))
            stuck = stimulus_count * 4
            record["behaviorUpdates"] += 1
            record["trainingDataPoints"] += stuck
            improvement = round(min(42.0, learning_rate * speed_factor * stimulus_count * 20.0), 1)
            next_cycle = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 86400))
            return {
                "updatedBehaviors": max(1, int(stimulus_count * 1.2)),
                "trainingDataPoints": record["trainingDataPoints"],
                "estimatedImprovement": improvement,
                "nextEvolutionCycle": next_cycle,
            }

    def count(self) -> int:
        with self._lock:
            return len(self._agents)

    def get(self, agent_id: str) -> dict[str, Any] | None:
        with self._lock:
            record = self._agents.get(agent_id)
            return dict(record) if record is not None else None


class BatchRegistry:
    """Tracks frontier AI batch processing jobs."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._batches: dict[str, dict[str, Any]] = {}
        self._counter = 0

    def enqueue(self, payload: dict[str, Any], task_count: int) -> dict[str, Any]:
        batch_id = _new_id("batch")
        with self._lock:
            self._counter += 1
            queue_position = self._counter
            self._batches[batch_id] = {"taskCount": task_count, "enqueuedAt": self._counter}
        seconds = task_count * 1.5
        completion = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))
        resources = "GPU pool shared" if payload.get("priority") == "low" else "Dedicated GPU cluster"
        return {
            "batchId": batch_id,
            "queuePosition": queue_position,
            "estimatedCompletion": completion,
            "dedicatedResources": resources,
        }

    def queue_depth(self) -> int:
        with self._lock:
            return self._counter
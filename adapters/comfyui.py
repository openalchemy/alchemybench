"""ComfyUI HTTP API adapter (local worker path, spec p.8).

Timing boundary: client_e2e = POST /prompt until the output file is retrieved
(the runner stops the clock after it is verified). Worker compute is derived
from ComfyUI's execution_start / execution_success message timestamps when the
server reports them; otherwise it is null with a reason.

NOT YET VERIFIED against a real ComfyUI endpoint in this repository: the tests
use a local fake HTTP server that mimics /prompt, /history, /view, /interrupt
and /system_stats. Credentials are never stored; the endpoint comes from
--comfyui-url or the COMFYUI_URL environment variable.

adapter_options:
  comfyui:
    seed_inputs: [["3", "seed"]]      # node id, input name to receive the case seed
    prompt_inputs: [["6", "text"]]    # optional: node inputs that receive the case prompt
    output_node: "9"                  # optional: node whose output file is the deliverable
    poll_interval_s: 0.5
"""
from __future__ import annotations

import copy
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from lab.util import utcnow
from telemetry.nvml import NvmlSampler
from telemetry.video import FfprobeValidator

from .base import AttemptRequest, AttemptResult

OOM_MARKERS = ("outofmemory", "out of memory", "cuda error: out of memory", "allocation on device")
VIDEO_KEYS = ("gifs", "videos", "video", "images")


class ComfyUIAdapter:
    name = "comfyui"
    version = "0.1.0"
    kind = "real"
    timing_boundaries = ("client_e2e",)

    def __init__(self, base_url: str | None = None, sampler_factory=None, validator=None, http_timeout_s: float = 30):
        self.base_url = (base_url or os.environ.get("COMFYUI_URL") or "").rstrip("/")
        if not self.base_url:
            raise ValueError("ComfyUI endpoint not configured: pass --comfyui-url or set COMFYUI_URL")
        self.sampler_factory = sampler_factory or (lambda: NvmlSampler(200.0))
        self._validator = validator or FfprobeValidator()
        self.http_timeout_s = http_timeout_s

    def validator(self):
        return self._validator

    # -- HTTP helpers -------------------------------------------------------
    def _get(self, path: str) -> bytes:
        with urllib.request.urlopen(self.base_url + path, timeout=self.http_timeout_s) as r:
            return r.read()

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(self.base_url + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.http_timeout_s) as r:
                body = r.read()
                return r.status, (json.loads(body) if body else {})
        except urllib.error.HTTPError as e:
            body = e.read()
            try:
                return e.code, json.loads(body)
            except ValueError:
                return e.code, {"error": body.decode(errors="replace")[:500]}

    def system_stats(self) -> dict:
        try:
            return json.loads(self._get("/system_stats"))
        except Exception as exc:  # endpoint missing on old versions
            return {"error": str(exc)}

    # -- workflow -----------------------------------------------------------
    @staticmethod
    def prepare_workflow(workflow: dict, opts: dict, seed: int, prompt: str | None) -> dict:
        wf = copy.deepcopy(workflow)
        for node, inp in opts.get("seed_inputs", []):
            wf[str(node)]["inputs"][inp] = seed
        if prompt is not None:
            for node, inp in opts.get("prompt_inputs", []):
                wf[str(node)]["inputs"][inp] = prompt
        return wf

    @staticmethod
    def classify_error(history_entry: dict) -> tuple[str, str]:
        msgs = history_entry.get("status", {}).get("messages", [])
        for kind, data in msgs:
            if kind == "execution_error":
                text = f"{data.get('exception_type', '')}: {data.get('exception_message', '')}".strip()
                status = "oom" if any(m in text.lower() for m in OOM_MARKERS) else "failed"
                return status, text[:1000] or "execution_error"
        return "failed", f"ComfyUI status {history_entry.get('status', {}).get('status_str')}"

    @staticmethod
    def worker_compute(history_entry: dict) -> tuple[float | None, str | None]:
        ts = {}
        for kind, data in history_entry.get("status", {}).get("messages", []):
            if isinstance(data, dict) and "timestamp" in data:
                ts[kind] = data["timestamp"]
        if "execution_start" in ts and "execution_success" in ts:
            return (ts["execution_success"] - ts["execution_start"]) / 1000.0, None
        return None, "ComfyUI history did not report execution_start/execution_success timestamps"

    def _pick_output(self, entry: dict, opts: dict) -> dict | None:
        outputs = entry.get("outputs", {})
        nodes = [str(opts["output_node"])] if opts.get("output_node") else list(outputs)
        for node in nodes:
            for key in VIDEO_KEYS:
                for f in outputs.get(node, {}).get(key, []) or []:
                    if f.get("type", "output") == "output":
                        return f
        return None

    # -- run ----------------------------------------------------------------
    def run(self, req: AttemptRequest) -> AttemptResult:
        opts = (req.config.get("adapter_options") or {}).get("comfyui", {})
        wf_path = req.plan_dir / req.config["workflow"]
        workflow = json.loads(wf_path.read_text(encoding="utf-8"))
        submitted = self.prepare_workflow(workflow, opts, req.identity["seed"], req.case["input"].get("prompt"))
        stats = self.system_stats()
        dev = (stats.get("devices") or [{}])[0]
        env = {"gpu": {"name": dev.get("name"), "count": len(stats.get("devices") or [])} if dev else None,
               "comfyui_version": stats.get("system", {}).get("comfyui_version"),
               "pytorch_version": stats.get("system", {}).get("pytorch_version"),
               "driver": None, "cuda": None, "runtime_commit": None,
               "missing": {"runtime_commit": "not reported by ComfyUI /system_stats"}}
        res = AttemptResult(status="failed", submitted_workflow=submitted, environment=env, submitted_at=utcnow())
        res.stage_missing = {"queue_s": "not separable via the ComfyUI HTTP API",
                             "load_s": "not instrumented", "postprocess_s": "not instrumented"}
        sampler = self.sampler_factory()
        info = sampler.device_info() if hasattr(sampler, "device_info") and sampler.unavailable_reason is None else None
        if info:
            env["gpu"] = {"name": info.get("name"), "count": info.get("count"), "power_cap_w": info.get("power_cap_w")}
            env["driver"] = info.get("driver")
        poll = float(opts.get("poll_interval_s", 0.5))
        with sampler:
            res.clock_start = time.perf_counter()
            code, body = self._post("/prompt", {"prompt": submitted, "client_id": uuid.uuid4().hex})
            if code != 200 or "prompt_id" not in body:
                res.failure_reason = f"/prompt rejected (HTTP {code}): {json.dumps(body)[:800]}"
                res.log.append(res.failure_reason)
                res.telemetry = sampler.summary()
                return res
            pid = body["prompt_id"]
            res.log.append(f"submitted prompt_id={pid}")
            deadline = res.clock_start + req.timeout_s
            entry = None
            while time.perf_counter() < deadline:
                hist = json.loads(self._get(f"/history/{urllib.parse.quote(pid)}") or b"{}")
                entry = hist.get(pid)
                if entry and entry.get("status", {}).get("completed") is not None and (
                        entry["status"].get("completed") or entry["status"].get("status_str") == "error"):
                    break
                entry = None
                time.sleep(poll)
            if entry is None:
                self._post("/interrupt", {})
                res.status, res.failure_reason = "timeout", f"no completed history within {req.timeout_s}s; sent /interrupt"
                res.log.append(res.failure_reason)
                res.telemetry = sampler.summary()
                return res
            if entry["status"].get("status_str") == "error" or not entry["status"].get("completed"):
                res.status, res.failure_reason = self.classify_error(entry)
                res.log.append(f"{res.status}: {res.failure_reason}")
                res.telemetry = sampler.summary()
                return res
            worker, why = self.worker_compute(entry)
            res.stages["worker_compute_s"] = worker
            res.stages["inference_s"] = None
            res.stage_missing["inference_s"] = "not separable from worker compute via the HTTP API"
            if why:
                res.stage_missing["worker_compute_s"] = why
            f = self._pick_output(entry, opts)
            if f is None:
                res.status, res.failure_reason = "invalid_output", "workflow finished without an output file"
                res.telemetry = sampler.summary()
                return res
            q = urllib.parse.urlencode({"filename": f["filename"], "subfolder": f.get("subfolder", ""),
                                        "type": f.get("type", "output")})
            data = self._get(f"/view?{q}")
            ext = Path(f["filename"]).suffix or ".mp4"
            out = req.work_dir / f"output{ext}"
            out.write_bytes(data)
            res.output_path = out
            res.status = "success"
            res.log.append(f"retrieved {f['filename']} ({len(data)} bytes)")
        res.telemetry = sampler.summary()
        return res

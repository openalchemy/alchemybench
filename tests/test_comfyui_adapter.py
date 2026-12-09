"""ComfyUI adapter against a LOCAL FAKE HTTP server that mimics the ComfyUI API.
This proves the HTTP flow and failure classification, not compatibility with a real ComfyUI."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from adapters.comfyui import ComfyUIAdapter
from adapters.fake import write_fake_media
from lab.registry import load_profiles
from lab.runner import iter_records, run_plan
from telemetry.nvml import NvmlSampler
from telemetry.video import FakeMediaValidator

from .conftest import edit_plan

WORKFLOW = {"3": {"class_type": "KSampler", "inputs": {"seed": 0, "steps": 6}},
            "6": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
            "9": {"class_type": "VHS_VideoCombine", "inputs": {}}}


class FakeComfy:
    def __init__(self, tmp: Path, mode_by_seed_prompt):
        self.mode = mode_by_seed_prompt
        self.media = tmp / "media.mp4"
        write_fake_media(self.media, load_profiles()["short-delivery-720p24-5s-v1"])
        self.prompts, self.history, self.interrupts = {}, {}, 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, obj, code=200):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                u = urlparse(self.path)
                if u.path == "/system_stats":
                    return self._json({"system": {"comfyui_version": "fake-test-server", "pytorch_version": "n/a"},
                                       "devices": [{"name": "FAKE-GPU"}]})
                if u.path.startswith("/history/"):
                    pid = u.path.rsplit("/", 1)[1]
                    return self._json({pid: outer.history[pid]} if pid in outer.history else {})
                if u.path == "/view":
                    assert parse_qs(u.query)["filename"] == ["oa_00001.mp4"]
                    data = outer.media.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    return self.wfile.write(data)
                self._json({}, 404)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/interrupt":
                    outer.interrupts += 1
                    return self._json({})
                wf = body["prompt"]
                pid = f"p{len(outer.prompts)}"
                outer.prompts[pid] = wf
                mode = outer.mode(wf["3"]["inputs"]["seed"], wf["6"]["inputs"]["text"])
                if mode == "reject":
                    return self._json({"error": "invalid prompt", "node_errors": {"3": "bad"}}, 400)
                msgs = [["execution_start", {"timestamp": 1000}]]
                if mode == "success":
                    outer.history[pid] = {"status": {"status_str": "success", "completed": True,
                                                     "messages": msgs + [["execution_success", {"timestamp": 4500}]]},
                                          "outputs": {"9": {"gifs": [{"filename": "oa_00001.mp4", "subfolder": "",
                                                                      "type": "output"}]}}}
                elif mode == "oom":
                    outer.history[pid] = {"status": {"status_str": "error", "completed": False, "messages": msgs + [
                        ["execution_error", {"exception_type": "torch.OutOfMemoryError",
                                             "exception_message": "CUDA out of memory. Tried to allocate 2.00 GiB"}]]},
                                          "outputs": {}}
                # mode == "hang": never appears in history -> timeout
                return self._json({"prompt_id": pid, "number": 0, "node_errors": {}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


class Backend:
    def read(self):
        return (6 * 1024 ** 3, 180.0)


def make_plan(smoke_plan: Path) -> Path:
    (smoke_plan.parent / "workflow.api.json").write_text(json.dumps(WORKFLOW), encoding="utf-8")

    def f(r):
        r["experiment_id"] = "comfy-fake-server"
        r["execution"] = {"adapter": "comfyui", "timeout_s": 1.0, "order": {"strategy": "interleaved_blocks"}}
        r["comparison_class"] = "controlled"
        r["repeats"] = {"warmup": 0, "measured": 1, "quality_repeat": 0}
        for c in r["configs"]:
            c["workflow"] = "workflow.api.json"
            c["adapter_options"] = {"comfyui": {"seed_inputs": [["3", "seed"]], "prompt_inputs": [["6", "text"]],
                                                "output_node": "9", "poll_interval_s": 0.05}}
    return edit_plan(smoke_plan, f)


@pytest.fixture
def server(tmp_path):
    def mode(seed, prompt):
        return "oom" if "paper cup" in prompt else "success"
    s = FakeComfy(tmp_path, mode)
    yield s
    s.close()


def adapter_for(url):
    return ComfyUIAdapter(url, sampler_factory=lambda: NvmlSampler(200, backend=Backend()),
                          validator=FakeMediaValidator())


def test_success_and_oom(server, smoke_plan, tmp_path):
    plan = make_plan(smoke_plan)
    s = run_plan(plan, "comfyui", tmp_path / "runs", adapter=adapter_for(server.url), log=lambda *_: None)
    assert s["by_status"] == {"success": 2, "oom": 2}
    recs = [r for _, r in iter_records(tmp_path / "runs" / "comfy-fake-server")]
    ok = next(r for r in recs if r["status"] == "success")
    assert ok["adapter"] == {"name": "comfyui", "version": "0.1.0", "kind": "real"}
    assert ok["environment"]["timing_boundary"] == "client_e2e"
    assert ok["environment"]["comfyui_version"] == "fake-test-server"
    assert ok["timing"]["stages"]["worker_compute_s"] == 3.5
    assert ok["timing"]["stages"]["queue_s"] is None and ok["timing"]["missing"]["queue_s"]
    assert ok["timing"]["elapsed_s"] > 0
    assert ok["workflow_sha256"] and any(a["kind"] == "workflow" for a in ok["artifacts"])
    submitted = json.loads((tmp_path / "runs" / "comfy-fake-server" / "cfg-a" / "SYN01" / "42" / "0" /
                            "workflow.submitted.json").read_text())
    assert submitted["3"]["inputs"]["seed"] == 42 and "red cube" in submitted["6"]["inputs"]["text"]
    oom = next(r for r in recs if r["status"] == "oom")
    assert "out of memory" in oom["failure_reason"].lower()


def test_timeout_interrupts(tmp_path, smoke_plan):
    s = FakeComfy(tmp_path, lambda seed, prompt: "hang")
    try:
        plan = make_plan(smoke_plan)
        edit_plan(plan, lambda r: r.update(cases=r["cases"][:1]))
        out = run_plan(plan, "comfyui", tmp_path / "runs", timeout_s=0.3, adapter=adapter_for(s.url),
                       log=lambda *_: None)
        assert out["by_status"] == {"timeout": 2} and s.interrupts == 2
    finally:
        s.close()


def test_rejected_prompt_is_failed(tmp_path, smoke_plan):
    s = FakeComfy(tmp_path, lambda seed, prompt: "reject")
    try:
        plan = make_plan(smoke_plan)
        edit_plan(plan, lambda r: r.update(cases=r["cases"][:1]))
        out = run_plan(plan, "comfyui", tmp_path / "runs", adapter=adapter_for(s.url), log=lambda *_: None)
        assert out["by_status"] == {"failed": 2}
    finally:
        s.close()


def test_requires_endpoint(monkeypatch):
    monkeypatch.delenv("COMFYUI_URL", raising=False)
    with pytest.raises(ValueError, match="COMFYUI_URL"):
        ComfyUIAdapter()

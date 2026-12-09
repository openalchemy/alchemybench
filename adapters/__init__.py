"""Generation adapters: ComfyUI (real, local worker) and fake (CI only)."""
from .base import AttemptRequest, AttemptResult


def get_adapter(name: str, **kwargs):
    if name == "fake":
        from .fake import FakeAdapter
        return FakeAdapter()
    if name == "comfyui":
        from .comfyui import ComfyUIAdapter
        return ComfyUIAdapter(base_url=kwargs.get("comfyui_url"))
    if name == "openalchemy-api":
        raise NotImplementedError("OpenAlchemy API adapter (product E2E path) is not implemented yet")
    raise ValueError(f"unknown adapter {name}")


__all__ = ["AttemptRequest", "AttemptResult", "get_adapter"]

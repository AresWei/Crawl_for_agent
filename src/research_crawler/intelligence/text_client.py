"""Explicit Codex account or named API execution; no automatic API fallback."""
from .model_types import ModelUnavailable

LOCAL_REMOVED = '本地模型已从本项目移除；请选择 answer_backend 为 codex 或 api。'


def text_client(root, backend='codex', *, api_profile=None):
    if backend!='api' and api_profile is not None:raise ValueError('api_profile requires answer_backend api')
    if backend == 'local':raise ModelUnavailable(LOCAL_REMOVED)
    if backend == 'codex':
        from .codex_model import CodexModelClient
        return CodexModelClient(root)
    if backend == 'api':
        if not isinstance(api_profile,str) or not api_profile:raise ValueError('API backend requires an explicit api_profile')
        from .api_model import ApiModelClient
        return ApiModelClient(root,api_profile)
    raise ValueError('answer_backend must be codex or api')

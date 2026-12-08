"""OpenAI chat client for the Qwen service's complete /chat URL."""
import os
import ssl

import httpx
from langchain_openai import ChatOpenAI

ENDPOINT = "https://aiapi.cnooc.com.cn/Qwen3.8-27B_1571/chat"


def route(request):
    if request.method != "POST" or str(request.url) != ENDPOINT + "/chat/completions":
        raise ValueError("Unexpected Qwen chat operation")
    request.url = httpx.URL(ENDPOINT)


async def async_route(request):
    route(request)


class QwenTitleChat(ChatOpenAI):
    def __init__(self, **options):
        if options.pop("base_url", ENDPOINT) != ENDPOINT:
            raise ValueError("Unexpected Qwen endpoint")
        ca = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("SSL_CERT_FILE")
        tls = ssl.create_default_context(cafile=ca)
        direct = dict(verify=tls, trust_env=False, follow_redirects=False, timeout=45)
        super().__init__(
            base_url=ENDPOINT, http_client=httpx.Client(**direct, event_hooks={"request": [route]}),
            http_async_client=httpx.AsyncClient(**direct, event_hooks={"request": [async_route]}),
            **options,
        )

    def _get_request_payload(self, *args, **kwargs):
        data = super()._get_request_payload(*args, **kwargs)
        if "max_completion_tokens" in data:
            data["max_tokens"] = data.pop("max_completion_tokens")
        return data

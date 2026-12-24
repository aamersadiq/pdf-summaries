import json
from typing import Any

GOOD = {
    "headline": "XYZ raises $25m",
    "announcement_type": "capital_raising",
    "key_points": ["a", "b", "c"],
    "key_figures": [{"label": "Raised", "value": "$25m", "page": 1}],
    "sections": [],
    "is_scanned_or_unreadable": False,
}


class Server:
    """A scripted HTTP server for httpx.MockTransport. Works with httpx and httpx2."""

    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.requests: list[Any] = []

    def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]

    def body(self, i: int = 0) -> dict[str, object]:
        return json.loads(self.requests[i].content)  # type: ignore[no-any-return]

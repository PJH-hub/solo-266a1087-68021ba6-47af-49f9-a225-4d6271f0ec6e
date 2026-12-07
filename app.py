"""Flask local integration page for the uplink ECN comparison.

Run locally with ``python app.py`` (or ``docker compose up``); the page is
served at http://localhost:8080.
"""

from __future__ import annotations

import os
from typing import Any

from flask import Flask, jsonify, render_template, request

import simulator

app = Flask(__name__)
app.json.ensure_ascii = False


@app.get("/")
def index() -> str:
    return render_template("index.html")


@app.get("/api/defaults")
def defaults() -> Any:
    return jsonify(
        {
            "network": simulator.NETWORK,
            "flows": [
                {
                    "id": f.flow_id,
                    "name": f.name,
                    "ecn_capable": f.ecn_capable,
                    "initial_rate_pps": f.initial_rate_pps,
                    "packet_count": f.packet_count,
                }
                for f in simulator.default_config().flows
            ],
            "example": {
                "egress_rate_pps": 1000,
                "buffer_packets": 20,
                "threshold_packets": 6,
                "echo_delay_ms": 25,
            },
        }
    )


@app.post("/api/simulate")
def simulate_api() -> Any:
    payload: dict[str, Any] | None = request.get_json(silent=True)
    if payload is None:
        payload = {k: v for k, v in request.form.items()}
    return _respond(payload)


@app.get("/api/simulate")
def simulate_query() -> Any:
    return _respond(dict(request.args))


def _respond(payload: dict[str, Any] | None) -> Any:
    try:
        cfg = simulator.parse_config(payload)
    except simulator.ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    result = simulator.simulate(cfg)
    return jsonify({"params": payload, "result": result})


@app.get("/healthz")
def healthz() -> Any:
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8080")),
        debug=False,
        threaded=True,
    )

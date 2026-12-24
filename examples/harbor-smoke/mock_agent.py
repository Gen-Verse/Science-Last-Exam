"""One-turn Harbor agent for exercising the local relay with the CI model."""

import json
import shlex
from datetime import UTC, datetime

import httpx
from harbor.agents.base import BaseAgent

from phai_eval.runners.native_trajectories import build_trajectory
from phai_eval.sdk.chat_sse import stream_chat_completion


class SmokeAgent(BaseAgent):
    @staticmethod
    def name():
        return "calibration-smoke"

    def version(self):
        return "1.0"

    async def setup(self, environment):
        pass

    async def run(self, instruction, environment, context):
        readings = await environment.exec("cat /app/sensor_readings.csv")
        if readings.return_code:
            raise RuntimeError("Cannot read sensor input")
        prompt = f"{instruction}\n{readings.stdout}\nReturn only the JSON object."
        request = {"model": self.model_name, "messages": [{"role": "user", "content": prompt}]}
        started = datetime.now(UTC).isoformat()
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await stream_chat_completion(
                client,
                self.extra_env["OPENAI_BASE_URL"].rstrip("/") + "/chat/completions",
                request,
                headers={"Authorization": "Bearer " + self.extra_env["OPENAI_API_KEY"]},
                request_timeout=30,
            )
        exchange = {
            "request": request,
            "response": response,
            "started_at": started,
            "ended_at": datetime.now(UTC).isoformat(),
        }
        trajectory = build_trajectory([exchange], self.name(), self.version())
        (self.logs_dir / "trajectory.json").write_text(json.dumps(trajectory))
        answer = json.loads(response["choices"][0]["message"]["content"])
        result = await environment.exec(
            f"printf '%s' {shlex.quote(json.dumps(answer))} > /app/calibration.json"
        )
        if result.return_code:
            raise RuntimeError("Cannot write calibration")

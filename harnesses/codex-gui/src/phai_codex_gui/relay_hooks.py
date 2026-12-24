"""Responses-only GUI tool/history policy, called by the model relay."""

import json

from phai_relay.execution.model_relay_hooks import HookRejected

from phai_gui.relay_common import GuiPolicy, invalid


class ResponsesPolicy(GuiPolicy):
    def before_request(self, body):
        self.check_secret(body)
        tools = []
        for tool in body.get("tools", []):
            if tool.get("type") == "function" and tool.get("name") in self.allowed_names:
                tools.append(tool)
            elif tool.get("type") == "namespace":
                namespace = tool.get("name", "")
                functions = [
                    function
                    for function in tool.get("tools", [])
                    if function.get("type") == "function"
                    and namespace + "__" + function.get("name", "") in self.allowed_names
                ]
                if functions:
                    tools.append({**tool, "tools": functions})
        body["tools"] = tools
        images = []
        for item in body.get("input", []):
            if not isinstance(item, dict):
                continue
            parts = (
                item.get("output")
                if item.get("type") == "function_call_output"
                else item.get("content")
            )
            if isinstance(parts, list):
                images.extend(
                    (parts, i)
                    for i, part in enumerate(parts)
                    if isinstance(part, dict) and part.get("type") == "input_image"
                )
        for parts, index in images[: max(0, len(images) - self.gui_history_screenshots)]:
            parts[index] = {"type": "input_text", "text": "[earlier screenshot omitted]"}
        return body

    def _item(self, item, unknown, *, complete=True):
        if not isinstance(item, dict):
            raise invalid("invalid_item")
        kind = item.get("type")
        if kind == "function_call":
            name = item.get("name", "")
            if item.get("namespace"):
                name = item["namespace"] + "__" + name
            if name not in self.allowed_names:
                unknown.append(name)
            arguments = item.get("arguments")
            if complete and isinstance(arguments, str) and arguments.strip():
                value = json.loads(arguments)
                if not isinstance(value, dict):
                    raise invalid("invalid_tool_input")
                self.check_secret(value)
        elif kind not in {"message", "reasoning"}:
            raise HookRejected("GuiToolRejected", item_type=kind)

    def _output(self, value, unknown):
        if not isinstance(value, dict) or not isinstance(value.get("output"), list):
            raise invalid("invalid_response")
        if value.get("status") in {"failed", "incomplete"}:
            raise invalid("response." + value["status"])
        for item in value["output"]:
            self._item(item, unknown)

    def validate_response(self, body, *, status, content_type):
        value = self.response_value(body, content_type)
        unknown = []
        if "text/event-stream" not in content_type:
            self._output(value, unknown)
            return self.unknown_events(unknown)
        completed, deltas = False, {}
        for event in value:
            kind = event.get("type", "")
            if completed:
                raise invalid("event_after_completion")
            if kind in {"response.failed", "response.incomplete", "error"}:
                raise invalid(kind)
            if kind in {"response.output_item.added", "response.output_item.done"}:
                item = event.get("item")
                self._item(item, unknown, complete=kind.endswith("done"))
            elif kind.endswith(".delta") and isinstance(event.get("delta"), str):
                key = (
                    kind,
                    event.get("item_id", event.get("output_index")),
                    event.get("content_index"),
                )
                deltas.setdefault(key, []).append(event["delta"])
            elif kind == "response.completed":
                self._output(event.get("response"), unknown)
                completed = True
        if not completed:
            raise invalid("stream_without_completion")
        for (kind, item_id, _), parts in deltas.items():
            text = "".join(parts)
            self.check_secret(text)
            if kind == "response.function_call_arguments.delta" and text.strip():
                arguments = json.loads(text)
                if not isinstance(arguments, dict):
                    raise invalid("invalid_tool_input")
                self.check_secret(arguments)
        return self.unknown_events(unknown)


def create():
    return ResponsesPolicy()

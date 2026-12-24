"""Messages-only GUI tool/history policy, called by the model relay."""

import json
from copy import deepcopy

from phai_relay.execution.model_relay_hooks import HookRejected
from phai_gui.relay_common import GuiPolicy, invalid


class MessagesPolicy(GuiPolicy):
    def before_request(self, body):
        self.check_secret(body)
        body["tools"] = [
            tool
            for tool in body.get("tools", [])
            if isinstance(tool, dict)
            and tool.get("name") in self.allowed_names
            and tool.get("type", "custom") == "custom"
        ]
        self._prune_screenshots(body)
        return body

    def _prune_screenshots(self, body):
        images = []

        def visit(value):
            if isinstance(value, list):
                for index, item in enumerate(value):
                    if isinstance(item, dict) and item.get("type") == "image":
                        images.append((value, index))
                    else:
                        visit(item)
            elif isinstance(value, dict):
                for item in value.values():
                    visit(item)

        visit(body.get("messages", []))
        removed = max(0, len(images) - self.gui_history_screenshots)
        for parts, index in images[:removed]:
            previous = parts[index]
            parts[index] = {"type": "text", "text": "[earlier screenshot omitted]"}
            if "cache_control" in previous:
                parts[index]["cache_control"] = previous["cache_control"]
        if not removed:
            return

        def markers(blocks):
            if not isinstance(blocks, list):
                return
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if "cache_control" in block:
                    yield block
                # Tool inputs and JSON schemas may contain ordinary data named
                # cache_control. Only content-block positions are metadata.
                if block.get("type") == "tool_result":
                    yield from markers(block.get("content"))

        message_markers = [
            block
            for message in body.get("messages", [])
            for block in markers(message.get("content"))
        ]
        all_markers = [
            *markers(body.get("system")),
            *markers(body.get("tools")),
            *message_markers,
        ]
        if not all_markers:
            return  # Do not invent a cache lifetime when the client disabled it.
        control = deepcopy((message_markers or all_markers)[-1]["cache_control"])

        # Cache lookup positions are top-level message blocks. Marking a nested
        # image/text inside a tool_result is not a separate lookup position.
        retained = {id(parts[index]) for parts, index in images[removed:]}

        def contains_retained(value):
            if isinstance(value, dict):
                return id(value) in retained or any(contains_retained(v) for v in value.values())
            if isinstance(value, list):
                return any(contains_retained(v) for v in value)
            return False

        boundary = None
        for message in body.get("messages", []):
            content = message.get("content", [])
            if not isinstance(content, list):
                continue
            for block in content:
                if contains_retained(block):
                    break
                boundary = block
            else:
                continue
            break
        if not isinstance(boundary, dict):
            return

        # Free the earliest message slots first, including old bridge markers
        # carried onto placeholders. Never evict system or tool breakpoints.
        count = len(all_markers)
        for block in message_markers:
            if count + int("cache_control" not in boundary) <= 4:
                break
            if block is not boundary:
                del block["cache_control"]
                count -= 1
        if count + int("cache_control" not in boundary) <= 4:
            boundary["cache_control"] = control

    def _block(self, block, *, complete=True):
        if not isinstance(block, dict):
            raise invalid("invalid_block")
        kind = block.get("type")
        if kind == "tool_use":
            if complete and not isinstance(block.get("input"), dict):
                raise invalid("invalid_tool_input")
            if block.get("name") not in self.allowed_names:
                return block.get("name", "")
        elif kind not in {"text", "thinking", "redacted_thinking"}:
            raise HookRejected("GuiToolRejected", item_type=kind)

    def _message(self, value):
        if not isinstance(value, dict) or not isinstance(value.get("content"), list):
            raise invalid("invalid_message")
        return [name for block in value["content"] if (name := self._block(block)) is not None]

    def validate_response(self, body, *, status, content_type):
        value = self.response_value(body, content_type)
        if "text/event-stream" not in content_type:
            return self.unknown_events(self._message(value))
        blocks, started, stopped, unknown = {}, False, False, []
        for event in value:
            kind = event.get("type")
            if stopped:
                raise invalid("event_after_stop")
            if kind == "error":
                raise invalid("stream_error")
            if kind == "message_start":
                if started:
                    raise invalid("duplicate_message_start")
                started = True
                unknown.extend(self._message(event.get("message")))
            elif kind == "content_block_start":
                index, block = event.get("index"), event.get("content_block")
                if type(index) is not int or index in blocks:
                    raise invalid("invalid_block_index")
                self._block(block)
                blocks[index] = [block, [], False]
            elif kind == "content_block_delta":
                state = blocks.get(event.get("index"))
                if state is None or state[2]:
                    raise invalid("invalid_block_delta")
                delta = event.get("delta", {})
                if state[0]["type"] == "tool_use":
                    if delta.get("type") != "input_json_delta" or not isinstance(
                        delta.get("partial_json"), str
                    ):
                        raise invalid("invalid_tool_delta")
                    state[1].append(delta["partial_json"])
                else:
                    key = {
                        "text_delta": "text",
                        "thinking_delta": "thinking",
                        "signature_delta": "signature",
                    }.get(delta.get("type"))
                    if key is None or not isinstance(delta.get(key), str):
                        raise invalid("invalid_content_delta")
                    state[0][key] = state[0].get(key, "") + delta[key]
            elif kind == "content_block_stop":
                state = blocks.get(event.get("index"))
                if state is None or state[2]:
                    raise invalid("invalid_block_stop")
                partial = "".join(state[1])
                if partial.strip():
                    state[0] = {**state[0], "input": json.loads(partial)}
                name = self._block(state[0])
                if name is not None:
                    unknown.append(name)
                self.check_secret(state[0])
                state[2] = True
            elif kind == "message_stop":
                if not started or any(not state[2] for state in blocks.values()):
                    raise invalid("unclosed_message")
                stopped = True
            elif kind not in {"message_delta", "ping"}:
                raise invalid("unknown_event")
        if not stopped:
            raise invalid("stream_without_completion")
        return self.unknown_events(unknown)


def create():
    return MessagesPolicy()

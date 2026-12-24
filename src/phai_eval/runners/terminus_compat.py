"""Instance-scoped recovery for Harbor 0.23.0 Terminus2's context fallback.

Native short/terminal-only summaries do not replace the exhausted Chat history.
Their next request can fail identically; Harbor then returns a synthetic English
message to its JSON parser and loops. Keep native prompts, limits and successful
full summaries. Compact only the short/terminal-only fallback and never expose
that synthetic failure message as a model response.
"""

from __future__ import annotations

import importlib.metadata
import re
from dataclasses import dataclass
from functools import cache
from typing import Any

from phai_eval.sdk.constants import HARBOR_VERSION

POLICY = "phai-terminus-context-recovery/2"
# Harbor 0.23.0's fallback returns this synthetic message instead of raising.
SYNTHETIC_FALLBACK = "Technical difficulties. Please continue with the task."


@dataclass
class _Attempt:
    saw_context_error: bool = False
    full_summary_succeeded: bool = False
    fallback_history_replaced: bool = False
    last_response: Any = None
    last_error: Exception | None = None
    last_error_prompt: str | None = None


def _synthetic(response, attempt):
    """True when Harbor returned its fallback text rather than a real model response."""
    return (
        response is not attempt.last_response
        and getattr(response, "content", None) == SYNTHETIC_FALLBACK
    )


class _QueryRecovery:
    """Per-call guards around one outer Terminus2 ``_query_llm`` invocation.

    Chat and summary methods are overridden
    only for the duration of the call and restored (or deleted) afterwards.
    """

    def __init__(self, agent, chat, native_query):
        self.agent = agent
        self.chat = chat
        self.native_query = native_query
        self.attempt = _Attempt()
        self.anchor = list(chat.messages[:1])
        self.original_chat = chat.chat
        self.original_summary = agent._summarize
        self.chat_override = vars(chat).get("chat")
        self.had_chat_override = "chat" in vars(chat)
        self.summary_override = vars(agent).get("_summarize")
        self.had_summary_override = "_summarize" in vars(agent)

    async def summarize(self, *args, **kwargs):
        """Native summarize, recording that a full summary succeeded."""
        result = await self.original_summary(*args, **kwargs)
        self.attempt.full_summary_succeeded = True
        return result

    def _replace_fallback_history(self, next_prompt):
        chat, agent = self.chat, self.agent
        old_count = len(chat.messages)
        chat._messages = list(self.anchor)
        chat.reset_response_chain()
        # Native full summarization records the handoff this way. The
        # short fallback has no subagent trajectory refs to fabricate.
        agent._pending_handoff_prompt = next_prompt
        self.attempt.fallback_history_replaced = True
        agent.logger.debug(
            "PHAI context recovery: replaced stale fallback history (%s -> %s messages)",
            old_count,
            len(chat.messages),
        )

    async def guarded_chat(self, next_prompt, *args, **kwargs):
        """Native chat call that compacts stale fallback history and records failures."""
        from harbor.llms.base import ContextLengthExceededError

        attempt = self.attempt
        if (
            attempt.saw_context_error
            and not attempt.full_summary_succeeded
            and not attempt.fallback_history_replaced
        ):
            self._replace_fallback_history(next_prompt)
        try:
            response = await self.original_chat(next_prompt, *args, **kwargs)
        except Exception as error:
            # Remember the real failure so a swallowed fallback can re-raise it.
            attempt.last_error = error
            attempt.last_error_prompt = next_prompt
            if isinstance(error, ContextLengthExceededError):
                attempt.saw_context_error = True
            raise
        attempt.last_response = response
        return response

    async def _redispatch_output_error(self, prompt, original_instruction, session):
        # A fallback call can itself hit the output budget. Native Harbor's
        # inner catch skips its outer output-length branch. Redispatch that
        # real error once through the native branch so XML salvage/reissue
        # works with the unchanged limit. The first dispatch is local; it
        # sends no model request.
        attempt = self.attempt
        pending_error = attempt.last_error
        failed_prompt = (
            attempt.last_error_prompt if attempt.last_error_prompt is not None else prompt
        )

        async def output_recovery(next_prompt, *args, **kwargs):
            nonlocal pending_error
            if pending_error is not None:
                error, pending_error = pending_error, None
                raise error
            return await self.guarded_chat(next_prompt, *args, **kwargs)

        self.chat.chat = output_recovery
        try:
            recovered = await self.native_query(
                self.chat, failed_prompt, original_instruction, session
            )
        finally:
            self.chat.chat = self.guarded_chat
        if _synthetic(recovered, attempt):
            if attempt.last_error is not None:
                raise attempt.last_error
            raise RuntimeError("Output recovery produced no successful model response")
        return recovered

    async def _query(self, prompt, original_instruction, session):
        from harbor.llms.base import OutputLengthExceededError

        attempt = self.attempt
        response = await self.native_query(self.chat, prompt, original_instruction, session)
        if not (attempt.saw_context_error and _synthetic(response, attempt)):
            return response
        # Native fallback swallowed the final call failure and returned
        # "Technical difficulties...". Raise the actual call error so the
        # trial lifecycle can record it instead of parsing fiction.
        if isinstance(attempt.last_error, OutputLengthExceededError):
            return await self._redispatch_output_error(prompt, original_instruction, session)
        if attempt.last_error is not None:
            raise attempt.last_error
        raise RuntimeError("Context recovery produced no successful model response")

    async def run(self, prompt, original_instruction, session):
        """Run one guarded native query and restore the instance afterwards."""
        agent, chat = self.agent, self.chat
        agent._phai_context_recovery_active = True
        chat.chat = self.guarded_chat
        agent._summarize = self.summarize
        try:
            return await self._query(prompt, original_instruction, session)
        finally:
            # Restore the exact pre-call instance state, including absence.
            if self.had_chat_override:
                chat.chat = self.chat_override
            else:
                del chat.chat
            if self.had_summary_override:
                agent._summarize = self.summary_override
            else:
                del agent._summarize
            del agent._phai_context_recovery_active


def install_terminus_context_recovery(agent: Any) -> dict[str, str]:
    """Install once on one official Terminus2 instance; other agents are untouched."""
    # Lazy: importing Terminus2 loads litellm, which builds HTTP clients from the
    # proxy environment at import time. Only the execute stage may pay that;
    # build/cleanup stages import this module through runtime.trial.
    from harbor.agents.terminus_2.terminus_2 import Terminus2

    VerifiedFailureTerminus2 = _agent_types()["VerifiedFailureTerminus2"]

    version = importlib.metadata.version("harbor")
    if type(agent) not in (Terminus2, VerifiedFailureTerminus2):
        return {"status": "not_applicable", "policy": POLICY, "harbor_version": version}
    if version != HARBOR_VERSION:
        raise RuntimeError(f"Terminus context compatibility requires Harbor {HARBOR_VERSION}")
    if getattr(agent, "_phai_context_recovery_installed", False):
        return {"status": "installed", "policy": POLICY, "harbor_version": version}
    native_query = agent._query_llm

    async def query(chat, prompt, original_instruction="", session=None):
        # Native output-length recovery may recursively call _query_llm. Reuse
        # the outer instance-local guards, rather than stacking replacements.
        if getattr(agent, "_phai_context_recovery_active", False):
            return await native_query(chat, prompt, original_instruction, session)
        return await _QueryRecovery(agent, chat, native_query).run(
            prompt, original_instruction, session
        )

    agent._query_llm = query
    agent._phai_context_recovery_installed = True
    return {"status": "installed", "policy": POLICY, "harbor_version": version}


@cache
def _agent_types():
    from harbor.agents.installed.base import NonZeroAgentExitCodeError
    from harbor.agents.terminus_2 import Terminus2
    from harbor.agents.terminus_2.terminus_2 import Command
    from harbor.agents.terminus_2.tmux_session import TmuxSession
    from harbor.trial.errors import AgentTimeoutError

    class InvalidToolArgumentError(NonZeroAgentExitCodeError):
        """A model terminal command contains an unrepresentable process argument."""

    class TerminalSessionExitedError(NonZeroAgentExitCodeError):
        """The established model terminal exited before its next tool action."""

    class VerifiedFailureTerminus2(Terminus2):
        """Retain native agent failures while allowing Harbor's normal verifier.

        Harbor SingleStepTrial continues verification for NonZeroAgentExitCodeError.
        Translate embedded NUL arguments and the native send-keys failure reporting
        an exited tmux server. A model can exit its persistent shell with `exit`,
        EOF, or errexit; that ends the agent but must not skip the real verifier.
        Do not restart the shell, retry commands, or translate other runtime errors.
        All setup, model configuration, execution, and trajectory behavior remains
        inherited from Terminus2.
        """

        async def _execute_commands(
            self, commands: list[Command], session: TmuxSession
        ) -> tuple[bool, str]:
            try:
                return await super()._execute_commands(commands, session)
            except ValueError as exc:
                if str(exc) != "embedded null byte" or not any(
                    "\x00" in command.keystrokes for command in commands
                ):
                    raise
                raise InvalidToolArgumentError(
                    "Invalid model terminal tool argument: embedded null byte; "
                    "command rejected unchanged"
                ) from exc
            except RuntimeError as exc:
                message = str(exc)
                # Match the actual failed tool operation and exact tmux stderr, not
                # a phrase that might occur in a model command or provider error.
                prefix, separator, tail = message.rpartition(
                    ", return_code=1, stderr='no server running on "
                )
                parts = tail.split("/")
                if (
                    not separator
                    or ": failed to send non-blocking keys: command=" not in prefix
                    or len(parts) != 4
                    or parts[:2] != ["", "tmp"]
                    or not re.fullmatch(r"tmux-[0-9]+", parts[2])
                    or parts[3] != r"default\n', stdout=''"
                ):
                    raise
                raise TerminalSessionExitedError(message) from exc

    return {
        cls.__name__: cls
        for cls in (
            AgentTimeoutError,
            NonZeroAgentExitCodeError,
            InvalidToolArgumentError,
            TerminalSessionExitedError,
            VerifiedFailureTerminus2,
        )
    }


def __getattr__(name):
    if name.startswith("_"):
        raise AttributeError(name)
    try:
        return _agent_types()[name]
    except KeyError:
        raise AttributeError(name) from None

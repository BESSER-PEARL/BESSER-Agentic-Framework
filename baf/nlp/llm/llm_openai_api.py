from __future__ import annotations

import json
from typing import TYPE_CHECKING

from baf import nlp
from baf.core.message import MessageType, Message
from baf.exceptions.logger import logger
from baf.nlp.llm.llm import LLMResponse, ToolCall
from baf.nlp.llm.llm_openai_compatible import LLMOpenAICompatible

if TYPE_CHECKING:
    from baf.core.agent import Agent
    from baf.core.session import Session
    from baf.nlp.intent_classifier.intent_classifier_prediction import IntentClassifierPrediction
    from baf.nlp.intent_classifier.llm_intent_classifier import LLMIntentClassifier


class LLMOpenAI(LLMOpenAICompatible):
    """An LLM wrapper for OpenAI's models through the OpenAI API.

    Inherits all prediction logic from :class:`~baf.nlp.llm.llm_openai_compatible.LLMOpenAICompatible`.
    The OpenAI client is initialised with the ``nlp.openai.api_key`` config property and the
    standard ``https://api.openai.com`` base URL.

    By default requests go to the Chat Completions API. Set ``"api": "responses"`` in
    ``parameters`` to use the Responses API (``/v1/responses``) instead, which some models
    require for function tools. This needs ``openai>=1.66``.
    In that mode the remaining parameters are forwarded to ``responses.create``; the Chat
    Completions names ``reasoning_effort`` and ``max_tokens`` / ``max_completion_tokens`` are
    translated to ``reasoning={"effort": ...}`` and ``max_output_tokens``.

    Args:
        agent (Agent): the agent the LLM belongs to
        name (str): the model identifier (e.g. ``"gpt-4o-mini"``)
        parameters (dict): parameters forwarded to ``chat.completions.create``
            (e.g. ``{"temperature": 0.7}``), or to ``responses.create`` with ``"api": "responses"``.
        num_previous_messages (int): number of previous turns to include in :meth:`chat`
            calls (must be > 0).
        global_context (str): system-level context injected into every request.

    Attributes:
        client (OpenAI): the OpenAI client, instantiated in :meth:`initialize`.
        num_previous_messages (int): number of previous messages used in :meth:`chat`.
        api (str): ``"chat_completions"`` (default) or ``"responses"``.
    """

    DEFAULT_BASE_URL: str | None = None  # use the OpenAI SDK default
    API_KEY_PROPERTY = nlp.OPENAI_API_KEY

    CHAT_COMPLETIONS_API = "chat_completions"
    RESPONSES_API = "responses"

    def __init__(self, agent: 'Agent', name: str, parameters: dict, num_previous_messages: int = 1,
                 global_context: str = None):
        self.api: str = self.CHAT_COMPLETIONS_API
        parameters = self._pop_api(parameters)
        super().__init__(agent, name, parameters, num_previous_messages=num_previous_messages,
                         global_context=global_context)

    def _pop_api(self, parameters: dict) -> dict:
        """Read the ``"api"`` key (if any) into :attr:`api` and return the parameters without it.

        ``parameters`` is returned untouched when it has no ``"api"`` key, and is never modified
        in place.
        """
        if not parameters or 'api' not in parameters:
            return parameters
        parameters = dict(parameters)
        api = parameters.pop('api')
        if api not in (self.CHAT_COMPLETIONS_API, self.RESPONSES_API):
            raise ValueError(f"{self.__class__.__name__}: unknown api {api!r}, expected "
                             f"{self.CHAT_COMPLETIONS_API!r} or {self.RESPONSES_API!r}")
        self.api = api
        return parameters

    def set_parameters(self, parameters: dict) -> None:
        """Set the LLM parameters.

        An ``"api"`` key switches between the Chat Completions and the Responses API; without it
        the current API is kept.

        Args:
            parameters (dict): the new LLM parameters
        """
        super().set_parameters(self._pop_api(parameters))

    @property
    def uses_responses_api(self) -> bool:
        return self.api == self.RESPONSES_API

    # --- Responses API helpers ------------------------------------------------ #

    @staticmethod
    def _responses_parameters(parameters: dict) -> dict:
        """Translate Chat Completions parameter names to their Responses API equivalents."""
        params = dict(parameters or {})
        params.pop('api', None)
        effort = params.pop('reasoning_effort', None)
        if effort is not None:
            params['reasoning'] = {**params.get('reasoning', {}), 'effort': effort}
        for name in ('max_completion_tokens', 'max_tokens'):
            if name in params:
                params.setdefault('max_output_tokens', params.pop(name))
        return params

    @staticmethod
    def _responses_tools(tools: list[dict]) -> list[dict]:
        """Convert Chat Completions tool schemas (nested ``function``) to the flat Responses shape."""
        converted = []
        for tool in tools or []:
            if tool.get('type') == 'function' and 'function' in tool:
                fn = tool['function']
                converted.append({
                    'type': 'function',
                    'name': fn['name'],
                    'description': fn.get('description') or '',
                    'parameters': fn.get('parameters') or {'type': 'object', 'properties': {}},
                    # Chat Completions is non-strict by default; keep the same behaviour.
                    'strict': fn.get('strict', False),
                })
            else:
                converted.append(tool)
        return converted

    @staticmethod
    def _responses_input(messages: list[dict]) -> list[dict]:
        """Convert Chat Completions style messages to Responses API input items.

        * ``{"role": "assistant", "tool_calls": [...]}`` becomes the ``provider_items`` stored on it
          (reasoning + ``function_call`` items returned by the previous request), or plain
          ``function_call`` items when there are none.
        * ``{"role": "tool", "tool_call_id": ..., "content": ...}`` becomes a ``function_call_output`` item.
        * other messages are passed as ``{"role", "content"}`` messages.
        """
        items: list[dict] = []
        for message in messages:
            role = message.get('role')
            if role == 'assistant' and message.get('tool_calls'):
                if message.get('provider_items'):
                    items.extend(message['provider_items'])
                    continue
                if message.get('content'):
                    items.append({'role': 'assistant', 'content': message['content']})
                for call in message['tool_calls']:
                    items.append({
                        'type': 'function_call',
                        'call_id': call['id'],
                        'name': call['function']['name'],
                        'arguments': call['function']['arguments'],
                    })
            elif role == 'tool':
                content = message.get('content')
                items.append({
                    'type': 'function_call_output',
                    'call_id': message['tool_call_id'],
                    'output': content if isinstance(content, str) else json.dumps(content),
                })
            elif role is None:
                items.append(message)  # already a Responses input item
            else:
                items.append({'role': role, 'content': message.get('content') or ''})
        return items

    def _instructions(self, session: 'Session' = None, system_message: str = None) -> str | None:
        parts = [self._global_context]
        if session and session.id in self._user_context:
            parts.append(self._user_context[session.id])
        parts.append(system_message)
        parts = [p for p in parts if p]
        return "\n\n".join(parts) if parts else None

    def _responses_create(self, input_items: list[dict], instructions: str = None,
                          tools: list[dict] = None, parameters: dict = None, **extra):
        if not parameters:
            parameters = self.parameters
        params = self._responses_parameters(parameters)
        params.update(extra)
        if instructions:
            params['instructions'] = instructions
        if tools:
            params['tools'] = self._responses_tools(tools)
            params.setdefault('tool_choice', 'auto')
        responses = getattr(self.client, 'responses', None)
        if responses is None:
            raise RuntimeError(f"{self.__class__.__name__}: the installed openai package does not support "
                               f"the Responses API. Upgrade it (openai>=1.66) to use 'api': 'responses'")
        response = responses.create(model=self.name, input=input_items, **params)
        if getattr(response, 'status', None) == 'incomplete':
            logger.warning(f"{self.__class__.__name__}: response incomplete "
                           f"({getattr(response, 'incomplete_details', None)})")
        return response

    # --- LLM interface ----------------------------------------------------- #

    def predict(self, message: str, parameters: dict = None, session: 'Session' = None,
                system_message: str = None) -> str:
        if not self.uses_responses_api:
            return super().predict(message, parameters=parameters, session=session,
                                   system_message=system_message)
        response = self._responses_create(
            [{'role': 'user', 'content': message}],
            instructions=self._instructions(session, system_message),
            parameters=parameters,
        )
        return response.output_text

    def chat(self, session: 'Session', parameters: dict = None, system_message: str = None) -> str:
        if not self.uses_responses_api:
            return super().chat(session, parameters=parameters, system_message=system_message)
        if self.num_previous_messages <= 0:
            raise ValueError('The number of previous messages to send to the LLM must be > 0')
        chat_history: list[Message] = session.get_chat_history(n=self.num_previous_messages)
        messages = [
            {'role': 'user' if message.is_user else 'assistant', 'content': message.content}
            for message in chat_history
            if message.type in [MessageType.STR, MessageType.LOCATION, MessageType.JSON]
        ]
        response = self._responses_create(
            messages,
            instructions=self._instructions(session, system_message),
            parameters=parameters,
        )
        return response.output_text

    def predict_with_tools(
            self,
            messages: list[dict],
            tools: list[dict],
            parameters: dict = None,
            system_message: str = None,
    ) -> LLMResponse:
        """Make a tool-calling prediction.

        With the default Chat Completions API this is :meth:`LLMOpenAICompatible.predict_with_tools`.
        With ``"api": "responses"`` the OpenAI-style ``messages`` and ``tools`` are converted to
        Responses API input items and flat function tools. When the model calls tools, all of its
        output items (reasoning items included) are returned in ``LLMResponse.provider_items`` so
        the caller can send them back with the tool outputs, as the Responses API requires.
        """
        if not self.uses_responses_api:
            return super().predict_with_tools(messages, tools, parameters=parameters,
                                              system_message=system_message)
        response = self._responses_create(
            self._responses_input(messages),
            instructions=self._instructions(system_message=system_message),
            tools=tools,
            parameters=parameters,
        )
        calls: list[ToolCall] = []
        for item in response.output:
            if getattr(item, 'type', None) != 'function_call':
                continue
            try:
                args = json.loads(item.arguments) if item.arguments else {}
            except json.JSONDecodeError:
                logger.warning(f"{self.__class__.__name__}: could not JSON-decode tool args: "
                               f"{item.arguments!r}")
                args = {}
            calls.append(ToolCall(id=item.call_id, name=item.name, arguments=args))
        if calls:
            provider_items = [item.model_dump(exclude_none=True) for item in response.output]
            return LLMResponse(text=None, tool_calls=calls, raw=response, provider_items=provider_items)
        return LLMResponse(text=response.output_text, tool_calls=None, raw=response)

    def intent_classification(
            self,
            intent_classifier: 'LLMIntentClassifier',
            message: str,
            parameters: dict = None
    ) -> list['IntentClassifierPrediction']:
        if not self.uses_responses_api:
            return super().intent_classification(intent_classifier, message, parameters=parameters)
        response = self._responses_create(
            [{'role': 'user', 'content': message}],
            parameters=parameters,
            text={'format': {'type': 'json_object'}},
        )
        response_json = json.loads(response.output_text)
        return intent_classifier.default_json_to_intent_classifier_predictions(
            message=message,
            response_json=response_json
        )

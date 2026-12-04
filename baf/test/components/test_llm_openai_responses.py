"""Tests for the opt-in OpenAI Responses API support of :class:`LLMOpenAI`.

The OpenAI client is always mocked: no network access and no API key are needed.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("openai")

from baf.core.message import MessageType  # noqa: E402
from baf.library.state.reasoning_state_library import reasoning_body  # noqa: E402
from baf.nlp.llm.llm import LLMResponse  # noqa: E402
from baf.nlp.llm.llm_openai_api import LLMOpenAI  # noqa: E402
from baf.reasoning.tool import Tool  # noqa: E402


# --- Fakes ----------------------------------------------------------------- #


class FakeItem(SimpleNamespace):
    """Stand-in for an item of ``response.output`` (a pydantic model in the SDK)."""

    def model_dump(self, exclude_none: bool = False) -> dict:
        return {k: v for k, v in vars(self).items() if not (exclude_none and v is None)}


def fake_response(output: list = None, output_text: str = '', status: str = 'completed'):
    return SimpleNamespace(output=output or [], output_text=output_text, status=status,
                           incomplete_details=None)


def reasoning_item(item_id: str = 'rs_1') -> FakeItem:
    return FakeItem(type='reasoning', id=item_id, summary=[], status=None)


def function_call_item(call_id: str = 'call_1', name: str = 'get_weather',
                       arguments: str = '{"city": "Luxembourg"}') -> FakeItem:
    return FakeItem(type='function_call', id='fc_' + call_id, call_id=call_id, name=name,
                    arguments=arguments, status='completed')


def chat_completion(content: str = 'answer', tool_calls: list = None):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content,
                                                                            tool_calls=tool_calls))])


def new_llm(parameters: dict, **kwargs) -> LLMOpenAI:
    agent = SimpleNamespace(nlp_engine=SimpleNamespace(_llms={}, get_property=lambda prop: None))
    llm = LLMOpenAI(agent, 'test-model', parameters, **kwargs)
    llm.client = MagicMock()
    return llm


WEATHER_TOOL = {
    'type': 'function',
    'function': {
        'name': 'get_weather',
        'description': 'Get the weather of a city',
        'parameters': {'type': 'object', 'properties': {'city': {'type': 'string'}}, 'required': ['city']},
    },
}


# --- API selection --------------------------------------------------------- #


def test_default_api_is_chat_completions():
    parameters = {'temperature': 0.2}
    llm = new_llm(parameters)
    assert llm.api == LLMOpenAI.CHAT_COMPLETIONS_API
    assert not llm.uses_responses_api
    assert llm.parameters is parameters


def test_api_key_is_not_forwarded_and_caller_dict_is_untouched():
    parameters = {'api': 'responses', 'reasoning_effort': 'low'}
    llm = new_llm(parameters)
    assert llm.uses_responses_api
    assert llm.parameters == {'reasoning_effort': 'low'}
    assert parameters == {'api': 'responses', 'reasoning_effort': 'low'}


def test_explicit_chat_completions_api_is_not_forwarded():
    llm = new_llm({'api': 'chat_completions', 'temperature': 0.2})
    llm.client.chat.completions.create.return_value = chat_completion('hi')
    assert llm.predict('hello') == 'hi'
    llm.client.chat.completions.create.assert_called_once_with(
        model='test-model', messages=[{'role': 'user', 'content': 'hello'}], temperature=0.2)
    llm.client.responses.create.assert_not_called()


def test_unknown_api_is_rejected():
    with pytest.raises(ValueError, match='unknown api'):
        new_llm({'api': 'completions'})
    llm = new_llm({})
    with pytest.raises(ValueError, match='unknown api'):
        llm.set_parameters({'api': 'assistants'})
    assert llm.api == LLMOpenAI.CHAT_COMPLETIONS_API


def test_set_parameters_switches_and_keeps_api():
    llm = new_llm({})
    llm.set_parameters({'api': 'responses', 'temperature': 0})
    assert llm.uses_responses_api
    assert llm.parameters == {'temperature': 0}
    llm.set_parameters({'temperature': 1})
    assert llm.uses_responses_api
    llm.set_parameters({'api': 'chat_completions'})
    assert not llm.uses_responses_api


def test_responses_api_requires_recent_openai_sdk():
    llm = new_llm({'api': 'responses'})
    llm.client = SimpleNamespace(chat=MagicMock())  # like openai<1.66: no ``responses`` resource
    with pytest.raises(RuntimeError, match='openai>=1.66'):
        llm.predict('hello')


# --- Default path (Chat Completions) is untouched --------------------------- #


def test_default_path_predict_with_tools_uses_chat_completions():
    llm = new_llm({'temperature': 0.2}, global_context='global')
    tool_call = SimpleNamespace(id='call_1', function=SimpleNamespace(name='get_weather',
                                                                      arguments='{"city": "Luxembourg"}'))
    llm.client.chat.completions.create.return_value = chat_completion(None, [tool_call])
    messages = [{'role': 'user', 'content': 'weather?'}]

    response = llm.predict_with_tools(messages, [WEATHER_TOOL], system_message='system')

    llm.client.chat.completions.create.assert_called_once_with(
        model='test-model',
        messages=[{'role': 'system', 'content': 'global'}, {'role': 'system', 'content': 'system'}] + messages,
        tools=[WEATHER_TOOL],
        tool_choice='auto',
        temperature=0.2,
    )
    llm.client.responses.create.assert_not_called()
    assert [(c.id, c.name, c.arguments) for c in response.tool_calls] == \
           [('call_1', 'get_weather', {'city': 'Luxembourg'})]
    assert response.provider_items is None


def test_default_path_chat_and_intent_classification_use_chat_completions():
    llm = new_llm({})
    llm.client.chat.completions.create.return_value = chat_completion('{"intent": "greet"}')
    session = SimpleNamespace(id='user', get_chat_history=lambda n: [
        SimpleNamespace(type=MessageType.STR, is_user=True, content='hello')])
    assert llm.chat(session) == '{"intent": "greet"}'
    classifier = MagicMock()
    llm.intent_classification(classifier, 'hello')
    assert llm.client.chat.completions.create.call_count == 2
    assert llm.client.chat.completions.create.call_args.kwargs['response_format'] == {'type': 'json_object'}
    classifier.default_json_to_intent_classifier_predictions.assert_called_once_with(
        message='hello', response_json={'intent': 'greet'})
    llm.client.responses.create.assert_not_called()


def test_llm_response_provider_items_defaults_to_none():
    assert LLMResponse(text='hi').provider_items is None


# --- Conversion helpers ---------------------------------------------------- #


def test_responses_parameters_mapping():
    convert = LLMOpenAI._responses_parameters
    assert convert({'reasoning_effort': 'low', 'max_tokens': 100, 'temperature': 0}) == \
           {'reasoning': {'effort': 'low'}, 'max_output_tokens': 100, 'temperature': 0}
    assert convert({'max_completion_tokens': 200}) == {'max_output_tokens': 200}
    # Native Responses names win over the translated Chat Completions ones and are merged
    assert convert({'max_output_tokens': 50, 'max_tokens': 100, 'max_completion_tokens': 200}) == \
           {'max_output_tokens': 50}
    assert convert({'reasoning': {'summary': 'auto'}, 'reasoning_effort': 'high'}) == \
           {'reasoning': {'summary': 'auto', 'effort': 'high'}}
    assert convert({'api': 'responses'}) == {}
    assert convert(None) == {}


def test_responses_parameters_does_not_modify_input():
    parameters = {'reasoning_effort': 'low', 'max_tokens': 100}
    LLMOpenAI._responses_parameters(parameters)
    assert parameters == {'reasoning_effort': 'low', 'max_tokens': 100}


def test_responses_tools_are_flattened():
    web_search = {'type': 'web_search'}
    assert LLMOpenAI._responses_tools([WEATHER_TOOL, web_search]) == [
        {
            'type': 'function',
            'name': 'get_weather',
            'description': 'Get the weather of a city',
            'parameters': WEATHER_TOOL['function']['parameters'],
            'strict': False,
        },
        web_search,  # not a Chat Completions function tool: passed through
    ]
    no_params = {'type': 'function', 'function': {'name': 'now'}}
    assert LLMOpenAI._responses_tools([no_params]) == [
        {'type': 'function', 'name': 'now', 'description': '',
         'parameters': {'type': 'object', 'properties': {}}, 'strict': False}]
    assert LLMOpenAI._responses_tools(None) == []


def test_responses_input_conversion_without_provider_items():
    messages = [
        {'role': 'user', 'content': 'weather?'},
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'call_1', 'type': 'function',
             'function': {'name': 'get_weather', 'arguments': '{"city": "Luxembourg"}'}}]},
        {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'sunny'},
        {'role': 'tool', 'tool_call_id': 'call_2', 'content': {'temp': 21}},
        {'role': 'assistant', 'content': 'It is sunny'},
        {'role': 'system', 'content': 'finish your tasks'},
        {'type': 'function_call_output', 'call_id': 'call_3', 'output': 'raw item'},
    ]
    assert LLMOpenAI._responses_input(messages) == [
        {'role': 'user', 'content': 'weather?'},
        {'type': 'function_call', 'call_id': 'call_1', 'name': 'get_weather',
         'arguments': '{"city": "Luxembourg"}'},
        {'type': 'function_call_output', 'call_id': 'call_1', 'output': 'sunny'},
        {'type': 'function_call_output', 'call_id': 'call_2', 'output': '{"temp": 21}'},
        {'role': 'assistant', 'content': 'It is sunny'},
        {'role': 'system', 'content': 'finish your tasks'},
        {'type': 'function_call_output', 'call_id': 'call_3', 'output': 'raw item'},
    ]


def test_responses_input_replays_provider_items():
    provider_items = [{'type': 'reasoning', 'id': 'rs_1', 'summary': []},
                      {'type': 'function_call', 'id': 'fc_1', 'call_id': 'call_1', 'name': 'get_weather',
                       'arguments': '{}'}]
    messages = [
        {'role': 'assistant', 'content': None, 'provider_items': provider_items, 'tool_calls': [
            {'id': 'call_1', 'type': 'function', 'function': {'name': 'get_weather', 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'sunny'},
    ]
    assert LLMOpenAI._responses_input(messages) == provider_items + [
        {'type': 'function_call_output', 'call_id': 'call_1', 'output': 'sunny'}]


# --- Responses API calls ---------------------------------------------------- #


def test_predict_with_responses_api():
    llm = new_llm({'api': 'responses', 'reasoning_effort': 'low', 'max_tokens': 64}, global_context='global')
    session = SimpleNamespace(id='user')
    llm.add_user_context(session, 'personal', 'name')
    llm.client.responses.create.return_value = fake_response(output_text='answer')

    assert llm.predict('hello', session=session, system_message='instruction') == 'answer'

    llm.client.responses.create.assert_called_once_with(
        model='test-model',
        input=[{'role': 'user', 'content': 'hello'}],
        instructions='global\n\npersonal\n\n\ninstruction',
        reasoning={'effort': 'low'},
        max_output_tokens=64,
    )
    llm.client.chat.completions.create.assert_not_called()


def test_predict_parameters_override_with_responses_api():
    llm = new_llm({'api': 'responses', 'reasoning_effort': 'low'})
    llm.client.responses.create.return_value = fake_response(output_text='answer')
    llm.predict('hello', parameters={'max_completion_tokens': 10})
    llm.client.responses.create.assert_called_once_with(
        model='test-model', input=[{'role': 'user', 'content': 'hello'}], max_output_tokens=10)


def test_chat_with_responses_api():
    llm = new_llm({'api': 'responses'}, num_previous_messages=3)
    llm.client.responses.create.return_value = fake_response(output_text='answer')
    session = SimpleNamespace(id='user', get_chat_history=lambda n: [
        SimpleNamespace(type=MessageType.STR, is_user=True, content='hello'),
        SimpleNamespace(type=MessageType.STR, is_user=False, content='hi'),
        SimpleNamespace(type=MessageType.IMAGE, is_user=True, content='image')])

    assert llm.chat(session, system_message='instruction') == 'answer'

    llm.client.responses.create.assert_called_once_with(
        model='test-model',
        input=[{'role': 'user', 'content': 'hello'}, {'role': 'assistant', 'content': 'hi'}],
        instructions='instruction',
    )
    llm.set_num_previous_messages(0)
    with pytest.raises(ValueError):
        llm.chat(session)


def test_intent_classification_with_responses_api():
    llm = new_llm({'api': 'responses'})
    llm.client.responses.create.return_value = fake_response(output_text='{"intent": "greet"}')
    classifier = MagicMock()

    llm.intent_classification(classifier, 'hello')

    llm.client.responses.create.assert_called_once_with(
        model='test-model', input=[{'role': 'user', 'content': 'hello'}],
        text={'format': {'type': 'json_object'}})
    classifier.default_json_to_intent_classifier_predictions.assert_called_once_with(
        message='hello', response_json={'intent': 'greet'})


def test_predict_with_tools_returns_tool_calls_and_provider_items():
    llm = new_llm({'api': 'responses', 'reasoning_effort': 'low'}, global_context='global')
    llm.client.responses.create.return_value = fake_response(
        output=[reasoning_item(), function_call_item(), function_call_item('call_2', arguments='not json')])

    response = llm.predict_with_tools([{'role': 'user', 'content': 'weather?'}], [WEATHER_TOOL],
                                      system_message='system')

    llm.client.responses.create.assert_called_once_with(
        model='test-model',
        input=[{'role': 'user', 'content': 'weather?'}],
        instructions='global\n\nsystem',
        tools=LLMOpenAI._responses_tools([WEATHER_TOOL]),
        tool_choice='auto',
        reasoning={'effort': 'low'},
    )
    llm.client.chat.completions.create.assert_not_called()
    assert not response.is_final()
    assert [(c.id, c.name, c.arguments) for c in response.tool_calls] == [
        ('call_1', 'get_weather', {'city': 'Luxembourg'}),
        ('call_2', 'get_weather', {}),  # undecodable arguments fall back to {}
    ]
    # Every output item is kept (None fields dropped), reasoning item included
    assert [item['type'] for item in response.provider_items] == ['reasoning', 'function_call', 'function_call']
    assert response.provider_items[0] == {'type': 'reasoning', 'id': 'rs_1', 'summary': []}


def test_predict_with_tools_final_answer_and_no_tools():
    llm = new_llm({'api': 'responses'})
    llm.client.responses.create.return_value = fake_response(
        output=[FakeItem(type='message', id='msg_1')], output_text='It is sunny')

    response = llm.predict_with_tools([{'role': 'user', 'content': 'weather?'}], [])

    assert response.is_final()
    assert response.text == 'It is sunny'
    assert response.provider_items is None
    kwargs = llm.client.responses.create.call_args.kwargs
    assert 'tools' not in kwargs and 'tool_choice' not in kwargs and 'instructions' not in kwargs


# --- Round trip through the reasoning loop ---------------------------------- #


def get_weather(city: str) -> str:
    """Get the weather of a city.

    Args:
        city: the city name
    """
    return f'sunny in {city}'


def new_reasoning_session() -> SimpleNamespace:
    replies = []
    return SimpleNamespace(
        _agent=SimpleNamespace(_tools={'get_weather': Tool(get_weather)}, _skills={}, _workspaces={}),
        event=SimpleNamespace(message='weather in Luxembourg?'),
        platform=None,
        replies=replies,
        reply=replies.append,
        set=lambda key, value: None,
        link_pending_reasoning_events=lambda: None,
    )


def test_reasoning_loop_round_trip_keeps_provider_items():
    llm = new_llm({'api': 'responses', 'reasoning_effort': 'low'})
    llm.client.responses.create.side_effect = [
        fake_response(output=[reasoning_item(), function_call_item()]),
        fake_response(output=[FakeItem(type='message', id='msg_1')], output_text='It is sunny in Luxembourg'),
    ]
    session = new_reasoning_session()

    reasoning_body(llm, enable_task_planning=False, stream_steps=False)(session)

    assert session.replies == ['It is sunny in Luxembourg']
    assert llm.client.responses.create.call_count == 2
    first, second = [call.kwargs for call in llm.client.responses.create.call_args_list]
    assert [tool['name'] for tool in first['tools']] == ['get_weather']
    assert first['reasoning'] == second['reasoning'] == {'effort': 'low'}
    # The second request replays the reasoning and function_call items before the tool output
    assert second['input'] == [
        {'role': 'user', 'content': 'weather in Luxembourg?'},
        {'type': 'reasoning', 'id': 'rs_1', 'summary': []},
        {'type': 'function_call', 'id': 'fc_call_1', 'call_id': 'call_1', 'name': 'get_weather',
         'arguments': '{"city": "Luxembourg"}', 'status': 'completed'},
        {'type': 'function_call_output', 'call_id': 'call_1', 'output': 'sunny in Luxembourg'},
    ]


def test_reasoning_loop_default_path_has_no_provider_items():
    llm = new_llm({})
    tool_call = SimpleNamespace(id='call_1', function=SimpleNamespace(name='get_weather',
                                                                      arguments='{"city": "Luxembourg"}'))
    llm.client.chat.completions.create.side_effect = [
        chat_completion(None, [tool_call]),
        chat_completion('It is sunny in Luxembourg'),
    ]
    session = new_reasoning_session()

    reasoning_body(llm, enable_task_planning=False, stream_steps=False)(session)

    assert session.replies == ['It is sunny in Luxembourg']
    llm.client.responses.create.assert_not_called()
    # The message list is shared between calls, so inspect the final conversation
    messages = llm.client.chat.completions.create.call_args.kwargs['messages']
    assert messages[-2:] == [
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'call_1', 'type': 'function',
             'function': {'name': 'get_weather', 'arguments': '{"city": "Luxembourg"}'}}]},
        {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'sunny in Luxembourg'},
    ]
    assert all('provider_items' not in message for message in messages)

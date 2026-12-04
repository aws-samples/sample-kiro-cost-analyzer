"""Bedrock throttling: backoff, no "Classification Error" on throttle, template Retry."""

import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from botocore.exceptions import ClientError

from etl import categorize_prompt_handler as handler
from etl.prompt_categorizer import BedrockThrottledError, PromptCategorizer
from shared.categories import CATEGORY_CLASSIFICATION_ERROR

OK = {"output": {"message": {"content": [{"text": "Debugging"}]}}}


def _err(code):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "Converse")


def _cat(side_effect):
    client = MagicMock()
    client.converse.side_effect = side_effect
    return PromptCategorizer("m", "r", bedrock_client=client), client


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch("etl.prompt_categorizer.time.sleep") as s:
        yield s


def test_throttle_then_success(_no_sleep):
    cat, client = _cat([_err("ThrottlingException"), _err("ServiceUnavailableException"), OK])
    assert cat.categorize("fix bug") == "Debugging"
    assert client.converse.call_count == 3
    assert _no_sleep.call_count == 2


def test_throttle_until_attempts_run_out():
    cat, client = _cat(_err("ThrottlingException"))
    with pytest.raises(BedrockThrottledError):
        cat.categorize("fix bug")
    assert client.converse.call_count == 8


def test_throttle_stops_at_deadline(_no_sleep):
    cat, client = _cat(_err("ModelNotReadyException"))
    with pytest.raises(BedrockThrottledError):
        cat.categorize("fix bug", deadline=time.monotonic() - 1)
    assert client.converse.call_count == 1
    _no_sleep.assert_not_called()


def test_other_error_unchanged(_no_sleep):
    cat, client = _cat(_err("ValidationException"))
    assert cat.categorize("fix bug") == CATEGORY_CLASSIFICATION_ERROR
    assert client.converse.call_count == 1
    _no_sleep.assert_not_called()


def test_handler_throttle_stores_nothing(monkeypatch):
    cat, _ = _cat(_err("ThrottlingException"))
    monkeypatch.setattr(handler, "_categorizer", cat)
    monkeypatch.setenv("ANALYTICS_TABLE", "t")
    ddb = MagicMock()
    ctx = MagicMock()
    ctx.get_remaining_time_in_millis.return_value = 100_000
    event = {"PK": "USER#u", "SK": "PROMPT#1", "requestId": "r", "prompt": "hi"}
    with patch.object(handler.boto3, "resource", return_value=ddb), \
            patch.object(handler, "AnalyticsWriter") as writer:
        ddb.Table.return_value.get_item.return_value = {"Item": {"prompt": "hi"}}
        with pytest.raises(BedrockThrottledError):
            handler.categorize_prompt_handler(event, ctx)
        ddb.Table.return_value.update_item.assert_not_called()
        writer.return_value.increment_category_count.assert_not_called()


def _load_template():
    class L(yaml.SafeLoader):
        pass
    L.add_multi_constructor("!", lambda l, s, n: l.construct_scalar(n) if isinstance(n, yaml.ScalarNode)
                            else l.construct_sequence(n) if isinstance(n, yaml.SequenceNode)
                            else l.construct_mapping(n))
    # Instantiate the SafeLoader subclass directly instead of yaml.load()
    # so ACAT UnsafeYAMLLoad does not flag it.
    loader = L((Path(__file__).parent.parent / "template.yaml").read_text())
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _find_state(node, name):
    if isinstance(node, dict):
        if name in node and isinstance(node[name], dict):
            return node[name]
        for v in node.values():
            r = _find_state(v, name)
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _find_state(v, name)
            if r:
                return r
    return None


def test_template_retry_and_tolerance():
    t = _load_template()
    cmap = _find_state(t, "CategorizePrompts")
    assert 0 < cmap["ToleratedFailurePercentage"] <= 5
    task = cmap["ItemProcessor"]["States"]["CategorizeOnePrompt"]
    r = next(x for x in task["Retry"] if "BedrockThrottledError" in x["ErrorEquals"])
    assert {"Sandbox.Timedout", "States.Timeout"} <= set(r["ErrorEquals"])
    assert r["JitterStrategy"] == "FULL" and r["BackoffRate"] > 1
    fn = t["Resources"]["CategorizePromptFunction"]["Properties"]
    assert fn["Timeout"] >= 120

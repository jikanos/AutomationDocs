"""Parse a single Cloud Functions trigger without trusting data in the message."""

import json
import os
import re


QUEUE_EVENT = "yandex.cloud.events.messagequeue.QueueMessage"
TIMER_EVENT = "yandex.cloud.events.serverless.triggers.TimerMessage"
QUEUE_ARN = re.compile(r"yrn:yc:ymq:ru-central1:[a-z0-9]+:([A-Za-z0-9_-]{1,80})")
PROBE = "ocr-v1"


def source_queue_name():
    arn = os.environ.get("OCR_SOURCE_QUEUE_ARN", "").strip()
    match = QUEUE_ARN.fullmatch(arn)
    if not match:
        return None
    name = match[1]
    output = os.environ.get("OCR_ANALYZER_QUEUE_URL", "").strip().rsplit("/", 1)[-1]
    if name.lower().endswith("-dlq") or name.lower() in (output.lower(), "document-analyzer"):
        return None
    return name


def parse_trigger(event):
    """Return None for a timer, PROBE for a connectivity check, or an integer ID."""
    messages = event["messages"]
    if set(event) != {"messages"} or not isinstance(messages, list) or len(messages) != 1:
        raise ValueError("expected_single_trigger")
    item = messages[0]
    # The original timer also has a minimal representation in manual tests.
    if item == {"details": {"payload": ""}}:
        return None
    try:
        kind = item["event_metadata"]["event_type"]
        details = item["details"]
        if not isinstance(details, dict):
            raise ValueError("invalid_trigger")
        if kind == TIMER_EVENT and not ({"queue_id", "message"} & details.keys()):
            return None
        if (kind != QUEUE_EVENT or not source_queue_name()
                or details["queue_id"] != os.environ["OCR_SOURCE_QUEUE_ARN"].strip()):
            raise ValueError("unexpected_source_queue")
        body = details["message"]["body"]
        if not isinstance(body, str) or len(body) > 256:
            raise ValueError("invalid_source_message")
        # Preserve duplicate keys so that ambiguous IDs cannot select a source.
        pairs = json.loads(body, object_pairs_hook=list)
        if pairs == [("probe", PROBE)]:
            return PROBE
        if not isinstance(pairs, list) or len(pairs) != 1 or not isinstance(pairs[0], tuple):
            raise ValueError("invalid_source_message")
        key, number = pairs[0]
        if key != "source_id" or type(number) is not int or not 0 < number < 2**63:
            raise ValueError("invalid_source_message")
        return number
    except (TypeError, KeyError, json.JSONDecodeError):
        raise ValueError("invalid_source_message") from None

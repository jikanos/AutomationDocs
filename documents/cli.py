"""Manual publication entry point. Private requests are read only from standard input."""

from contextlib import ExitStack
import json
import logging
import os
import re
import sys
import warnings

import boto3
from botocore.config import Config
from pymongo import MongoClient
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from .object_store import ObjectStore
from .publisher import PublicationError, preview, publish
from .storedoc import install_schema


class _InputError(Exception):
    """Only fixed, non-sensitive diagnostic codes may be used here."""


def _env(key):
    value = os.getenv("DOCUMENTS_" + key)
    if not value or not value.strip():
        raise _InputError("missing_configuration")
    return value


def _database(stack):
    hosts = [h.strip() for h in _env("STOREDOC_HOSTS").split(",")]
    if not all(re.fullmatch(r"[a-z0-9.-]+:27018", h) for h in hosts):
        raise _InputError("invalid_hosts")
    name = _env("STOREDOC_DATABASE")
    client = stack.enter_context(MongoClient(
        hosts, username=_env("STOREDOC_USER"), password=_env("STOREDOC_PASSWORD"),
        authSource=name, tls=True, tlsCAFile=_env("CA_FILE"),
        serverSelectionTimeoutMS=10000, maxPoolSize=4,
    ))
    if not client.admin.command("hello").get("setName"):
        raise _InputError("replica_set_required")
    return client.get_database(name, write_concern=WriteConcern("majority"),
                               read_concern=ReadConcern("majority"))


def _storage_client(stack, role):
    # Explicit credentials keep the SDK from falling back to a local profile.
    session = boto3.Session(
        aws_access_key_id=_env(role + "_ACCESS_KEY_ID"),
        aws_secret_access_key=_env(role + "_SECRET_ACCESS_KEY"),
        region_name="ru-central1",
    )
    client = session.client(
        "s3", endpoint_url="https://storage.yandexcloud.net",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                      request_checksum_calculation="when_required",
                      response_checksum_validation="when_required"),
    )
    stack.callback(client.close)
    return client


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _InputError("invalid_request")
    return result


def _integer(value, minimum=1):
    return type(value) is int and minimum <= value < 2**63


def _request(command):
    raw = sys.stdin.buffer.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise _InputError("invalid_request")
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
        # Reject NaN, infinities and unpaired surrogate escapes even in corrections.
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise _InputError("invalid_request") from None
    allowed = {"source_id", "corrected"}
    if command == "publish":
        allowed.update({"build_id", "actor_id", "reason", "base_generation",
                        "predecessors", "expected_analysis_revision_id"})
    if (not isinstance(data, dict) or not data.keys() <= allowed
            or not _integer(data.get("source_id"))):
        raise _InputError("invalid_request")
    if "corrected" in data:
        items = data["corrected"]
        if not (isinstance(items, list) and items and all(isinstance(d, dict) for d in items)):
            raise _InputError("invalid_request")
    if command == "publish":
        if (not all(isinstance(data.get(k), str) and data[k].strip()
                    for k in ("build_id", "actor_id", "reason"))
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_.-]{0,127}", data["build_id"])
                or not _integer(data.get("base_generation", 0), 0)):
            raise _InputError("invalid_request")
        if "expected_analysis_revision_id" in data:
            digest = data["expected_analysis_revision_id"]
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                raise _InputError("invalid_request")
        if "predecessors" in data:
            groups = data["predecessors"]
            if not (isinstance(groups, list) and groups and all(
                    isinstance(group, list) and all(_integer(i) for i in group)
                    for group in groups)):
                raise _InputError("invalid_request")
    return data


def _run(command):
    request = {} if command == "init-schema" else _request(command)
    with ExitStack() as stack:
        db = _database(stack)
        if command == "init-schema":
            install_schema(db)
            return {"state": "schema_ready"}
        reader = _storage_client(stack, "ORIGINAL")
        writer = _storage_client(stack, "OUTPUT") if command == "publish" else reader
        store = ObjectStore(reader, writer, original_bucket=_env("ORIGINAL_BUCKET"),
                            output_bucket=_env("OUTPUT_BUCKET"))
        if command == "preview":
            result = preview(db, store, **request)
            fields = ("source_id", "analysis_revision_id", "document_count",
                      "page_count", "base_generation")
        else:
            result = publish(db, store, _env("FONT"), **request)
            fields = ("build_id", "source_id", "generation", "state")
        summary = {k: result[k] for k in fields}
        summary["members"] = [
            {"document_id": m["document_id"], "revision": m["revision"]}
            for m in result["members"]
        ]
        return summary


def main(argv=None):
    args = tuple(sys.argv[1:] if argv is None else argv)
    # Reject unexpected arguments without echoing them, including accidental secrets.
    if args not in (("preview",), ("init-schema", "--write"), ("publish", "--write")):
        print("Usage: python -m documents.cli {preview|init-schema --write|publish --write}",
              file=sys.stderr)
        return 2
    try:
        print(json.dumps(_run(args[0]), allow_nan=False))
        return 0
    except _InputError as exc:
        code = str(exc)
    except PublicationError as exc:
        code = str(exc.code)
        if not re.fullmatch("[a-z_]{3,64}", code):
            code = "publication_failed"
    except ValueError:
        code = "validation_failed"
    except Exception:
        # SDK and parser diagnostics may include keys, request content or credentials.
        code = "operation_failed"
    print(json.dumps({"error": code}), file=sys.stderr)
    return 1


if __name__ == "__main__":
    # CLI users receive only the allowlisted summary and public error codes.
    # Driver or parser diagnostics can contain object keys and document text.
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    raise SystemExit(main())

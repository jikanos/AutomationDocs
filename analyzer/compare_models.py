"""Read-only comparison of two AI Studio models on one previously filtered OCR."""
import argparse
import hashlib
import json
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from analyzer_core.ai_studio import ENDPOINT, make_body, prepare_pages
from analyzer_core.contract import ANALYSIS_SCHEMA, CONTENT_TYPES, DOCUMENT_TYPES, ContractError, build_analysis, decode_answer

# RUB per 1000 input, cached input, output tokens. Estimates only.
MODELS = {"qwen3.6-35b-a3b": (0.20, 0.05, 0.30), "deepseek-v4.1-flash": (0.30, 0.075, 0.50)}
FILTERED = "ALTERNATIVE_STATUS_CONTENT_FILTER"
# Pin the reader endpoint without publishing its hostname.
READER_HOST_SHA256 = "fbd09243130962d962c87e868b2b7bf148019974ee1061e50b4e401b0a92b41f"


def read_filtered(db, source_id):
    roles = db.command("connectionStatus")["authInfo"]["authenticatedUserRoles"]
    if len(roles) != 1 or roles[0]["db"] != "automationdocs" or roles[0]["role"] != "read":
        raise ContractError("unexpected_role")
    src = db.sources.find_one({"_id": source_id}, {"file.sha256": 1})
    sha = (src or {}).get("file", {}).get("sha256")
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha):
        raise ContractError("missing_source_hash")
    ocr = db.ocr_results.find_one(
        {"_id": source_id, "model": "page", "source_sha256": sha,
         "status": {"$exists": False}, "recognized_at": {"$type": "date"},
         "analysis.completion_status": {"$in": [FILTERED, "content_filter"]},
         "analysis.documents": {"$size": 0}},
        {"pages.fullText": 1, "pages.full_text": 1, "pages.blocks.lines.text": 1,
         "pages.blocks.lines.words.text": 1, "model": 1, "page_count": 1},
    )
    if not ocr:
        raise ContractError("no_matching_filtered_source")
    return prepare_pages(ocr)


def request_body(folder, model, pages):
    return make_body(folder, pages) | {"model": f"gpt://{folder}/{model}"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def complete(folder, model, pages, key):
    body = json.dumps(request_body(folder, model, pages), ensure_ascii=False).encode("utf-8")
    request = Request(ENDPOINT, data=body, headers={
        "Content-Type": "application/json", "OpenAI-Project": folder,
        "x-data-logging-enabled": "false"})
    request.add_unredirected_header("Authorization", "Api-Key " + key)
    with build_opener(NoRedirect()).open(request, timeout=100) as response:
        return json.load(response)


def estimate(model, usage):
    n, m = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if not all(type(v) is int and v >= 0 for v in (n, m)):
        return {}
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
    if type(cached) is not int or not 0 <= cached <= n:
        cached = 0
    inp, cache, out = MODELS[model]
    return {"input": n, "output": m, "cached": cached,
            "rub_estimate": round(((n - cached)*inp + cached*cache + m*out)/1000, 4)}


def summarize(source_id, pages, model, response):
    result = estimate(model, response.get("usage") or {})
    choice = response["choices"][0]
    reason, msg = choice.get("finish_reason"), choice["message"]
    if reason == "content_filter" or msg.get("refusal"):
        return dict(result, result="refused")
    if reason != "stop":
        return dict(result, result="truncated" if reason == "length" else "incomplete")
    raw = msg.get("content")
    if not isinstance(raw, str) or not raw.strip():
        return dict(result, result="empty")
    if raw.strip().startswith("Я не могу обсуждать эту тему"):
        return dict(result, result="refused")
    answer = decode_answer(raw)
    if answer is None:
        return dict(result, result="invalid_json")
    docs = build_analysis(source_id, answer, pages)["documents"]
    if not docs or len(docs) != len(answer["documents"]):
        return dict(result, result="no_valid_documents")
    # Only controlled labels and structural metadata leave this process.
    expected, covered, items = 1, True, []
    for original, doc in zip(answer["documents"], docs):
        start, end = doc["from"], doc["to"]
        valid = type(start) is int and type(end) is int and 1 <= start <= end <= len(pages)
        covered = covered and valid and start == expected
        if valid:
            expected = end + 1
        tables = doc["table_pages"]
        tables_ok = (valid and isinstance(tables, list)
                     and all(type(i) is int and start <= i <= end for i in tables)
                     and tables == sorted(set(tables))
                     and bool(tables) == (doc["content_type"] in ("table", "mixed")))
        items.append({
            "pages": [start, end] if valid else None,
            "type": doc["type"] if doc["type"] in DOCUMENT_TYPES else None,
            "content": doc["content_type"] if doc["content_type"] in CONTENT_TYPES else None,
            "tables": tables if tables_ok else None, "filename_ready": bool(doc["filename"]),
            "has_date": bool(doc["document_date"]), "has_party": bool(doc["counterparty"]),
            "title_mentions_diploma": "диплом" in str(original.get("title")).casefold(),
        })
    return dict(result, result="parsed", coverage=covered and expected == len(pages)+1, documents=items)


def compare(source_id, pages, folder, key):
    for model in MODELS:
        start = time.monotonic()
        try:
            response = complete(folder, model, pages, key)
            summary = summarize(source_id, pages, model, response)
        except HTTPError as exc:
            exc.close()
            summary = {"result": "http_error", "status": exc.code}
        except (URLError, OSError):
            summary = {"result": "network_error", "billing": "unknown"}
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
            summary = {"result": "invalid_response"}
        yield dict(summary, model=model, seconds=round(time.monotonic() - start, 2))
        if summary.get("status") in (401, 403):
            break


def prompt_key(source_id, count):
    from tkinter import Tk, simpledialog
    root = Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        key = simpledialog.askstring(
            "AutomationDocs · Yandex AI Studio",
            f"Источник №{source_id}, страниц — {count}. Текст OCR получат Qwen3.6 35B и DeepSeek V4.1 Flash.\n"
            "По одному платному запросу на модель. Файлы и StoreDoc останутся без изменений.\n"
            "Введите API-ключ AI Studio. Пустое поле или Cancel отменяет отправку.",
            show="*", parent=root)
        return re.sub(r"(?i)^api-key\s+", "", (key or "").strip())
    finally:
        root.destroy()


def main():
    from pymongo import MongoClient
    from pymongo.errors import PyMongoError
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-id", required=True, type=int)
    parser.add_argument("--folder-id", required=True)
    parser.add_argument("--ca", required=True)
    parser.add_argument("--send", action="store_true")
    args = parser.parse_args()
    if sys.stdin.isatty() or args.source_id < 1 or not re.fullmatch("[a-z0-9]{20}", args.folder_id):
        parser.error("Use compare_models.ps1 with a source and folder ID")
    try:
        creds = json.load(sys.stdin)
        if hashlib.sha256(creds["host"].encode("utf-8")).hexdigest() != READER_HOST_SHA256:
            raise ContractError("unexpected_host")
        with MongoClient(creds["host"], 27018, username="codex_reader", password=creds["password"],
                         authSource="automationdocs", tls=True, tlsCAFile=args.ca,
                         directConnection=True, serverSelectionTimeoutMS=40000,
                         connectTimeoutMS=15000, socketTimeoutMS=45000) as client:
            pages = read_filtered(client.automationdocs, args.source_id)
        del creds
    except (ContractError, PyMongoError, OSError, ValueError, KeyError) as exc:
        print("No model requests.", exc.code if isinstance(exc, ContractError) else type(exc).__name__)
        return 1
    print(json.dumps({"source": args.source_id, "pages": len(pages), "chars": sum(len(p["text"]) for p in pages),
                      "stored_status": FILTERED, "models": list(MODELS), "send": args.send}), flush=True)
    if not args.send:
        return 0
    key = prompt_key(args.source_id, len(pages))
    if not key:
        print("Cancelled. No model requests.")
        return 0
    if not re.fullmatch("[!-~]+", key):
        print("Invalid key format. No model requests.")
        return 1
    for result in compare(args.source_id, pages, args.folder_id, key):
        print(json.dumps(result), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

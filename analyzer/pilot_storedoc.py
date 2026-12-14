"""Read one source with the local StoreDocReader and run a single optional paid test."""

import argparse
from decimal import Decimal
import json
import re
import sys

from analyzer_core.ai_studio import analyze, prepare_pages
from analyzer_core.contract import ContractError
from pilot import RUB_PER_THOUSAND


def read_source(db, source_id):
    roles = db.command("connectionStatus")["authInfo"]["authenticatedUserRoles"]
    if len(roles) != 1 or roles[0]["db"] != "automationdocs" or roles[0]["role"] != "read":
        raise ContractError("unexpected_role")
    source = db.sources.find_one({"_id": source_id}, {"file.sha256": 1})
    digest = (source or {}).get("file", {}).get("sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        raise ContractError("missing_source_hash")
    ocr = db.ocr_results.find_one(
        {"_id": source_id, "model": "page", "source_sha256": digest,
         "status": {"$exists": False}, "analysis": {"$exists": False},
         "recognized_at": {"$type": "date"}},
        {"pages.fullText": 1, "pages.full_text": 1, "pages.blocks.lines.text": 1,
         "pages.blocks.lines.words.text": 1, "model": 1, "page_count": 1},
    )
    if not ocr:
        raise ContractError("no_matching_ready_ocr")
    return ocr, prepare_pages(ocr)


def run(db, source_id, folder_id, key):
    ocr, pages = read_source(db, source_id)
    print(f"Source {source_id} / pages {len(pages)} / chars {sum(len(p['text']) for p in pages)}")
    if not key:
        print("Read-only check. No model request.")
        return
    print("Sending one request to YandexGPT...")
    analysis, usage = analyze(ocr, folder_id, key)
    cost = Decimal(usage["totalTokens"]) * RUB_PER_THOUSAND / 1000
    print(f"Input {usage['inputTextTokens']} / output {usage['completionTokens']} / approx. {cost:.2f} RUB")
    # Keep text fields in the user's terminal. stdout is a non-textual summary for the operator.
    if sys.stderr.isatty():
        print(json.dumps(analysis, ensure_ascii=False, indent=2), file=sys.stderr)
    for d in analysis["documents"]:
        summary = {k: d[k] for k in ("from", "to", "type", "category", "content_type", "table_pages")}
        summary.update(has_date=d["document_date"] is not None, has_counterparty=d["counterparty"] is not None)
        print(json.dumps(summary))
    print("Review pages", [r["pages"] for r in analysis["review_items"]])
    print("Analysis complete. StoreDoc unchanged.")


def main():
    from pymongo import MongoClient
    from pymongo.errors import PyMongoError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-id", required=True, type=int)
    parser.add_argument("--folder-id", required=True)
    parser.add_argument("--ca", required=True)
    args = parser.parse_args()
    if sys.stdin.isatty() or args.source_id < 1:
        parser.error("Use pilot_storedoc.ps1 with a positive source ID")
    try:
        credentials = json.load(sys.stdin)
        if not re.fullmatch(r"[a-z0-9-]+\.mdb\.yandexcloud\.net", credentials["host"]):
            raise ContractError("invalid_reader_host")
        with MongoClient(credentials["host"], 27018,
                         username="codex_reader", password=credentials["password"],
                         authSource="automationdocs", tls=True, tlsCAFile=args.ca,
                         directConnection=True, serverSelectionTimeoutMS=30000,
                         connectTimeoutMS=7000, socketTimeoutMS=45000) as client:
            run(client.automationdocs, args.source_id, args.folder_id, credentials.get("key"))
    except ContractError as exc:
        print(f"Test failed ({exc.code}).")
        if exc.code == "network_error_TimeoutError":
            print("No model response. Billing unknown. Check usage before retrying. No automatic retry.")
        return 1
    except (PyMongoError, OSError, ValueError, KeyError) as exc:
        print(f"Test failed ({type(exc).__name__}).")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

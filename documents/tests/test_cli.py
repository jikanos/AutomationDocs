"""CLI contract tests. All SDK clients are replaced before argument handling."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

from documents import cli


class CliTest(unittest.TestCase):
    def setUp(self):
        names = ("STOREDOC_DATABASE", "STOREDOC_USER", "STOREDOC_PASSWORD", "CA_FILE",
                 "FONT", "ORIGINAL_BUCKET", "OUTPUT_BUCKET", "ORIGINAL_ACCESS_KEY_ID",
                 "ORIGINAL_SECRET_ACCESS_KEY", "OUTPUT_ACCESS_KEY_ID", "OUTPUT_SECRET_ACCESS_KEY")
        env = {"DOCUMENTS_" + name: name.lower().replace("_", "-") for name in names}
        env["DOCUMENTS_STOREDOC_HOSTS"] = "db.invalid:27018"
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.mongo = self.enterContext(patch.object(cli, "MongoClient"))
        self.client = self.mongo.return_value.__enter__.return_value
        self.client.admin.command.return_value = {"setName": "replica"}
        self.session = self.enterContext(patch.object(cli.boto3, "Session"))
        self.init = self.enterContext(patch.object(cli, "install_schema"))
        self.preview = self.enterContext(patch.object(cli, "preview"))
        self.publish = self.enterContext(patch.object(cli, "publish"))
        self.request = dict(source_id=1, build_id="build-1", actor_id="operator", reason="private")
        self.member = {"document_id": 3, "revision": 1}

    def invoke(self, args, data=None):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli.sys, "stdin", io.TextIOWrapper(io.BytesIO(raw))), \
                redirect_stdout(out), redirect_stderr(err):
            status = cli.main(args.split())
        self.assertNotIn("private", out.getvalue() + err.getvalue())
        return status, out.getvalue(), err.getvalue()

    def test_explicit_write_and_strict_input(self):
        for command in ("publish", "init-schema", "preview --write", "publish --write private"):
            self.assertEqual(self.invoke(command, self.request)[0], 2)
        for data in (b"{", b'{"source_id":1,"source_id":2}', {"source_id": 1},
                     dict(self.request, source_id=True), dict(self.request, bucket="private"),
                     dict(self.request, build_id=""), dict(self.request, predecessors=[[False]]),
                     dict(self.request, expected_analysis_revision_id="invalid")):
            status, out, err = self.invoke("publish --write", data)
            self.assertEqual((status, out, json.loads(err)), (1, "", {"error": "invalid_request"}))
        self.mongo.assert_not_called()
        self.session.assert_not_called()

    def test_schema_requires_only_database(self):
        del os.environ["DOCUMENTS_OUTPUT_BUCKET"]
        self.assertEqual(self.invoke("init-schema --write")[0], 0)
        self.init.assert_called_once_with(self.client.get_database.return_value)
        self.session.assert_not_called()
        options = self.mongo.call_args.kwargs
        self.assertTrue(options["tls"])
        self.assertEqual(options["tlsCAFile"], os.environ["DOCUMENTS_CA_FILE"])
        db = self.client.get_database.call_args.kwargs
        self.assertEqual(db["write_concern"].document, {"w": "majority"})
        self.assertEqual(db["read_concern"].level, "majority")

    def test_preview_uses_only_original_reader(self):
        del os.environ["DOCUMENTS_OUTPUT_ACCESS_KEY_ID"]
        del os.environ["DOCUMENTS_FONT"]
        self.preview.return_value = dict(source_id=1, analysis_revision_id="a"*64, document_count=1,
                                         page_count=2, base_generation=0, members=[], text="private")
        status, out, err = self.invoke("preview", {"source_id": 1})
        self.assertEqual((status, err, json.loads(out)["document_count"]), (0, "", 1))
        self.session.assert_called_once()
        self.init.assert_not_called()
        self.publish.assert_not_called()

    def test_publish_uses_separate_clients_and_filters_result(self):
        self.publish.return_value = dict(self.request, state="published", generation=1,
                                         members=[dict(self.member, text="private")])
        status, out, err = self.invoke("publish --write", self.request)
        self.assertEqual((status, err, json.loads(out)["members"]), (0, "", [self.member]))
        self.assertEqual(self.publish.call_args.kwargs, self.request)
        self.assertEqual([call.kwargs["aws_access_key_id"] for call in self.session.call_args_list],
                         ["original-access-key-id", "output-access-key-id"])
        config = self.session.return_value.client.call_args.kwargs["config"]
        self.assertEqual((config.signature_version, config.s3["addressing_style"]), ("s3v4", "path"))
        self.assertEqual(self.session.return_value.client.return_value.close.call_count, 2)
        self.init.assert_not_called()

    def test_configuration_and_errors_fail_closed(self):
        for error, code in ((RuntimeError("private"), "operation_failed"),
                            (ValueError("private"), "validation_failed"),
                            (cli.PublicationError("source_changed"), "source_changed")):
            self.publish.side_effect = error
            status, out, err = self.invoke("publish --write", self.request)
            self.assertEqual((status, out, json.loads(err)), (1, "", {"error": code}))
        self.publish.reset_mock()
        del os.environ["DOCUMENTS_OUTPUT_SECRET_ACCESS_KEY"]
        self.assertIn("missing_configuration", self.invoke("publish --write", self.request)[2])
        self.client.admin.command.return_value = {}
        self.assertIn("replica_set_required", self.invoke("init-schema --write")[2])
        self.publish.assert_not_called()
        self.init.assert_not_called()

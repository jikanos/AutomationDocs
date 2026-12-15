import os
import unittest
from unittest.mock import patch
import ad_metrics as m


class Tests(unittest.TestCase):
    def test_disabled(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIs(m.instrument(int, "default"), int)

    @patch.dict(os.environ, MONIUM_APP_KEY="dummy")
    @patch.object(m, "_Metrics")
    def test_results(self, factory):
        fn = m.instrument(lambda event, ctx: event, "default")
        for value, failed in [({}, False), ({"statusCode": 502}, True),
                              ({"analysis_status": "failed"}, True)]:
            self.assertIs(fn(value, None), value)
            self.assertEqual(factory.return_value.record.call_args.args[1], failed)
        factory.assert_called_once_with("default")

    @patch.dict(os.environ, MONIUM_APP_KEY="dummy")
    @patch.object(m, "_Metrics", side_effect=ValueError)
    def test_exception(self, factory):
        def fail(event, context):
            raise RuntimeError("original")
        with self.assertRaisesRegex(RuntimeError, "original"):
            m.instrument(fail, "default")(None, None)

    @patch.object(m, "HTTPSConnection")
    def test_payload(self, connection):
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
        conn = connection.return_value
        conn.getresponse.return_value.status = 200
        conn.getresponse.return_value.read.return_value = b""
        with patch.dict(os.environ, {"OTEL_RESOURCE_ATTRIBUTES": "cluster=pilot,service=custom",
                                     "OTEL_SERVICE_NAME": "existing"}, clear=True):
            metrics = m._Metrics("default")
            metrics.record(42, True, "dummy")
            metrics.provider.shutdown()
        method, path, body, headers = conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/otlp/v1/metrics"))
        self.assertEqual(headers["x-monium-project"], m.PROJECT)
        self.assertEqual(headers["Authorization"], "Application-Key dummy")
        resource = ExportMetricsServiceRequest.FromString(body).resource_metrics[0]
        attrs = {a.key: a.value.string_value for a in resource.resource.attributes}
        self.assertEqual([attrs[k] for k in ("service.name", "cluster", "service")],
                         ["existing", "pilot", "custom"])
        self.assertEqual({x.name for x in resource.scope_metrics[0].metrics},
                         {"automationdocs.invocations", "automationdocs.errors", "automationdocs.duration"})


if __name__ == "__main__":
    unittest.main()

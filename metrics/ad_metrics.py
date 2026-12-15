"""Synchronous metrics only. Never pass events, responses or credentials as labels."""
import os
import time
from functools import wraps
from http.client import HTTPSConnection
from threading import Lock

PROJECT = "folder__b1gd9tpkukf0o2iqbrb6"
_LOCK = Lock()


def _send(data, key):
    from opentelemetry.exporter.otlp.proto.common.metrics_encoder import encode_metrics
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse

    body = encode_metrics(data).SerializeToString()
    conn = HTTPSConnection("ingest.monium.yandex.cloud", timeout=1)
    try:
        conn.request("POST", "/otlp/v1/metrics", body, {
            "Content-Type": "application/x-protobuf",
            "Authorization": "Application-Key " + key,
            "x-monium-project": PROJECT,
        })
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError("metrics rejected")
        ack = ExportMetricsServiceResponse.FromString(response.read(65536))
        if ack.partial_success.rejected_data_points:
            raise RuntimeError("metrics partially rejected")
    finally:
        conn.close()


class _Metrics:
    def __init__(self, service):
        from opentelemetry.sdk.metrics import MeterProvider, Counter, Histogram
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader, AggregationTemporality
        from opentelemetry.sdk.resources import Resource, OTELResourceDetector

        attrs = dict(OTELResourceDetector().detect().attributes)
        attrs.setdefault("service.name", service)
        attrs.setdefault("cluster", "default")
        self.reader = InMemoryMetricReader(preferred_temporality={
            Counter: AggregationTemporality.DELTA,
            Histogram: AggregationTemporality.DELTA,
        })
        self.provider = MeterProvider(resource=Resource(attrs), metric_readers=[self.reader])
        meter = self.provider.get_meter("automationdocs")
        self.calls = meter.create_counter("automationdocs.invocations")
        self.errors = meter.create_counter("automationdocs.errors")
        self.duration = meter.create_histogram("automationdocs.duration", unit="ms")

    def record(self, elapsed, failed, key):
        self.calls.add(1)
        self.errors.add(int(failed))
        self.duration.record(elapsed)
        data = self.reader.get_metrics_data()
        if data is not None:
            _send(data, key)


def instrument(handler, service):
    key = os.getenv("MONIUM_APP_KEY")
    if not key:
        return handler
    metrics = None

    @wraps(handler)
    def measured(event, context):
        nonlocal metrics
        started = time.monotonic()
        failed = True
        try:
            result = handler(event, context)
            failed = False
            if isinstance(result, dict):
                failed = (str(result.get("statusCode", ""))[:1] in ("4", "5")
                          or any(result.get(k) == "failed"
                                 for k in ("status", "analysis_status", "result")))
            return result
        finally:
            elapsed = (time.monotonic() - started) * 1000
            try:
                remaining = getattr(context, "get_remaining_time_in_millis", None)
                if remaining is None or remaining() > 3000:
                    with _LOCK:
                        if metrics is None:
                            metrics = _Metrics(service)
                        metrics.record(elapsed, failed, key)
            except Exception:
                # A telemetry failure must not trigger queue redelivery.
                print("Monium metrics export failed", flush=True)

    return measured

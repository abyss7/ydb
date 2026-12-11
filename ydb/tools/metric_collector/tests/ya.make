PY3TEST()

SIZE(SMALL)

TEST_SRCS(
    test_metric_collector.py
)

PEERDIR(
    ydb/tools/metric_collector/lib
)

END()

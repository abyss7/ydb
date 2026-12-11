PY3_PROGRAM(metric_collector)

PY_SRCS(
    __init__.py
    __main__.py
)

PEERDIR(
    ydb/tools/metric_collector/lib
)

END()

RECURSE(
    lib
)

RECURSE_FOR_TESTS(
    tests
)

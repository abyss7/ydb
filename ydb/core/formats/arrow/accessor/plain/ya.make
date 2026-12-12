YQL_LIBRARY()

PEERDIR(
    ydb/core/formats/arrow
    ydb/core/formats/arrow/accessor/abstract
    ydb/library/formats/arrow
    ydb/library/formats/arrow/protos
)

SRCS(
    accessor.cpp
    GLOBAL constructor.cpp
    GLOBAL request.cpp
)

# gn: into ydb/core/formats/arrow

END()

RECURSE_FOR_TESTS(
    ut
)

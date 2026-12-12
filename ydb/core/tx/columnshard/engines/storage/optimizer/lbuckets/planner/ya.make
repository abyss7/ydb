LIBRARY()

SRCS(
    GLOBAL optimizer.cpp
    counters.cpp
)

PEERDIR(
    contrib/libs/apache/arrow
    ydb/core/protos
    ydb/core/formats/arrow
    ydb/core/tx/columnshard/engines/changes/abstract
)

# gn: move into parent

END()

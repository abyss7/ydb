LIBRARY()

SRCS(
    scheme.cpp
    counters.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/engines/scheme/versions
)

# gn: into ydb/core/tx/columnshard/engines

END()

LIBRARY()

SRCS(
    merger.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/engines/changes/compaction/common
)

# gn: move into parent

END()

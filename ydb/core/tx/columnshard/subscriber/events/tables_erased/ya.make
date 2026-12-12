LIBRARY()

SRCS(
    event.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/common
)

# gn: move into parent

END()

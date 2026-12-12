LIBRARY()

SRCS(
    events.cpp
)

PEERDIR(
    ydb/core/base
    ydb/library/aclib
    ydb/public/api/protos
    yql/essentials/public/issue
)

# gn: move into parent

END()

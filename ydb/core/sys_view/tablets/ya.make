YQL_LIBRARY()

SRCS(
    tablets.h
    tablets.cpp
)

PEERDIR(
    ydb/library/actors/core
    ydb/core/base
    ydb/core/kqp/runtime
    ydb/core/sys_view/common
)

# gn: move into parent
# gn: peerdir ydb/core/formats/arrow ydb/library/yql/dq/actors

END()

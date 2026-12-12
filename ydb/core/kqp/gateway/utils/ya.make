LIBRARY()

SRCS(
    scheme_helpers.h  # gn: into ydb/core/kqp/provider
    metadata_helpers.cpp
    scheme_helpers.cpp  # gn: into ydb/core/kqp/provider
)

PEERDIR(
    ydb/core/base
    ydb/core/cms/console
    ydb/core/kqp/gateway/actors
    ydb/core/kqp/provider
    ydb/core/protos
    ydb/core/protos/schemeshard
)

YQL_LAST_ABI_VERSION()

END()

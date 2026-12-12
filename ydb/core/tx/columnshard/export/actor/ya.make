LIBRARY()

SRCS(
    export_actor.cpp
)

PEERDIR(
    ydb/core/tx/columnshard/blobs_action/abstract
    ydb/library/actors/core
    ydb/library/signals
    ydb/core/tx/columnshard/engines/writer
    ydb/core/kqp/compute_actor
)

GENERATE_ENUM_SERIALIZATION(export_actor.h)

# gn: into ydb/core/tx/columnshard

END()

RECURSE_FOR_TESTS(
    ut
)

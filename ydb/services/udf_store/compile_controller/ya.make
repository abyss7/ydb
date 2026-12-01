LIBRARY()

SRCS(
    compile_controller.h
    controller_impl.cpp
    controller_impl.h
    events.h
    private_events.h
    reconcile_actor.cpp
    reconcile_actor.h
    schema.h
    tx_assign.cpp
    tx_finish.cpp
    tx_init.cpp
    tx_init_schema.cpp
    tx_register_worker.cpp
)
# gn: events headers events.h

PEERDIR(
    ydb/core/base
    ydb/core/cms/console/events
    ydb/core/engine/minikql
    ydb/core/grpc_services
    ydb/core/protos
    ydb/core/scheme
    ydb/core/tablet
    ydb/core/tablet_flat
    ydb/core/tx
    ydb/library/aclib
    ydb/library/yql/public/ydb_issue
    ydb/library/actors/core
    ydb/services/metadata
    ydb/services/metadata/request  # gn: :interface :config
    ydb/services/udf_store
    ydb/services/udf_store/compile_controller/protos
    ydb/services/udf_store/metadata_subscription
    ydb/services/udf_store/wasm
)

YQL_LAST_ABI_VERSION()

END()

LIBRARY()

SRCS(
    kqp_compile_service_helpers.cpp
)

PEERDIR(
    ydb/core/protos
)

# gn: move into parent

END()

RECURSE_FOR_TESTS(ut)

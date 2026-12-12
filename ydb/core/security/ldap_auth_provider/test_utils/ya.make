LIBRARY()

SRCS(
    test_settings.cpp
)

PEERDIR(
    ydb/core/protos
    ydb/core/security/certificate_check/test_utils
)

# gn: move into parent

END()

LIBRARY()

PEERDIR(
    ydb/library/yaml_config/validator
)

SRCS(
    builders.h
    builders.cpp
)

# gn: move into parent

END()

RECURSE_FOR_TESTS(ut)
LIBRARY(ini_config)

SRCS(
    config.cpp
    ini.cpp
    value.cpp
)

# gn: move into parent

END()

RECURSE_FOR_TESTS(
    ut
)

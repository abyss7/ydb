LIBRARY()

SRCS(
    weighed_ordering.cpp
)

# gn: move into parent

END()

RECURSE_FOR_TESTS(
    ut
)

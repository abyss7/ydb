LIBRARY()

NO_UTIL()


SRCS(
    malloc.h  # gn: slot allocator
    malloc.cpp
)

END()

RECURSE(
    helpers
    ut
)

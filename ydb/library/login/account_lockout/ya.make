LIBRARY()

PEERDIR()

SRCS(
    account_lockout.cpp
)

# gn: move into parent

END()

RECURSE_FOR_TESTS(
    ut
)

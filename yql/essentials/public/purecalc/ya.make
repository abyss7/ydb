YQL_LIBRARY()

INCLUDE(ya.make.inc)

PEERDIR(
    yql/essentials/public/purecalc/abi
)
# GN links the implementation directly instead of building the internalized archive.
# gn: peerdir yql/essentials/public/purecalc/abi/impl

END()

RECURSE(
    abi
    abi/no_llvm
    examples
    helpers
    interface
    io_specs
    no_llvm
)

RECURSE_FOR_TESTS(
    ut
)

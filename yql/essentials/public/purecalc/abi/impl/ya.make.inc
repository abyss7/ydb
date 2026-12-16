SRCS(
    yql/essentials/public/purecalc/abi/impl/arrow.cpp
    yql/essentials/public/purecalc/abi/impl/purecalc.cpp
    # Both GN variants use the result API from serialization, which itself calls these functions.
    yql/essentials/public/purecalc/abi/impl/result.cpp  # gn: into yql/essentials/public/purecalc/abi/serialization
)

PEERDIR(
    yql/essentials/public/udf/service/exception_policy
    yql/essentials/public/purecalc/abi/interface
    yql/essentials/public/purecalc/abi/serialization
)

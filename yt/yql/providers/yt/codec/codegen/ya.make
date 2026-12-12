LIBRARY()

SRCS()

PEERDIR()

SRCS(
    yt_codec_cg.h  # gn: slot yt_codegen
)

# gn: slot yt_codegen follows minikql_codegen

END()

RECURSE(
    llvm16
    no_llvm
)

RECURSE_FOR_TESTS(ut)

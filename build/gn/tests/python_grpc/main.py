from concurrent.futures import ThreadPoolExecutor

import grpc
from build.gn.tests.python_grpc.echo_pb2 import Text
from build.gn.tests.python_grpc import echo_pb2_grpc as api


class Echo(api.EchoServicer):
    def Say(self, request, context):
        return Text(value=request.value.upper())


with ThreadPoolExecutor(max_workers=1) as pool:
    server = grpc.server(pool)
    api.add_EchoServicer_to_server(Echo(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    try:
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            assert api.EchoStub(channel).Say(Text(value="grpc"), timeout=10).value == "GRPC"
    finally:
        server.stop(0).wait()
print("PASS: frozen Python gRPC client/server unary RPC")

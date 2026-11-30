from build.gn.tests.python_proto.orders_pb2 import Order
from sku_type_pb2 import Sku

order = Order(sku=Sku(name="GN"))
decoded = Order.FromString(order.SerializeToString())
assert decoded == order and decoded.sku.name == "GN"
print("PASS: frozen protobuf import and serialization")

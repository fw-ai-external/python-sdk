r"""Training API v2: protobuf bodies on ``/api/v2/*`` with routing IDs in headers.

``training_v2.proto`` is the contract and stays byte-identical to the engine's
copy. ``codec`` maps public SDK types to and from its messages; ``transport``
sends them through the training HTTP client stack; ``negotiation`` picks v1 or
v2 once per trainer.

Regenerating ``training_v2_pb2.py`` / ``training_v2_pb2.pyi``
-------------------------------------------------------------
Use ``grpcio-tools==1.62.3`` (bundled ``libprotoc 25.1``). Its gencode has no
runtime-version check, so it imports on every supported ``protobuf>=4.25.3,<8``.
Newer protoc releases emit gencode that refuses protobuf 4.25. From
``public-repos/python-sdk``::

    pip install grpcio-tools==1.62.3 ruff==0.14.13
    cd src/fireworks/training/sdk/_wire
    python -m grpc_tools.protoc -I. --python_out=. --pyi_out=. training_v2.proto
    # Keep the schema out of the process-wide pool, as _core/proto does, so a
    # caller's own copy of this package cannot collide with the SDK's.
    sed -i 's/_descriptor_pool\.Default()\.AddSerializedFile/_descriptor_pool.DescriptorPool().AddSerializedFile/' \
        training_v2_pb2.py
    cd -
    ruff check --fix src/fireworks/training/sdk/_wire/training_v2_pb2.py*
    ruff format src/fireworks/training/sdk/_wire/training_v2_pb2.py*
"""

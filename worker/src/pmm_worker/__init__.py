"""pmm-worker: the Python side of pmm (design doc 4). The Rust app runs it as a child process and reads its stdout,
which carries only JSON Lines (schema/worker_protocol.json)."""

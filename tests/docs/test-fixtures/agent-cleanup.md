# Additional agent fixture cleanup

When a test creates an additional agent, its fixture or test body owns shutdown
before the hosting fixture closes. Give each hosted agent and its test-owned
processes a teardown path so the next test starts with independent state.

# Retire the PostgreSQL HTTP gateway

Wave 2 removed the monolithic PostgreSQL HTTP server and its supervised unit
after MetaHarness moved gateway traffic to the Node HTTP process. The Node
process still uses the native owner service for agent operations.

Frontend OpenAPI generation now builds components directly from Pydantic
contracts. The UI still indexes response and request types for several older
surfaces. Their standalone DTOs live in the shared contract package, and
projections that compose higher-level types live with the exporter.
OpenAPI paths for the retired server were removed with the server. The CI e2e
gate exercises the Node HTTP process and retains the browser tests that
provide stubbed gateway responses.

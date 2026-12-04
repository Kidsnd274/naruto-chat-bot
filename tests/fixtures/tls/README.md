Test-only TLS material for tests/test_research.py: `ca.crt` (a root CA),
`server.crt`/`server.key` (127.0.0.1 and localhost, signed by that CA) and
`other_ca.crt` (an unrelated root CA). Valid for 100 years. The CA keys were
discarded; nothing here is used outside the tests.

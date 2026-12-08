"""Mock Dhan API environment for deterministic testing.

All mocks implement the same interface as their production counterparts but
never make real network calls. Test isolation is enforced: no mock ever
writes to the production out/, reports/ or backtesting/ directories.
"""

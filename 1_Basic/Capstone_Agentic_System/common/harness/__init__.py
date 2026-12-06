"""The runtime harness: one ADK plugin on the Runner, shared by the orchestrator and the specialist.

Build order (each file only needs the ones above it):
    context.py   trusted request metadata (who, which request)
    policy.py    the budgets, from config
    trace.py     the record of one invocation, and the soft/hard stop rules
    logs.py      masked JSON lines: logs and traces
    plugin.py    the ADK hooks that use all of the above
"""

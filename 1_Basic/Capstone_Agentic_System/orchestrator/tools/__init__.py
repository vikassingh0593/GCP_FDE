"""The orchestrator's tools: plain functions the agent can call.

Every tool follows the same path (see common/): check the input (inputs.py), fetch the fact,
date it (freshness.py), pack it (results.py). The model reads each tool's name, parameters and
docstring to decide when to call it, so the docstrings are written for the model.
"""

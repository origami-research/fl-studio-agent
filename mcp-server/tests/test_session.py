


def test_make_agent_project_module_imports():
    """The whole module, as `python -m fl_mcp.make_agent_project` would."""
    import importlib

    assert importlib.import_module("fl_mcp.make_agent_project") is not None

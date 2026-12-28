import importlib


def test_package_imports() -> None:
    module = importlib.import_module('a2a_sdk_langchain')
    assert module.__doc__

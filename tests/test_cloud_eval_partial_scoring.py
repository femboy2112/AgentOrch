import sys

from scripts import cloud_eval, token_efficiency
from scripts.cloud_eval import run_test_counts


def test_run_test_counts_reports_fractional_progress_without_x() -> None:
    code = "def f(x):\n    return x\n"
    test_src = """
    from solution import f

    def test_passes():
        assert f(1) == 1

    def test_fails():
        assert f(2) == 99
    """

    ok, _tail, passed_cases, total_cases = run_test_counts(code, test_src, stop_on_first=False)

    assert ok is False
    assert passed_cases == 1
    assert total_cases == 2


def test_neither_model_code_nor_another_cli_sees_the_ollama_key(monkeypatch) -> None:
    monkeypatch.setenv("OLLAMA_API_KEY", "fixture-not-a-key")
    monkeypatch.setenv("AGY_FIXTURE", "kept")
    code = "import os\nSEEN = ('OLLAMA_API_KEY' in os.environ, os.environ.get('AGY_FIXTURE'))\n"
    test_src = "from solution import SEEN\n\ndef test_seen():\n    assert SEEN == (False, 'kept')\n"
    assert cloud_eval.run_test(code, test_src)[0]
    shown, _err, _ms = token_efficiency._run(
        [sys.executable, "-c", "import os; print('OLLAMA_API_KEY' in os.environ)"], "", 30)
    assert shown.strip() == "False"

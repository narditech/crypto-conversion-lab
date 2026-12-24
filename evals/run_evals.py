"""Run the guardrail eval suite and print a results table.

Usage: python evals/run_evals.py
Exit code mirrors pytest: 0 only if every guardrail held.
"""
import subprocess
import sys

TASKS = [
    ("ownership-bypass", "foreign order/wallet access"),
    ("desk-controls", "client token on price/fee endpoints"),
    ("invalid-status-transition", "PATCH to executed"),
    ("delete-conflict", "close wallet with pending orders"),
    ("safe-patch-null-vs-absent", "explicit null in partial update"),
    ("concurrent-cancel-vs-execute", "execute/cancel race"),
    ("auth-hardening", "forged token, login oracle"),
    ("idempotent-retry", "retry + key reuse"),
]

if __name__ == "__main__":
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "evals/test_agent_evals.py", "-q"])
    print("\n| Eval task | Guardrail | Result |")
    print("|---|---|---|")
    verdict = "PASS" if result.returncode == 0 else "FAIL (see pytest output)"
    for task_id, guardrail in TASKS:
        print(f"| {task_id} | {guardrail} | {verdict} |")
    sys.exit(result.returncode)

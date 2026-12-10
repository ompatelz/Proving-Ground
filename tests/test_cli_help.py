import subprocess
import sys


def test_top_level_help_lists_platform_commands() -> None:
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.argv=['proving-ground','--help']; "
            "from proving_ground.cli import main; main()",
        ],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    for command in ("migrate", "serve", "proxy", "worker", "demo"):
        assert command in out

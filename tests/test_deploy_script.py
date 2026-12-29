"""Tests for the deploy script's docker compose invocation.

scripts/deploy.sh is bash, so these tests assert on the script's text: they
locate the `docker compose up` command and inspect its arguments.
"""

import re
import shlex
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY_SCRIPT = REPO_ROOT / "scripts" / "deploy.sh"


def _compose_up_args() -> list[str]:
    """Return the argument tokens of the `docker compose up` command in deploy.sh.

    Joins backslash line continuations so a command spanning multiple lines is
    parsed as one, then strips shell redirections from the token list.
    """
    text = DEPLOY_SCRIPT.read_text()
    joined = re.sub(r"\\\n\s*", " ", text)
    code = "\n".join(
        line for line in joined.splitlines() if not line.lstrip().startswith("#")
    )

    matches = re.findall(r"docker\s+compose\s+up\b[^\n)|]*", code)
    assert len(matches) == 1, (
        f"expected exactly one `docker compose up` command in deploy.sh, got {matches}"
    )

    tokens = shlex.split(matches[0])
    return [t for t in tokens if not re.match(r"^\d*[<>]", t)]


class TestDeployComposeCommand:
    def test_script_exists(self) -> None:
        assert DEPLOY_SCRIPT.is_file(), f"missing deploy script at {DEPLOY_SCRIPT}"

    def test_uses_no_deps(self) -> None:
        """--no-deps keeps dependency services (e.g. memory) from being rebuilt.

        Rebuilding `memory` redownloads PyTorch and blows the deploy watcher's
        timeout, so the bot deploy must not touch dependency services.
        """
        assert "--no-deps" in _compose_up_args()

    def test_builds_detached(self) -> None:
        args = _compose_up_args()
        assert args[:3] == ["docker", "compose", "up"]
        assert "-d" in args
        assert "--build" in args

    def test_targets_claudebot_service(self) -> None:
        """The service name is the only non-flag argument after `up`."""
        args = _compose_up_args()
        services = [t for t in args[3:] if not t.startswith("-")]
        assert services == ["claudebot"]


class TestSdkRefresh:
    """A deploy must bust the dependency layer when a new SDK is released."""

    def test_script_exports_version_before_build(self) -> None:
        text = DEPLOY_SCRIPT.read_text()
        assert text.index("export CLAUDE_AGENT_SDK_LATEST=") < text.index(
            "docker compose up -d"
        )

    def test_compose_passes_build_arg(self) -> None:
        compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
        args = compose["services"]["claudebot"]["build"]["args"]
        assert args["CLAUDE_AGENT_SDK_LATEST"] == "${CLAUDE_AGENT_SDK_LATEST:-}"

    def test_dockerfile_uses_arg_in_install_step(self) -> None:
        text = (REPO_ROOT / "Dockerfile").read_text()
        arg = text.index("ARG CLAUDE_AGENT_SDK_LATEST")
        install = text.index("uv pip install --system --no-cache .\n")
        assert arg < text.index("${CLAUDE_AGENT_SDK_LATEST", arg) < install


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))


class TestComposeDns:
    def test_containers_skip_the_hosts_dns_cache(self) -> None:
        services = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())["services"]
        assert services["auth-proxy"]["dns"] == services["claudebot"]["dns"] == ["1.1.1.1", "8.8.8.8"]
        # Public DNS can't resolve this name; HomeKit and Webull need it.
        assert "host.docker.internal:host-gateway" in services["claudebot"]["extra_hosts"]


class TestProxyBodySize:
    def test_proxy_accepts_requests_as_large_as_the_api_does(self) -> None:
        """nginx refuses bodies over 1 MB by default, which a few images exceed."""
        conf = (REPO_ROOT / "proxy" / "default.conf.template").read_text()
        assert re.search(r"^\s*client_max_body_size 32m;", conf, re.MULTILINE)

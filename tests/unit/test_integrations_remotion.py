"""Unit tests for the Remotion integration."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Any

import pytest

from otto.config.settings import RemotionSettings
from otto.core.errors import IntegrationError
from otto.integrations.remotion import RemotionIntegration


class _FakeProcess:
    def __init__(self, returncode: int = 0, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", self._stderr

    def kill(self) -> None:  # pragma: no cover - not hit in these tests
        pass

    async def wait(self) -> int:  # pragma: no cover
        return self.returncode


@pytest.fixture()
def integration(tmp_path: Path) -> RemotionIntegration:
    return RemotionIntegration(RemotionSettings(projects_dir=tmp_path / "projects"))


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    root = tmp_path / "projects" / "demo"
    (root / "src").mkdir(parents=True)
    return root


async def test_write_file_escape_refused(
    integration: RemotionIntegration, project: Path
) -> None:
    with pytest.raises(IntegrationError):
        await integration.write_file(project, "../evil.txt", "x")
    with pytest.raises(IntegrationError):
        await integration.write_file(project, "src/../../evil.txt", "x")
    with pytest.raises(IntegrationError):
        # inside the project but outside src/ and public/
        await integration.write_file(project, "package.json", "{}")


async def test_write_and_read_file(integration: RemotionIntegration, project: Path) -> None:
    written = await integration.write_file(project, "src/Comp.tsx", "export const x = 1;")
    assert written == (project / "src" / "Comp.tsx").resolve()
    assert await integration.read_file(project, "src/Comp.tsx") == "export const x = 1;"
    await integration.write_file(project, "public/data.json", "{}")


async def test_render_invokes_expected_argv(
    integration: RemotionIntegration, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_exec(*argv: str, **kwargs: Any) -> _FakeProcess:
        calls.append({"argv": list(argv), "cwd": kwargs.get("cwd")})
        return _FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    output = await integration.render(
        project, "MyComp", output_name="final.mp4", props={"name": "Ada"}
    )
    assert output == (project / "out" / "final.mp4").resolve()
    (call,) = calls
    assert call["argv"] == [
        "npx",
        "remotion",
        "render",
        "MyComp",
        "out/final.mp4",
        '--props={"name": "Ada"}',
    ]
    assert call["cwd"] == str(project)


async def test_render_failure_surfaces_stderr(
    integration: RemotionIntegration, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_exec(*argv: str, **kwargs: Any) -> _FakeProcess:
        return _FakeProcess(returncode=1, stderr=b"E" * 5000 + b" boom")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(IntegrationError) as excinfo:
        await integration.render(project, "MyComp")
    assert "boom" in excinfo.value.message
    # only the tail of stderr is included
    assert len(excinfo.value.message) < 2200


async def test_health_check(
    integration: RemotionIntegration, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/npx")
    assert await integration.health_check() is True
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert await integration.health_check() is False

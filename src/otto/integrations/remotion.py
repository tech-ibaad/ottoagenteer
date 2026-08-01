"""Remotion integration: local project scaffolding and rendering.

Remotion is a local React video toolchain, so this integration shells out
to ``npx`` with :func:`asyncio.create_subprocess_exec` (never a shell).
Projects live under ``settings.projects_dir``; agents may only write files
under a project's ``src/`` or ``public/`` directories, enforced by
resolved-path checks.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import structlog

from otto.config.settings import RemotionSettings
from otto.core.errors import IntegrationError
from otto.integrations.base import Integration

logger = structlog.get_logger("otto.integrations.remotion")

_SCAFFOLD_TIMEOUT = 600.0
_INSTALL_TIMEOUT = 600.0
_SKILLS_TIMEOUT = 300.0
_STDERR_TAIL = 2000


class RemotionIntegration(Integration):
    """Scaffold, edit, and render Remotion video projects locally."""

    name = "remotion"

    def __init__(self, settings: RemotionSettings) -> None:
        self._settings = settings

    async def health_check(self) -> bool:
        return shutil.which(self._settings.npx_binary) is not None

    # -- API -----------------------------------------------------------------

    async def scaffold_project(self, slug: str) -> Path:
        """Create (or reuse) a blank Remotion project named ``slug``."""
        projects_dir = self._settings.projects_dir
        projects_dir.mkdir(parents=True, exist_ok=True)
        project = (projects_dir / slug).resolve()
        if projects_dir.resolve() not in project.parents:
            raise IntegrationError(
                f"Invalid project slug {slug!r}", service="remotion"
            )
        if not project.exists():
            await self._run(
                [
                    self._settings.npx_binary,
                    "create-video@latest",
                    "--yes",
                    "--blank",
                    "--no-tailwind",
                    str(project),
                ],
                cwd=projects_dir,
                timeout=_SCAFFOLD_TIMEOUT,
                op="scaffold",
            )
        else:
            logger.info("remotion_project_reused", project=str(project))
        await self._run(
            ["npm", "install"], cwd=project, timeout=_INSTALL_TIMEOUT, op="npm_install"
        )
        logger.info("remotion_project_ready", project=str(project))
        return project

    async def install_skills(self, project: Path) -> bool:
        """Best-effort install of the official Remotion AI skills; never fatal."""
        try:
            await self._run(
                [self._settings.npx_binary, "remotion", "skills", "add"],
                cwd=project,
                timeout=_SKILLS_TIMEOUT,
                op="skills",
            )
        except IntegrationError as exc:
            logger.warning("remotion_skills_install_failed", error=exc.message)
            return False
        return True

    async def write_file(self, project: Path, relpath: str, content: str) -> Path:
        """Write a file inside the project, restricted to src/ or public/."""
        return await asyncio.to_thread(self._write_file, project, relpath, content)

    async def read_file(self, project: Path, relpath: str) -> str:
        return await asyncio.to_thread(self._read_file, project, relpath)

    async def render(
        self,
        project: Path,
        composition_id: str,
        output_name: str = "video.mp4",
        props: dict[str, object] | None = None,
    ) -> Path:
        """Render a composition to ``out/<output_name>``; returns the absolute path."""
        output = (project / "out" / output_name).resolve()
        argv = [
            self._settings.npx_binary,
            "remotion",
            "render",
            composition_id,
            str(Path("out") / output_name),
        ]
        if props is not None:
            argv.append(f"--props={json.dumps(props)}")
        if self._settings.concurrency is not None:
            argv.append(f"--concurrency={self._settings.concurrency}")
        await self._run(
            argv, cwd=project, timeout=self._settings.render_timeout_seconds, op="render"
        )
        logger.info("remotion_render_done", output=str(output))
        return output

    # -- internals -------------------------------------------------------------

    def _write_file(self, project: Path, relpath: str, content: str) -> Path:
        target = self._safe_path(project, relpath, writing=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def _read_file(self, project: Path, relpath: str) -> str:
        return self._safe_path(project, relpath, writing=False).read_text(encoding="utf-8")

    def _safe_path(self, project: Path, relpath: str, *, writing: bool) -> Path:
        root = project.resolve()
        target = (root / relpath).resolve()
        if root not in target.parents:
            raise IntegrationError(
                f"Path {relpath!r} escapes the project directory", service="remotion"
            )
        if writing:
            allowed = (root / "src", root / "public")
            if not any(base == target or base in target.parents for base in allowed):
                raise IntegrationError(
                    f"Writes are only allowed under src/ or public/, got {relpath!r}",
                    service="remotion",
                )
        return target

    async def _run(
        self, argv: list[str], *, cwd: Path, timeout: float, op: str  # noqa: ASYNC109
    ) -> str:
        logger.info("remotion_exec", op=op, argv=argv, cwd=str(cwd))
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise IntegrationError(
                f"Could not launch {argv[0]!r} for {op}: {exc}", service="remotion"
            ) from exc
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise IntegrationError(
                f"Remotion {op} timed out after {timeout:.0f}s", service="remotion"
            ) from None
        if process.returncode != 0:
            tail = stderr.decode(errors="replace")[-_STDERR_TAIL:]
            raise IntegrationError(
                f"Remotion {op} exited with code {process.returncode}: {tail}",
                service="remotion",
                context={"argv": argv},
            )
        return stdout.decode(errors="replace")

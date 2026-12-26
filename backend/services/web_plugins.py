"""Web plugins: what draws a workspace's diagrams, and how one is installed.

A web plugin is a package of static files: `plugin.json` and the ES modules it
names. The browser imports a module from `/ext/_web/`; the server never runs
any of it. A plugin can also bring themes, the colours diagrams are drawn in;
one that brings nothing else has no module. The built-in ones ship with the web
UI. The server administrator installs others from a zip, which is unpacked into
the data folder; the database holds what was installed and what each workspace
chose.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from time import monotonic, sleep
from typing import Annotated, Any, BinaryIO, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from backend.app.data_dir import data_dir
from backend.models.web_plugin import WebPluginRecord, WorkspaceWebPlugin
from backend.policy.auth import ActorContext
from backend.schemas.read import DiagramColours, DiagramRendererView
from backend.services.audit_service import AuditService
from backend.utils.file_lock import RuntimeLockHeldError, acquire_path

logger = logging.getLogger(__name__)

WEB_PLUGIN_PATH = "/ext/_web"
DIAGRAM_RENDERER_POINT = "dtxwiki.diagram.renderer"
DIAGRAM_THEME_POINT = "dtxwiki.diagram.theme"
BUILT_IN_ID_PREFIX = "dtxwiki."

# Written by the frontend build (frontend/diagramPlugins.ts). The packages sit
# under assets/, so the deploy script keeps those of earlier builds for tabs
# that are still open; the list names the current ones.
PLUGIN_LIST_FILE = "plugins.json"
PACKAGES_DIRECTORY = Path("assets") / "plugins"

MANIFEST_FILE = "plugin.json"
MAX_PACKAGE_BYTES = 32 * 1024 * 1024
MAX_UNPACKED_BYTES = 128 * 1024 * 1024
MAX_PACKAGE_FILES = 2000
MAX_MANIFEST_BYTES = 64 * 1024
MAX_PATH_BYTES = 200
_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)

# An author's name and the plugin's, as in `acme.nomnoml`. It names a folder.
_ID = r"^[a-z0-9]+(-[a-z0-9]+)*(\.[a-z0-9]+(-[a-z0-9]+)*)+$"
_THEME_ID = r"^[a-z0-9]+(-[a-z0-9]+)*$"
_VERSION = r"^[0-9A-Za-z]+([.-][0-9A-Za-z]+)*$"
# No separator or other character that a file system would read its own way.
_FILE_NAME = re.compile(r'[^\\/:*?"<>|\x00-\x1f]*[^\\/:*?"<>|\x00-\x1f. ]')

_UPLOAD_FOLDER = re.compile(r".+-[0-9a-f]{32}")

_PluginId = Annotated[str, Field(pattern=_ID, max_length=100)]
_Language = Annotated[str, Field(pattern=r"^[a-z0-9_+-]+$", max_length=40)]


class WebPluginError(RuntimeError):
    def __init__(self, error_code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code


class DiagramRendererContribution(BaseModel):
    point: Literal["dtxwiki.diagram.renderer"]
    contract: Literal[1]
    rendererId: _PluginId
    languages: Annotated[list[_Language], Field(min_length=1, max_length=20)]
    entry: Annotated[str, Field(pattern=r"^[A-Za-z0-9_./-]+\.m?js$", max_length=200)]


class DiagramThemeContribution(BaseModel):
    point: Literal["dtxwiki.diagram.theme"]
    contract: Literal[1]
    themeId: Annotated[str, Field(pattern=_THEME_ID, max_length=60)]
    name: Annotated[str, Field(min_length=1, max_length=80)]
    # The plugins it is made for; with none named, every one.
    plugins: Annotated[list[_PluginId], Field(max_length=20)] = []
    colors: DiagramColours


class WebPluginManifest(BaseModel):
    """`plugin.json`; fields this version does not know are left alone."""

    manifest: Literal[1]
    id: _PluginId
    version: Annotated[str, Field(pattern=_VERSION, max_length=64)]
    name: Annotated[str, Field(min_length=1, max_length=80)]
    author: Annotated[str, Field(max_length=120)] = ""
    license: Annotated[str, Field(max_length=120)] = ""
    contributes: Annotated[
        list[
            Annotated[
                DiagramRendererContribution | DiagramThemeContribution,
                Field(discriminator="point"),
            ]
        ],
        Field(min_length=1, max_length=20),
    ]

    @property
    def renderers(self) -> list[DiagramRendererContribution]:
        return [
            item
            for item in self.contributes
            if isinstance(item, DiagramRendererContribution)
        ]

    @property
    def themes(self) -> list[DiagramThemeContribution]:
        return [
            item
            for item in self.contributes
            if isinstance(item, DiagramThemeContribution)
        ]


@dataclass(frozen=True)
class DiagramTheme:
    # "<plugin id>/<theme id>", so two plugins can use the same theme id.
    theme_id: str
    name: str
    plugins: list[str]
    colours: dict[str, Any]

    def suits(self, plugin_id: str) -> bool:
        return not self.plugins or plugin_id in self.plugins


@dataclass(frozen=True)
class WebPlugin:
    manifest: dict[str, Any]
    # The address of its files, without a trailing slash.
    base_url: str
    built_in: bool
    always_on: bool

    @property
    def plugin_id(self) -> str:
        return self.manifest["id"]

    @property
    def renderers(self) -> list[dict[str, Any]]:
        return self._contributions(DIAGRAM_RENDERER_POINT)

    @property
    def languages(self) -> list[str]:
        return [name for item in self.renderers for name in item["languages"]]

    @property
    def themes(self) -> list[DiagramTheme]:
        return [
            DiagramTheme(
                theme_id=f"{self.plugin_id}/{item['themeId']}",
                name=item["name"],
                plugins=item["plugins"],
                colours=item["colors"],
            )
            for item in self._contributions(DIAGRAM_THEME_POINT)
        ]

    def _contributions(self, point: str) -> list[dict[str, Any]]:
        return [item for item in self.manifest["contributes"] if item["point"] == point]


@dataclass(frozen=True)
class WorkspacePlugin:
    """A plugin that draws diagrams, as one workspace uses it."""

    plugin: WebPlugin
    enabled: bool
    themes: list[DiagramTheme]
    # One of `themes`; None is the plugin's own look.
    theme: DiagramTheme | None


def installed_packages_root() -> Path:
    return data_dir() / "plugins"


def web_plugins(session: Session, static_root: Path) -> list[WebPlugin]:
    """Every plugin this server has: the built-in ones, then the installed.

    The built-in ones are missing while the web UI has not been built.
    """
    records = {
        record.plugin_id: record
        for record in session.scalars(
            select(WebPluginRecord).order_by(WebPluginRecord.plugin_id)
        )
    }
    built_in = []
    for package in _built_in_packages(static_root):
        record = records.get(package["manifest"]["id"])
        built_in.append(
            WebPlugin(
                manifest=package["manifest"],
                base_url=f"{WEB_PLUGIN_PATH}/{package['digest']}",
                built_in=True,
                always_on=record is None or record.always_on,
            )
        )
    return built_in + [
        WebPlugin(
            manifest=record.manifest,
            base_url=f"{WEB_PLUGIN_PATH}/{record.plugin_id}/{record.folder}",
            built_in=False,
            always_on=record.always_on,
        )
        for record in records.values()
        if record.manifest is not None
    ]


def workspace_web_plugins(
    session: Session, static_root: Path, workspace_id: UUID
) -> list[WorkspacePlugin]:
    """Every plugin that draws diagrams, as this workspace has it.

    Until the workspace chooses, a built-in one is on and an installed one off.
    A chosen theme that is gone leaves the plugin its own look.
    """
    choices = {
        row.plugin_id: row
        for row in session.scalars(
            select(WorkspaceWebPlugin).where(
                WorkspaceWebPlugin.workspace_id == workspace_id
            )
        )
    }
    plugins = web_plugins(session, static_root)
    all_themes = [theme for plugin in plugins for theme in plugin.themes]
    listed = []
    for plugin in plugins:
        if not plugin.renderers:
            continue
        choice = choices.get(plugin.plugin_id)
        themes = [theme for theme in all_themes if theme.suits(plugin.plugin_id)]
        listed.append(
            WorkspacePlugin(
                plugin=plugin,
                enabled=plugin.always_on
                or (plugin.built_in if choice is None else choice.enabled),
                themes=themes,
                theme=next(
                    (
                        theme
                        for theme in themes
                        if choice is not None and theme.theme_id == choice.theme_id
                    ),
                    None,
                ),
            )
        )
    return listed


def diagram_renderers(
    session: Session, static_root: Path, workspace_id: UUID
) -> list[DiagramRendererView]:
    """What draws this workspace's diagrams; other fences show their source."""
    return [
        DiagramRendererView(
            renderer_id=renderer["rendererId"],
            label=item.plugin.manifest["name"],
            contract=renderer["contract"],
            languages=renderer["languages"],
            module_url=f"{item.plugin.base_url}/{renderer['entry']}",
            theme=item.theme and DiagramColours(**item.theme.colours),
        )
        for item in workspace_web_plugins(session, static_root, workspace_id)
        if item.enabled
        for renderer in item.plugin.renderers
    ]


def update_workspace_choice(
    session_factory: sessionmaker[Session],
    static_root: Path,
    workspace_id: UUID,
    plugin_id: str,
    changes: dict[str, Any],
    *,
    actor: ActorContext,
) -> None:
    """Save `enabled`, `theme_id` or both; what `changes` leaves out stays."""
    with _changes_lock(), session_factory.begin() as session:
        for item in workspace_web_plugins(session, static_root, workspace_id):
            if item.plugin.plugin_id == plugin_id:
                break
        else:
            raise _not_found()
        if "enabled" in changes and item.plugin.always_on:
            raise WebPluginError(
                "plugin_always_on",
                "the server administrator keeps this plugin on",
                status_code=409,
            )
        theme_id = changes.get("theme_id")
        if theme_id is not None and theme_id not in {
            theme.theme_id for theme in item.themes
        }:
            raise WebPluginError(
                "plugin_theme_not_found", "theme not found", status_code=404
            )
        choice = session.get(WorkspaceWebPlugin, (workspace_id, plugin_id))
        if choice is None:
            # The same as having no row: see workspace_web_plugins.
            choice = WorkspaceWebPlugin(
                workspace_id=workspace_id,
                plugin_id=plugin_id,
                enabled=item.plugin.built_in,
            )
            session.add(choice)
        for name, value in changes.items():
            setattr(choice, name, value)
        AuditService().emit(
            session=session,
            workspace_id=workspace_id,
            actor_kind=actor.actor_kind,
            actor_id=actor.actor_id,
            action="web_plugin.workspace_choice_updated",
            target_kind="workspace",
            target_id=workspace_id,
            payload={"plugin_id": plugin_id, **changes},
        )


def set_always_on(
    session_factory: sessionmaker[Session],
    static_root: Path,
    plugin_id: str,
    *,
    always_on: bool,
    admin_id: UUID,
) -> None:
    with _changes_lock(), session_factory.begin() as session:
        _require(session, static_root, plugin_id)
        record = _record(session, plugin_id)
        if record is None:
            record = WebPluginRecord(plugin_id=plugin_id)
            session.add(record)
        record.always_on = always_on
        session.flush()
        _audit(session, admin_id, "updated", record)


def install_web_plugin(
    session_factory: sessionmaker[Session],
    static_root: Path,
    package: BinaryIO,
    *,
    admin_id: UUID,
) -> None:
    """Unpack a zip into a new folder and make it the plugin's current one.

    Nothing uses the folder until the commit, so an install that fails leaves
    the plugin as it was.
    """
    with _changes_lock():
        try:
            with session_factory.begin() as session:
                manifest, folder = _unpack(session, static_root, package)
                record = _record(session, manifest.id)
                if record is None:
                    record = WebPluginRecord(plugin_id=manifest.id, always_on=False)
                    session.add(record)
                record.replaced_folder = record.folder
                record.folder = folder
                record.manifest = manifest.model_dump()
                session.flush()
                _forget_themes(session, manifest.id, kept=manifest.themes)
                _audit(session, admin_id, "installed", record)
        finally:
            _remove_unused_packages(session_factory)


def remove_web_plugin(
    session_factory: sessionmaker[Session], plugin_id: str, *, admin_id: UUID
) -> None:
    """Forget an installed plugin and every workspace's choice of it."""
    with _changes_lock():
        with session_factory.begin() as session:
            record = _record(session, plugin_id)
            if record is None or record.manifest is None:
                raise _not_found()
            _audit(session, admin_id, "removed", record)
            session.execute(
                delete(WorkspaceWebPlugin).where(
                    WorkspaceWebPlugin.plugin_id == plugin_id
                )
            )
            _forget_themes(session, plugin_id, kept=[])
            session.delete(record)
        _remove_unused_packages(session_factory)


def _forget_themes(
    session: Session, plugin_id: str, *, kept: list[DiagramThemeContribution]
) -> None:
    """Return the workspaces that chose a theme the plugin lost to the default."""
    targets = {f"{plugin_id}/{theme.themeId}": theme.plugins for theme in kept}
    for choice in session.scalars(
        select(WorkspaceWebPlugin).where(
            WorkspaceWebPlugin.theme_id.startswith(f"{plugin_id}/")
        )
    ):
        plugins = targets.get(choice.theme_id)
        if plugins is None or (plugins and choice.plugin_id not in plugins):
            choice.theme_id = None


@contextmanager
def _changes_lock() -> Iterator[None]:
    """One change to the plugins at a time, in every process of this server."""
    deadline = monotonic() + 60
    while True:
        try:
            lock = acquire_path(data_dir() / ".plugins.lock", "exclusive")
            break
        except RuntimeLockHeldError:
            if monotonic() > deadline:
                raise
            sleep(0.05)
    with lock:
        yield


def _remove_unused_packages(session_factory: sessionmaker[Session]) -> None:
    """Delete the unpacked folders no record names.

    That covers what a replaced, removed or failed install left, also when the
    server stopped before it got here. Only folders named as `_unpack` names
    them are touched. The change itself is over, so a failure here waits for
    the next one.
    """
    try:
        with session_factory() as session:
            used = {
                (record.plugin_id, folder)
                for record in session.scalars(select(WebPluginRecord))
                for folder in (record.folder, record.replaced_folder)
            }
        for package in installed_packages_root().glob("*/*"):
            plugin_id = package.parent.name
            if (
                (plugin_id, package.name) not in used
                and re.fullmatch(_ID, plugin_id)
                and _UPLOAD_FOLDER.fullmatch(package.name)
            ):
                shutil.rmtree(package)
                with suppress(OSError):
                    package.parent.rmdir()
    except (OSError, SQLAlchemyError):
        logger.warning("unused plugin files were not removed", exc_info=True)


def _audit(
    session: Session, admin_id: UUID, action: str, record: WebPluginRecord
) -> None:
    AuditService().emit(
        session=session,
        workspace_id=None,
        actor_kind="human",
        actor_id=str(admin_id),
        action=f"web_plugin.{action}",
        target_kind="web_plugin",
        target_id=record.id,
        payload={
            "plugin_id": record.plugin_id,
            "version": record.manifest and record.manifest["version"],
            "always_on": record.always_on,
        },
    )


def _built_in_packages(static_root: Path) -> list[dict[str, Any]]:
    try:
        text = (static_root / PLUGIN_LIST_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return json.loads(text)["plugins"]


def _record(session: Session, plugin_id: str) -> WebPluginRecord | None:
    return session.scalar(
        select(WebPluginRecord).where(WebPluginRecord.plugin_id == plugin_id)
    )


def _require(session: Session, static_root: Path, plugin_id: str) -> WebPlugin:
    for plugin in web_plugins(session, static_root):
        if plugin.plugin_id == plugin_id:
            return plugin
    raise _not_found()


def _not_found() -> WebPluginError:
    return WebPluginError("plugin_not_found", "plugin not found", status_code=404)


def _invalid(message: str) -> WebPluginError:
    return WebPluginError("plugin_package_invalid", message)


def _package_files(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """The package's files, by their path beside `plugin.json`.

    A zip of the plugin's folder is as good as a zip of what is in it. What an
    operating system or an editor adds (`__MACOSX/`, `.DS_Store`) is left out.
    """
    entries = {info.filename: info for info in archive.infolist() if not info.is_dir()}
    roots = [
        name.removesuffix(MANIFEST_FILE)
        for name in entries
        if name == MANIFEST_FILE or re.fullmatch(rf"[^/]+/{MANIFEST_FILE}", name)
    ]
    root = "" if "" in roots else roots[0] if len(roots) == 1 else None
    if root is None:
        raise _invalid(f"the zip has no {MANIFEST_FILE}")
    files: dict[str, zipfile.ZipInfo] = {}
    for name, info in entries.items():
        path = name.removeprefix(root)
        parts = path.split("/")
        if (
            not name.startswith(root)
            or parts[0] == "__MACOSX"
            or any(part.startswith(".") for part in parts)
        ):
            continue
        if len(path.encode()) > MAX_PATH_BYTES or not all(
            _FILE_NAME.fullmatch(part) for part in parts
        ):
            raise _invalid(f"file name not allowed: {path[:200]!r}")
        if info.flag_bits & 0x1 or info.compress_type not in _COMPRESSION:
            raise _invalid("the zip is encrypted or compressed in an unusual way")
        files[path] = info
    names = {path.lower() for path in files}
    folders = {str(parent) for name in names for parent in PurePosixPath(name).parents}
    if len(names) != len(files) or names & folders:
        raise _invalid("two files have the same name")
    if (
        len(files) > MAX_PACKAGE_FILES
        or sum(info.file_size for info in files.values()) > MAX_UNPACKED_BYTES
    ):
        raise WebPluginError(
            "plugin_package_too_large", "the plugin is too large", status_code=413
        )
    return files


def _read_manifest(
    archive: zipfile.ZipFile, files: dict[str, zipfile.ZipInfo]
) -> WebPluginManifest:
    info = files[MANIFEST_FILE]
    if info.file_size > MAX_MANIFEST_BYTES:
        raise _invalid(f"{MANIFEST_FILE} is too large")
    try:
        manifest = WebPluginManifest.model_validate_json(archive.read(info))
    except ValidationError as exc:
        error = exc.errors(include_url=False, include_input=False)[0]
        where = ".".join(str(part) for part in error["loc"]) or "content"
        raise _invalid(f"{MANIFEST_FILE}: {where}: {error['msg']}") from exc
    renderers = manifest.renderers
    for field, names in {
        "language": [name for item in renderers for name in item.languages],
        "rendererId": [item.rendererId for item in renderers],
        "themeId": [item.themeId for item in manifest.themes],
    }.items():
        if len(set(names)) < len(names):
            raise _invalid(f"{MANIFEST_FILE} names a {field} twice")
    for renderer in renderers:
        if renderer.entry not in files:
            raise _invalid(f"the zip has no {renderer.entry}")
    return manifest


def _check_conflicts(
    session: Session, static_root: Path, manifest: WebPluginManifest
) -> None:
    """One plugin draws a language, so no workspace has to choose between two."""
    if manifest.id.startswith(BUILT_IN_ID_PREFIX):
        raise WebPluginError(
            "plugin_id_reserved",
            f"names that start with {BUILT_IN_ID_PREFIX} belong to dtxWiki",
            status_code=409,
        )
    languages = {name for item in manifest.renderers for name in item.languages}
    renderer_ids = {item.rendererId for item in manifest.renderers}
    for plugin in web_plugins(session, static_root):
        if plugin.plugin_id == manifest.id:
            continue
        taken_ids = {item["rendererId"] for item in plugin.renderers}
        if languages.intersection(plugin.languages) or renderer_ids & taken_ids:
            raise WebPluginError(
                "plugin_language_taken",
                f"{plugin.manifest['name']} already draws one of its languages",
                status_code=409,
            )


def _unpack(
    session: Session, static_root: Path, package: BinaryIO
) -> tuple[WebPluginManifest, str]:
    """Check a zip and write its files to a new folder below the plugin's id."""
    try:
        with zipfile.ZipFile(package) as archive:
            files = _package_files(archive)
            manifest = _read_manifest(archive, files)
            _check_conflicts(session, static_root, manifest)
            folder = f"{manifest.version}-{uuid4().hex}"
            for path, info in files.items():
                file = installed_packages_root() / manifest.id / folder / path
                file.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, file.open("wb") as output:
                    shutil.copyfileobj(source, output)
    except (
        zipfile.BadZipFile,
        zlib.error,
        EOFError,
        NotImplementedError,
        ValueError,
    ) as exc:
        raise _invalid("the file is not a zip archive this server can read") from exc
    return manifest, folder

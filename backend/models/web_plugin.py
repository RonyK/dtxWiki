from uuid import UUID

from sqlalchemy import JSON, ForeignKey, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from backend.models.base import Base, CreatedAtMixin, UuidPrimaryKeyMixin


class WebPluginRecord(UuidPrimaryKeyMixin, CreatedAtMixin, Base):
    """What the server administrator decided about one web plugin.

    An installed plugin has a row with its manifest and the folder its files are
    in. A built-in one ships with the app, so it has a row only once a choice was
    changed, without either.
    """

    __tablename__ = "web_plugin"
    __table_args__ = (UniqueConstraint("plugin_id", name="uq_web_plugin_plugin_id"),)

    plugin_id: Mapped[str] = mapped_column(Text)
    always_on: Mapped[bool] = mapped_column()
    manifest: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    # Every upload has a folder of its own, below the plugin's id. The one it
    # replaced stays for the tabs that are open.
    folder: Mapped[str | None] = mapped_column(Text)
    replaced_folder: Mapped[str | None] = mapped_column(Text)
    # "<package id>/<theme id>" for the workspaces that chose no theme; null is
    # the plugin's own look.
    theme_id: Mapped[str | None] = mapped_column(Text)


class WorkspaceWebPlugin(Base):
    """What a workspace chose for one plugin."""

    __tablename__ = "workspace_web_plugin"

    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "workspace.id",
            ondelete="CASCADE",
            name="fk_workspace_web_plugin_workspace_id",
        ),
        primary_key=True,
    )
    plugin_id: Mapped[str] = mapped_column(Text, primary_key=True)
    # It has no effect while the plugin is always on.
    enabled: Mapped[bool] = mapped_column()
    # "<package id>/<theme id>", or "default" for the plugin's own look; null is
    # the server's choice.
    theme_id: Mapped[str | None] = mapped_column(Text)

"""Copyable Trellis plugin skeleton.

This is a standard-package plugin: copy the whole directory, rename the id and
route, and keep plugin code importing only ``trellis.sdk`` plus the standard
library or your own declared dependencies.
"""

from __future__ import annotations

from pydantic import Field

from trellis.sdk import (
    HttpRequest,
    HttpResponse,
    PluginConfig,
    PluginContext,
    PluginMeta,
    json_response,
)

__all__ = ["PLUGIN", "ROUTE", "Config", "Greeter", "apply"]

#: The HTTP endpoint; the template test reads this constant so renaming it in
#: one place keeps both the plugin and its contract test in sync.
ROUTE = "/api/template/greet"


class Config(PluginConfig):
    """Configuration model: ``PluginConfig`` already forbids unknown keys."""

    greeting: str = Field(
        default="hello",
        title="Greeting",
        description="Word used at the start of every reply",
    )


PLUGIN = PluginMeta(
    id="example.template",
    name="Plugin template",
    version="0.1.0",
    description="A copyable plugin skeleton with a service and one HTTP route",
    author="Your Name",
    icon="plugin",
    requires_launcher="~=0.1.0",
    provides=("example.template",),
    inject=("http",),
    priority=0,
)


class Greeter:
    """A tiny service value; replace it with your plugin's public behavior."""

    def __init__(self, greeting: str) -> None:
        self.greeting = greeting

    def greet(self, name: str) -> str:
        return f"{self.greeting}, {name}!"


def apply(ctx: PluginContext, config: Config) -> None:
    """Register the service and its HTTP endpoint on the plugin's own lane."""
    service = Greeter(config.greeting)
    ctx.provide("example.template", service, priority=PLUGIN.priority)
    router = ctx.require("http").router_for(ctx.plugin_id)

    def handle(request: HttpRequest) -> HttpResponse:
        name = request.query_one("name", "Trellis") or "Trellis"
        return json_response({"message": service.greet(name)})

    router.route("GET", ROUTE, handle)

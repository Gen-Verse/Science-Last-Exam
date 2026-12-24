"""Empty self-check identity for this GUI harness."""

from phai_gui.empty import EmptyGuiAgent as BaseEmptyGuiAgent

from phai_relay.shared.harness_version import package_version


class EmptyGuiAgent(BaseEmptyGuiAgent):
    def version(self):
        return package_version(__file__)
